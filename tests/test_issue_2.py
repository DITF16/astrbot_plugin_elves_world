"""Exercise real Web admin handlers without an HTTP client dependency or listener."""

import asyncio
import importlib
import json
import logging
import sys
import types
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlencode, urlsplit

import pytest
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "elves_world_issue_2"
INITIAL_REGIONS = {
    "新手森林": {
        "id": "新手森林",
        "name": "新手森林",
        "stamina_cost": 10,
        "boss": "森林守护者",
        "events": ["treasure_chest", "healing_spring"],
        "wild_monsters": [
            {"monster_id": "青叶狐", "weight": 30},
            {"monster_id": "冰晶兔", "weight": 25},
        ],
        "unlock_requires": {"type": "level", "value": 5},
        "custom_metadata": {"enabled": True},
    },
    "翠绿草原": {"id": "翠绿草原", "name": "翠绿草原", "stamina_cost": 12},
}
# Match saveRegion(): the query keeps the old ID, while body.id follows the name.
REGION_EDIT = {
    "id": "更新后的森林",
    "name": "更新后的森林",
    "level_range": [1, 10],
    "stamina_cost": 5,
    "map_size": "small",
    "unlock_requires": None,
    "wild_monsters": [{"monster_id": "青叶狐", "weight": 30}],
    "description": "区域配置保存测试",
}


class RecordingRegionConfig:
    """Dictionary-backed config boundary with only the supported async write API."""

    def __init__(self):
        self.regions = deepcopy(INITIAL_REGIONS)
        self.saved_items = []

    def get_item(self, config_name, item_id):
        assert config_name == "regions"
        return deepcopy(self.regions.get(item_id))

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
    """Call the real registered handler using a real in-memory Starlette request."""
    url = urlsplit(path)
    query = dict(parse_qsl(url.query))
    headers = []
    if authenticated:
        token = server.auth.create_token()
        headers.append((b"authorization", f"Bearer {token}".encode("ascii")))
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    incoming = Request(
        {
            "type": "http",
            "method": method,
            "path": url.path,
            "query_string": urlencode(query).encode("ascii"),
            "headers": headers,
        },
        receive=receive,
    )
    route = next(
        route for route in server.create_app().routes
        if route.path == url.path and method in route.methods
    )
    try:
        response = await route.endpoint(incoming, **query)
    except HTTPException as exc:
        # Emulate the framework's exception response, without replacing handlers.
        response = JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
    return response.status_code, json.loads(response.body)


@pytest.mark.parametrize(
    "payload",
    [
        REGION_EDIT,
        {
            "id": "名称已清空",
            "name": "",
            "level_range": [0, 0],
            "stamina_cost": 0,
            "wild_monsters": [],
            "unlock_requires": None,
            "description": "",
        },
        {**REGION_EDIT, "name": None},
    ],
    ids=["normal-edit", "empty-and-zero-values", "null-name"],
)
def test_region_edit_awaits_save_and_preserves_omitted_fields(modules, payload):
    config = RecordingRegionConfig()
    assert hasattr(config, "set_item") is False
    expected_region = {**INITIAL_REGIONS["新手森林"], **payload, "id": "新手森林"}

    status, body = asyncio.run(
        request(
            make_server(modules, config),
            "PUT",
            "/api/regions/update?id=新手森林",
            payload=payload,
        )
    )

    assert (status, body) == (200, {"success": True, "message": "更新成功"})
    assert config.saved_items == [("regions", "新手森林", expected_region)]
    assert config.regions == {**INITIAL_REGIONS, "新手森林": expected_region}
    assert config.regions["新手森林"]["boss"] == "森林守护者"
    assert config.regions["新手森林"]["events"] == ["treasure_chest", "healing_spring"]
    assert config.regions["新手森林"]["custom_metadata"] == {"enabled": True}
    assert config.regions["新手森林"]["wild_monsters"] == payload["wild_monsters"]
    assert config.regions["新手森林"]["unlock_requires"] is None


