"""Regression tests for saving region edits through the Web admin API."""

import asyncio
import importlib
import json
import logging
import sys
import types
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "elves_world_issue_2"
INITIAL_REGIONS = {
    "新手森林": {"id": "新手森林", "name": "新手森林", "stamina_cost": 10},
    "翠绿草原": {"id": "翠绿草原", "name": "翠绿草原", "stamina_cost": 12},
}
REGION_EDIT = {
    "id": "新手森林",
    "name": "更新后的森林",
    "level_range": [1, 10],
    "stamina_cost": 5,
    "map_size": "small",
    "unlock_requires": None,
    "wild_monsters": [{"monster_id": "青叶狐", "weight": 30}],
    "description": "区域配置保存测试",
}


class RecordingRegionConfig:
    """A dictionary-backed config double exposing only the real async write API."""

    def __init__(self):
        self.regions = deepcopy(INITIAL_REGIONS)
        self.saved_items = []

    async def set_item_async(self, config_name, item_id, item_data):
        await asyncio.sleep(0)
        assert config_name == "regions"
        self.regions[item_id] = deepcopy(item_data)
        self.saved_items.append((config_name, item_id, deepcopy(item_data)))
        return True


@pytest.fixture
def modules(monkeypatch):
    # Only the AstrBot logger is stubbed; FastAPI, auth and route code are real.
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger(__name__)
    astrbot.api = api
    monkeypatch.setitem(sys.modules, "astrbot", astrbot)
    monkeypatch.setitem(sys.modules, "astrbot.api", api)

    # Import the relevant modules without loading the unrelated game systems.
    package = types.ModuleType(PACKAGE)
    package.__path__ = [str(ROOT)]
    core_package = types.ModuleType(f"{PACKAGE}.core")
    core_package.__path__ = [str(ROOT / "core")]
    monkeypatch.setitem(sys.modules, PACKAGE, package)
    monkeypatch.setitem(sys.modules, f"{PACKAGE}.core", core_package)
    previous_modules = set(sys.modules)
    try:
        server = importlib.import_module(f"{PACKAGE}.web.server")
        config_manager = importlib.import_module(f"{PACKAGE}.core.config_manager")
        yield SimpleNamespace(
            WebServer=server.WebServer,
            ConfigManager=config_manager.ConfigManager,
        )
    finally:
        for name in set(sys.modules) - previous_modules:
            if name.startswith(f"{PACKAGE}."):
                sys.modules.pop(name, None)


@pytest.fixture
def real_config(modules, tmp_path):
    defaults = tmp_path / "defaults"
    defaults.mkdir()
    for config_name, filename in modules.ConfigManager.CONFIG_FILES.items():
        data = INITIAL_REGIONS if config_name == "regions" else {}
        (defaults / f"default_{filename}").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
    return modules.ConfigManager(tmp_path / "runtime", defaults)


def make_server(modules, config):
    plugin = SimpleNamespace(
        game_config=config,
        db=None,
        player_manager=None,
        astrbot_config={"web_admin": {"enabled": False}},
    )
    return modules.WebServer(plugin)


async def request(server, method, path, *, payload=None, authenticated=True):
    headers = {}
    if authenticated:
        headers["Authorization"] = f"Bearer {server.auth.create_token()}"
    # ASGITransport handles requests entirely in memory, without a listener.
    transport = httpx.ASGITransport(app=server.create_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        return await client.request(method, path, json=payload, headers=headers)


@pytest.mark.parametrize(
    "payload",
    [
        REGION_EDIT,
        {
            "id": "新手森林",
            "name": "",
            "level_range": [0, 0],
            "stamina_cost": 0,
            "wild_monsters": [],
            "unlock_requires": None,
            "description": "",
        },
    ],
    ids=["normal-edit", "empty-and-zero-values"],
)
def test_region_edit_awaits_save_and_preserves_other_regions(modules, payload):
    config = RecordingRegionConfig()
    assert hasattr(config, "set_item") is False
    server = make_server(modules, config)

    response = asyncio.run(
        request(server, "PUT", "/api/regions/update?id=新手森林", payload=payload)
    )

    assert response.status_code == 200, response.json()
    assert response.json() == {"success": True, "message": "更新成功"}
    assert config.saved_items == [("regions", "新手森林", payload)]
    assert config.regions == {**INITIAL_REGIONS, "新手森林": payload}


def test_unauthorized_region_edit_does_not_save(modules):
    config = RecordingRegionConfig()
    response = asyncio.run(
        request(
            make_server(modules, config),
            "PUT",
            "/api/regions/update?id=新手森林",
            payload=REGION_EDIT,
            authenticated=False,
        )
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "未授权"}
    assert config.saved_items == []
    assert config.regions == INITIAL_REGIONS


def test_region_list_remains_read_only(modules):
    config = RecordingRegionConfig()
    response = asyncio.run(
        request(make_server(modules, config), "GET", "/api/regions")
    )

    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "data": list(INITIAL_REGIONS.values()),
        "total": 2,
    }
    assert config.saved_items == []
    assert config.regions == INITIAL_REGIONS


def test_region_edit_persists_with_real_config_and_notifies_callbacks(modules, real_config):
    config = real_config
    assert hasattr(config, "set_item") is False
    saved_regions = []
    config.register_update_callback(lambda: saved_regions.append(config.regions))

    async def record_async_update():
        await asyncio.sleep(0)
        saved_regions.append(config.regions)

    config.register_update_callback(record_async_update)
    response = asyncio.run(
        request(
            make_server(modules, config),
            "PUT",
            "/api/regions/update?id=新手森林",
            payload=REGION_EDIT,
        )
    )

    assert response.status_code == 200, response.json()
    assert response.json() == {"success": True, "message": "更新成功"}
    expected = {**INITIAL_REGIONS, "新手森林": REGION_EDIT}
    assert config.regions == expected
    regions_file = config.data_path / "regions.json"
    assert json.loads(regions_file.read_text(encoding="utf-8")) == expected
    assert saved_regions == [expected, expected]
    assert regions_file.with_suffix(".json.tmp").exists() is False


def test_corrupted_region_config_does_not_report_success(modules, real_config):
    config = real_config
    regions_file = config.data_path / "regions.json"
    regions_file.write_text("{", encoding="utf-8")
    asyncio.run(config.reload_all())
    assert config.get_corrupted_configs() == {"regions"}
    saved_regions = []
    config.register_update_callback(lambda: saved_regions.append(config.regions))

    response = asyncio.run(
        request(
            make_server(modules, config),
            "PUT",
            "/api/regions/update?id=新手森林",
            payload=REGION_EDIT,
        )
    )

    assert response.status_code == 500
    assert response.json() == {"success": False, "message": "保存区域配置失败"}
    assert config.regions == INITIAL_REGIONS
    assert regions_file.read_text(encoding="utf-8") == "{"
    assert saved_regions == []
