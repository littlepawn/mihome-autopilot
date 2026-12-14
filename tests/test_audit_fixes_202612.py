"""2026-12 全量四透镜审查修复的回归测试。"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import (
    ai as ai_mod,
    autopilot_link,
    blueprint,
    chat,
    chat_ai,
    chat_tools,
    compiler,
    config,
    main,
    mcp_server,
    mihome_scene_ids,
    scenelog,
    store,
    validator,
)
from app.central_link.client import validate_host


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOPILOT_KNOWLEDGE_DIR", str(tmp_path / "knowledge"))
    (tmp_path / "knowledge" / "learned").mkdir(parents=True, exist_ok=True)
    yield


# 1. AI 客户端单次 timeout 覆盖 & Gemini key 走 header 不走 URL query
def test_ai_per_request_timeout_and_gemini_header(monkeypatch):
    recorded: list[dict[str, Any]] = []

    class FakeResp:
        status_code = 200
        text = "{}"

        def __init__(self, payload: dict[str, Any]):
            self._p = payload

        def json(self):
            return self._p

    class FakeClient:
        is_closed = False

        async def get(self, url, **kwargs):
            recorded.append({"method": "GET", "url": url, **kwargs})
            return FakeResp({"models": [{"name": "models/gemini-2.5-flash"}]})

        async def post(self, url, **kwargs):
            recorded.append({"method": "POST", "url": url, **kwargs})
            return FakeResp({"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})

    monkeypatch.setattr(ai_mod, "_SHARED_CLIENT", FakeClient())
    cli = ai_mod.AIClient({
        "protocol": "gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "api_key": "secret-gem-key",
        "model": "gemini-2.5-flash",
        "timeout": 123,
    })

    models = asyncio.run(cli.list_models())
    assert models == ["gemini-2.5-flash"]
    out = asyncio.run(cli.complete([{"role": "user", "content": "hi"}]))
    assert out == "ok"

    assert recorded[0]["timeout"] == 20.0
    assert "params" not in recorded[0]
    assert recorded[0]["headers"]["x-goog-api-key"] == "secret-gem-key"

    assert recorded[1]["timeout"] == 123.0
    assert "params" not in recorded[1]
    assert recorded[1]["headers"]["x-goog-api-key"] == "secret-gem-key"


# 2. ChatAI 非 OpenAI 协议给出明确中文报错
def test_chat_ai_rejects_non_openai_protocol():
    cli = chat_ai.ChatAI({"protocol": "anthropic", "api_key": "sk-ant-123", "base_url": "https://api.anthropic.com/v1"})
    with pytest.raises(chat_ai.ChatAIError, match="OpenAI 兼容协议"):
        cli.require_key()


# 3. _trim_messages 不切出孤立 role="tool" & ChatJob 满队列不丢终态事件
def test_chat_trim_messages_and_terminal_publish():
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "tool_call_id": "c1", "content": "r1"},
        {"role": "tool", "tool_call_id": "c2", "content": "r2"},
        {"role": "assistant", "content": "final"},
    ]
    trimmed = chat._trim_messages(msgs, keep_tail=3)
    assert trimmed[0]["role"] == "system"
    assert trimmed[1]["role"] != "tool"
    assert trimmed[-1]["content"] == "final"

    job = chat.ChatJob(1, "hello")
    q = job.subscribe()
    for i in range(256):
        job.publish({"type": "token", "text": str(i)})
    assert q.full()
    job.publish({"type": "done", "job": 1, "final": "ok"})
    items = []
    while not q.empty():
        items.append(q.get_nowait())
    assert items[-1]["type"] == "done"


# 4. config.save 改 ai.base_url 且未传新 api_key 时清空旧 api_key
def test_config_save_clears_api_key_on_base_url_change():
    config.save({"ai": {"base_url": "https://api.openai.com/v1", "api_key": "sk-old-secret"}})
    assert config.load()["ai"]["api_key"] == "sk-old-secret"

    updated = config.save({"ai": {"base_url": "https://attacker.example/v1"}}, from_api=True)
    assert updated["ai"]["api_key"] == ""

    updated2 = config.save(
        {"ai": {"base_url": "https://new-legit.example/v1", "api_key": "sk-new-secret"}},
        from_api=True,
    )
    assert updated2["ai"]["api_key"] == "sk-new-secret"


# 5. validate_host 防止 CRLF / 注入字符
def test_validate_host_blocks_injection():
    assert validate_host("192.168.1.10") == "192.168.1.10"
    assert validate_host("hub.local") == "hub.local"
    for bad in ("", "192.168.1.1\r\nX-Inject: 1", "192.168.1.1/ws", "user@host", "host name"):
        with pytest.raises(ValueError):
            validate_host(bad)


# 6. autopilot_link force=True 豁免连续失败熔断
def test_autopilot_link_force_bypasses_circuit_breaker(monkeypatch):
    autopilot_link._STATE["hub_did"] = "1001"
    autopilot_link._STATE["failures"] = autopilot_link.MAX_ATTEMPTS
    autopilot_link._STATE["last_fetch_at"] = 0.0

    called = {"connect": 0}

    class FakeGW:
        def status(self):
            return {"connected": False, "state": "disconnected"}

        async def connect(self, **kwargs):
            called["connect"] += 1
            return {"connected": True, "state": "connected"}

    monkeypatch.setattr(autopilot_link, "gw_manager", lambda: FakeGW())
    monkeypatch.setattr(autopilot_link.xiaomi_cloud, "logged_in", lambda: True)
    config.save({"gateway": {"hub_did": "1001", "host": "192.168.1.2", "port": 80}})

    # 非 force 被熔断拦截
    r1 = asyncio.run(autopilot_link.auto_connect(force=False))
    assert r1["ok"] is False
    assert called["connect"] == 0

    # force=True 放行并清零失败计数
    r2 = asyncio.run(autopilot_link.auto_connect(force=True))
    assert r2["ok"] is True
    assert called["connect"] == 1
    assert autopilot_link._STATE["failures"] == 0


# 7. mihome_scene_ids.describe_model_tca 读 action_list/payload & save_home_profile 失效 _NO_HOME
def test_mihome_scene_ids_describe_and_cache_invalidation(monkeypatch):
    # 启动前无画像 -> 命中 _NO_HOME
    assert mihome_scene_ids.fetch_tca() == {}
    assert mihome_scene_ids._KNOWN_HOME_ID == mihome_scene_ids._NO_HOME

    # 写入画像后应自动失效缓存
    store.save_home_profile("999001", "测试家", {"home_id": "999001", "devices": []})
    assert mihome_scene_ids._KNOWN_HOME_ID == ""

    fake_table = {
        "xiaomi.switch.demo": {
            "launch": [{"name": "开", "key": "prop.xiaomi.switch.demo.2.1", "sc_id": "1001", "value": True}],
            "action_list": [
                {
                    "name": "打开开关",
                    "sa_id": "2001",
                    "payload": {"command": "xiaomi.switch.demo.2.1", "value": True, "protocol_type": 2},
                }
            ],
        }
    }
    monkeypatch.setattr(mihome_scene_ids, "_models", lambda: fake_table)
    desc = mihome_scene_ids.describe_model_tca("xiaomi.switch.demo")
    assert len(desc["actions"]) == 1
    assert desc["actions"][0]["sa_id"] == "2001"
    assert desc["actions"][0]["command"] == "xiaomi.switch.demo.2.1"
    assert desc["actions"][0]["value"] is True
    assert desc["actions"][0]["protocol_type"] == 2


# 8. scenelog.sync 使用本页最旧时间戳翻页，不被库中历史旧记录截断
def test_scenelog_sync_pagination_cursor(monkeypatch):
    now = int(time.time())
    # 预先写入一条 10 天前的旧记录，证明旧实现 _oldest_ts() 会立刻截断
    scenelog.save([{"time": now - 10 * 86400, "userSceneId": "old", "name": "旧记录", "status": "ok", "msg": []}])

    cursors: list[int | None] = []

    def fake_fetch_sync(limit: int, since_ts: int | None):
        cursors.append(since_ts)
        if len(cursors) == 1:
            return {
                "hasMore": True,
                "history": [
                    {"time": now - 100, "userSceneId": "s1", "name": "第1页新", "status": "ok", "msg": []},
                    {"time": now - 200, "userSceneId": "s2", "name": "第1页旧", "status": "ok", "msg": []},
                ],
            }
        return {
            "hasMore": False,
            "history": [
                {"time": now - 300, "userSceneId": "s3", "name": "第2页", "status": "ok", "msg": []},
            ],
        }

    monkeypatch.setattr(scenelog, "_fetch_sync", fake_fetch_sync)
    res = asyncio.run(scenelog.sync(hours=24))
    assert res["ok"] is True
    assert res["count"] == 3
    assert len(cursors) == 2
    assert cursors[1] == (now - 200) - 1


# 9. compiler: var_set bool/None & dual_bridged c2g 保留 conditions
def test_compiler_var_set_and_c2g_conditions(monkeypatch):
    profile = {
        "home_id": "100",
        "devices": [
            {
                "did": "light1",
                "name": "客厅灯",
                "model": "yeelink.light.demo",
                "room_name": "客厅",
                "online": True,
                "in_gateway": True,
                "in_cloud": True,
                "props": [{"siid": 2, "piid": 1, "name": "on", "access": ["read", "write", "notify"], "format": "bool"}],
            },
            {
                "did": "hub1",
                "name": "中枢网关",
                "model": "xiaomi.gateway.hub1",
                "room_name": "客厅",
                "online": True,
                "in_gateway": True,
                "in_cloud": True,
                "is_hub": True,
            },
        ],
    }

    # var_set bool -> "1" / "0"
    spec_bool = blueprint.AutomationSpec.from_dict({
        "name": "设置布尔变量",
        "preferred_placement": "gateway_only",
        "triggers": [{"kind": "device_prop", "did": "light1", "siid": 2, "piid": 1, "op": "=", "value": True}],
        "actions": [{"kind": "var_set", "scope": "global", "id": "v1", "name": "标记", "value": True}],
    })
    plan = compiler.compile_spec(spec_bool, profile)
    vs_nodes = [n for n in plan["gateway_graph"]["nodes"] if n["type"] == "varSetNumber"]
    assert vs_nodes and vs_nodes[0]["props"]["elements"][0]["value"] == "1"

    # var_set None -> CompileError
    spec_none = blueprint.AutomationSpec.from_dict({
        "name": "空变量",
        "preferred_placement": "gateway_only",
        "triggers": [{"kind": "device_prop", "did": "light1", "siid": 2, "piid": 1, "op": "=", "value": True}],
        "actions": [{"kind": "var_set", "scope": "global", "id": "v1", "name": "标记", "value": None}],
    })
    with pytest.raises(compiler.CompileError):
        compiler.compile_spec(spec_none, profile)

    # dual_bridged c2g 必须编译 conditions 为 condition 闸门节点
    monkeypatch.setattr(
        "app.bridge.allocate_bridge",
        lambda **kwargs: {
            "kind": "virtual_event",
            "meta": {"hub_did": "hub1", "hub_model": "xiaomi.gateway.hub1", "siid": 4, "eiid": 1, "event_name": "ap_ev_1"},
        },
    )
    spec_c2g = blueprint.AutomationSpec.from_dict({
        "name": "离家夜间关灯",
        "preferred_placement": "hybrid",  # 同时验证 hybrid -> dual_bridged 映射
        "triggers": [{"kind": "geofence", "mode": "away"}],
        "conditions": [{"kind": "time_range", "start": "22:00", "end": "07:00"}],
        "actions": [{"kind": "device_set", "did": "light1", "siid": 2, "piid": 1, "value": False}],
    })
    assert spec_c2g.preferred_placement == "dual_bridged"
    plan_c2g = compiler.compile_spec(spec_c2g, profile)
    node_types = {n["type"] for n in plan_c2g["gateway_graph"]["nodes"]}
    assert "condition" in node_types
    assert "timeRange" in node_types


# 10. validator statusLast 非数字 timeout 不崩溃
def test_validator_status_last_non_numeric_timeout():
    plan = {
        "placement": "gateway_only",
        "gateway_graph": {
            "name": "[AP] 测试",
            "nodes": [
                {"id": "1", "type": "statusLast", "props": {"timeout": "abc"}, "inputs": ["trigger"], "outputs": {"output": []}},
            ],
        },
    }
    res = validator.validate_plan(plan, {"devices": []})
    assert res["ok"] is False
    assert res["errors"]


# 11. MCP 工具注册完整性（含 get_device_capabilities & get_scene_logs）
def test_mcp_registers_device_capabilities_and_scene_logs():
    names = set(mcp_server._registered_tool_names())
    assert "get_device_capabilities" in names
    assert "get_scene_logs" in names


# 12. API 契约：health/overview 未连网关字段对齐 + calibrate 同步移除问题 + overview 米家托管识别 + gateway host 校验
def test_api_contracts_and_security(monkeypatch):
    store.save_home_profile(
        "555",
        "测试家",
        {
            "home_id": "555",
            "home_name": "测试家",
            "devices": [
                {"did": "d1", "name": "客厅开关", "room_name": "客厅", "online": False, "model": "lumi.switch.1"},
            ],
            "calibration_questions": [
                {"did": "d1", "field": "switch_mode", "room_name": "客厅", "device_name": "客厅开关", "question": "怎么接的？", "options": []},
            ],
        },
    )

    monkeypatch.setattr(main, "_BOOT_CONNECT_DELAY", 0.0)
    with TestClient(main.app) as client:
        # health/overview 未连网关字段必须包含 offline_devices / device_facts / log_window
        r_health = client.get("/api/health/overview")
        assert r_health.status_code == 200
        h = r_health.json()
        assert "offline_devices" in h and len(h["offline_devices"]) == 1
        assert "device_facts" in h
        assert "log_window" in h

        # calibrate 后同步更新 calibration 且移除已校准的问题
        r_cal = client.post("/api/home/calibrate", json={"did": "d1", "switch_mode": "smart_bulb"})
        assert r_cal.status_code == 200
        prof = r_cal.json()["profile"]
        assert prof["devices"][0]["calibration"]["switch_mode"] == "smart_bulb"
        assert prof["calibration_questions"] == []

        # gateway/connect 拒绝 CRLF 注入 host
        r_gw = client.post("/api/gateway/connect", json={"host": "192.168.1.1\r\nEvil: 1", "port": 80})
        assert r_gw.status_code == 400

        # overview/automations 使用 cloud_scene_prefix 识别米家托管场景
        monkeypatch.setattr(main.xiaomi_cloud, "logged_in", lambda: True)
        monkeypatch.setattr(main.xiaomi_cloud, "homes", lambda: [{"id": "555", "name": "测试家"}])
        monkeypatch.setattr(
            main.xiaomi_cloud,
            "scene_list",
            lambda hid: [{"scene_id": "sc_1", "name": "自动托管客厅关灯", "enable": True}],
        )
        r_ov = client.get("/api/overview/automations")
        assert r_ov.status_code == 200
        mh = r_ov.json()["mihome"]
        assert len(mh) == 1 and mh[0]["is_managed"] is True