def test_explicit_metadata_and_nested_values_replace_instead_of_deep_merge(modules):
    config = RecordingRegionConfig()
    payload = {
        "boss": None,
        "events": [],
        "wild_monsters": [],
        "unlock_requires": {"type": "boss", "id": "炎龙之王"},
    }
    status, body = asyncio.run(
        request(
            make_server(modules, config),
            "PUT",
            "/api/regions/update?id=新手森林",
            payload=payload,
        )
    )

    assert (status, body) == (200, {"success": True, "message": "更新成功"})
    assert config.regions == {
        **INITIAL_REGIONS,
        "新手森林": {**INITIAL_REGIONS["新手森林"], **payload},
    }
    assert config.regions["新手森林"]["boss"] is None
    assert config.regions["新手森林"]["events"] == []
    assert config.regions["新手森林"]["wild_monsters"] == []
    assert config.regions["新手森林"]["unlock_requires"] == {
        "type": "boss", "id": "炎龙之王",
    }


@pytest.mark.parametrize(
    "new_name",
    ["重命名森林", "新手森林"],
    ids=["new-display-name", "unchanged-own-name"],
)
def test_rename_keeps_query_id_and_subsequent_edits_reach_the_same_region(modules, new_name):
    config = RecordingRegionConfig()
    server = make_server(modules, config)

    async def scenario():
        status, body = await request(
            server, "PUT", "/api/regions/update?id=新手森林",
            payload={**REGION_EDIT, "id": new_name, "name": new_name},
        )
        assert (status, body) == (200, {"success": True, "message": "更新成功"})
        assert set(config.regions) == {"新手森林", "翠绿草原"}
        assert config.regions["新手森林"]["id"] == "新手森林"
        assert config.regions["新手森林"]["name"] == new_name
        assert config.regions["翠绿草原"] == INITIAL_REGIONS["翠绿草原"]

        status, listed = await request(server, "GET", "/api/regions")
        assert status == 200
        assert listed == {
            "success": True, "data": list(config.regions.values()), "total": 2,
        }
        original_id = listed["data"][0]["id"]
        assert original_id == "新手森林"
        status, body = await request(
            server, "PUT", f"/api/regions/update?id={original_id}",
            payload={"id": new_name, "name": new_name, "stamina_cost": 3},
        )
        assert (status, body) == (200, {"success": True, "message": "更新成功"})
        assert [saved[1] for saved in config.saved_items] == ["新手森林", "新手森林"]
        assert config.regions["新手森林"]["stamina_cost"] == 3
        assert config.regions["新手森林"]["id"] == "新手森林"
        assert config.regions["翠绿草原"] == INITIAL_REGIONS["翠绿草原"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("other_name", "new_name"),
    [
        ("翠绿草原", "翠绿草原"),
        ("草原显示名称", "翠绿草原"),
        ("草原显示名称", "草原显示名称"),
    ],
    ids=["original-name-collision", "other-region-key", "other-region-display-name"],
)
def test_conflicting_region_name_is_rejected_without_saving(modules, other_name, new_name):
    config = RecordingRegionConfig()
    config.regions["翠绿草原"]["name"] = other_name
    original_regions = deepcopy(config.regions)
    status, body = asyncio.run(
        request(
            make_server(modules, config), "PUT", "/api/regions/update?id=新手森林",
            payload={**REGION_EDIT, "id": new_name, "name": new_name},
        )
    )

    assert (status, body) == (409, {"detail": "区域名称与其他区域的ID或名称冲突"})
    assert config.saved_items == []
    assert config.regions == original_regions
    assert config.regions["翠绿草原"] == {
        **INITIAL_REGIONS["翠绿草原"], "name": other_name,
    }


def test_conflicting_region_name_keeps_real_file_and_callbacks_unchanged(modules, real_config):
    config = real_config
    regions_file = config.data_path / "regions.json"
    original_bytes = regions_file.read_bytes()
    saved_regions = []
    config.register_update_callback(lambda: saved_regions.append(config.regions))

    status, body = asyncio.run(
        request(
            make_server(modules, config), "PUT", "/api/regions/update?id=新手森林",
            payload={**REGION_EDIT, "id": "翠绿草原", "name": "翠绿草原"},
        )
    )

    assert (status, body) == (409, {"detail": "区域名称与其他区域的ID或名称冲突"})
    assert config.regions == INITIAL_REGIONS
    assert config.regions["翠绿草原"] == INITIAL_REGIONS["翠绿草原"]
    assert regions_file.read_bytes() == original_bytes
    assert regions_file.with_suffix(".json.tmp").exists() is False
    assert saved_regions == []


@pytest.mark.parametrize(
    ("path", "expected_status", "detail"),
    [
        ("/api/regions/update", 400, "缺少id参数"),
        ("/api/regions/update?id=不存在的区域", 404, "区域不存在"),
    ],
)
def test_missing_region_id_is_rejected_without_writing(modules, path, expected_status, detail):
    config = RecordingRegionConfig()
    status, body = asyncio.run(
        request(make_server(modules, config), "PUT", path, payload=REGION_EDIT)
    )

    assert (status, body) == (expected_status, {"detail": detail})
    assert config.saved_items == []
    assert config.regions == INITIAL_REGIONS


def test_unauthorized_region_edit_does_not_save(modules):
    config = RecordingRegionConfig()
    status, body = asyncio.run(
        request(
            make_server(modules, config), "PUT", "/api/regions/update?id=新手森林",
            payload=REGION_EDIT, authenticated=False,
        )
    )

    assert (status, body) == (401, {"detail": "未授权"})
    assert config.saved_items == []
    assert config.regions == INITIAL_REGIONS


def test_region_list_remains_read_only(modules):
    config = RecordingRegionConfig()
    status, body = asyncio.run(
        request(make_server(modules, config), "GET", "/api/regions")
    )

    assert (status, body) == (200, {
        "success": True, "data": list(INITIAL_REGIONS.values()), "total": 2,
    })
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
    status, body = asyncio.run(
        request(
            make_server(modules, config), "PUT", "/api/regions/update?id=新手森林",
            payload=REGION_EDIT,
        )
    )

    assert (status, body) == (200, {"success": True, "message": "更新成功"})
    expected = {
        **INITIAL_REGIONS,
        "新手森林": {**INITIAL_REGIONS["新手森林"], **REGION_EDIT, "id": "新手森林"},
    }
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

    status, body = asyncio.run(
        request(
            make_server(modules, config), "PUT", "/api/regions/update?id=新手森林",
            payload=REGION_EDIT,
        )
    )

    assert (status, body) == (500, {"success": False, "message": "保存区域配置失败"})
    assert config.regions == INITIAL_REGIONS
    assert regions_file.read_text(encoding="utf-8") == "{"
    assert saved_regions == []


def test_region_without_name_accepts_partial_update(modules):
    config = RecordingRegionConfig()
    del config.regions["新手森林"]["name"]
    original_regions = deepcopy(config.regions)
    payload = {"stamina_cost": 3}
    expected_region = {**original_regions["新手森林"], **payload, "id": "新手森林"}

    status, body = asyncio.run(
        request(
            make_server(modules, config),
            "PUT",
            "/api/regions/update?id=新手森林",
            payload=payload,
        )
    )

    assert (status, body) == (200, {"success": True, "message": "更新成功"})
    assert config.saved_items == [("regions", "新手森林", expected_region)]
    assert config.regions == {**original_regions, "新手森林": expected_region}
    assert config.regions["新手森林"]["id"] == "新手森林"
    assert config.regions["新手森林"]["stamina_cost"] == 3
    assert "name" not in config.regions["新手森林"]
    assert config.regions["新手森林"]["boss"] == "森林守护者"
    assert config.regions["新手森林"]["events"] == ["treasure_chest", "healing_spring"]
    assert config.regions["翠绿草原"] == INITIAL_REGIONS["翠绿草原"]
