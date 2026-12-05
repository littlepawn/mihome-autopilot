"""基于实机与官方极客版协议比对新增的校验、节点、云端与日志增强单测。"""
from __future__ import annotations

import time
from typing import Any

import pytest

from app import compiler, gateway, inspector, scenelog, validator, xiaomi_cloud


def _base_node(
    nid: str,
    ntype: str,
    *,
    inputs: dict[str, Any] | None = None,
    outputs: dict[str, list[str]] | None = None,
    props: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": nid,
        "type": ntype,
        "cfg": {"pos": {"x": 0, "y": 0, "width": 190, "height": 148}, "name": ntype, "version": 1},
        "inputs": inputs if inputs is not None else {},
        "outputs": outputs if outputs is not None else {"output": []},
        "props": props if props is not None else {},
    }


def _validate_nodes(nodes: list[dict[str, Any]], *devs: dict[str, Any]) -> dict[str, Any]:
    plan = {"placement": "gateway_only", "gateway_graph": {"nodes": nodes}}
    profile = {"devices": list(devs), "hub_dids": ["hub1"]}
    return validator.validate_plan(plan, profile)


def test_timerange_into_logic_and_is_valid() -> None:
    """实机验证：timeRange -> logicAnd.inputN 是合法的状态连线，不应误拦截。"""
    nodes = [
        _base_node("tr1", "timeRange", outputs={"output": ["and1.input0"]}),
        _base_node(
            "di1",
            "deviceInput",
            outputs={"output": ["and1.input1"]},
            props={"did": "d1", "siid": 2, "piid": 1, "dtype": "boolean", "operator": "=", "v1": True},
        ),
        _base_node("and1", "logicAnd", inputs={"input0": None, "input1": None}),
    ]
    res = _validate_nodes(nodes, {"did": "d1", "name": "传感器", "urn": ""})
    assert res["ok"], f"unexpected errors: {res['errors']}"


def test_pin_color_rejects_event_only_into_state_input() -> None:
    nodes = [
        _base_node("ac1", "alarmClock", outputs={"output": ["and1.input0"]}),
        _base_node("and1", "logicAnd", inputs={"input0": None}),
    ]
    res = _validate_nodes(nodes)
    assert not res["ok"]
    assert any("瞬态事件" in e for e in res["errors"])


def test_nop_forbids_edges() -> None:
    nodes = [
        _base_node("ol1", "onLoad", outputs={"output": ["note1.input"]}),
        _base_node("note1", "nop"),
    ]
    res = _validate_nodes(nodes)
    assert not res["ok"]
    assert any("nop" in e for e in res["errors"])


def test_var_set_number_expression_validation() -> None:
    good_nodes = [
        _base_node("ol1", "onLoad", outputs={"output": ["vs1.input"]}),
        _base_node(
            "vs1",
            "varSetNumber",
            inputs={"input": None},
            props={
                "id": "V1",
                "scope": "local",
                "elements": [
                    {"type": "const", "value": "ceil((now()-"},
                    {"type": "var", "id": "V1"},
                    {"type": "const", "value": ")/60)"},
                ],
            },
        ),
    ]
    res_ok = _validate_nodes(good_nodes)
    assert res_ok["ok"], res_ok["errors"]

    bad_nodes = [
        _base_node("ol1", "onLoad", outputs={"output": ["vs1.input"]}),
        _base_node(
            "vs1",
            "varSetNumber",
            inputs={"input": None},
            props={
                "id": "V1",
                "scope": "local",
                "elements": [{"type": "const", "value": "unknownFn(1)"}],
            },
        ),
    ]
    res_bad = _validate_nodes(bad_nodes)
    assert not res_bad["ok"]
    assert any("表达式非法" in e for e in res_bad["errors"])


def test_push_available_false_emits_warning() -> None:
    nodes = [
        _base_node(
            "di1",
            "deviceInput",
            props={"did": "d1", "siid": 2, "piid": 1, "dtype": "boolean", "operator": "=", "v1": True},
        )
    ]
    res = _validate_nodes(nodes, {"did": "d1", "name": "吸顶灯", "urn": "", "pushAvailable": False})
    assert res["ok"]
    assert any("pushAvailable=false" in w for w in res["warnings"])


def test_non_alnum_node_id_warns_without_blocking() -> None:
    nodes = [_base_node("on_load_1", "onLoad")]
    res = _validate_nodes(nodes)
    assert res["ok"]
    assert any("非字母数字" in w for w in res["warnings"])


def test_float_between_and_new_node_types() -> None:
    assert compiler.normalize_operator("between", "float") == "between"
    for ntype in ("onlyNTimes", "counter", "modeSwitch", "deviceInputSetVar", "deviceGetSetVar"):
        assert ntype in compiler._NODE_INPUT_PORTS
        assert ntype in inspector._TYPE_LABELS


def test_fetch_gateway_url_and_prop_get_datasource(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[tuple[str, dict[str, Any]]] = []

    def fake_api(path: str, data: dict[str, Any]) -> dict[str, Any]:
        captured.append((path, data))
        if "rpc" in path:
            return {"code": 0, "result": {"url": "http://192.168.1.1:8086"}}
        return {"code": 0, "result": [{"did": "d1", "siid": 2, "piid": 1, "value": True}]}

    monkeypatch.setattr(xiaomi_cloud, "_api", fake_api)
    assert xiaomi_cloud.fetch_gateway_url("hub123") == "http://192.168.1.1:8086"
    assert captured[0] == ("/app/home/rpc/hub123", {"method": "miIO.get_autowebconfig_url", "params": []})

    xiaomi_cloud.prop_get("d1", [{"siid": 2, "piid": 1}], datasource=2)
    assert captured[1][1]["datasource"] == 2


def test_parse_gateway_logs_supports_r_lines() -> None:
    now_ms = int(time.time() * 1000)
    raw = [
        f'3|{now_ms}|r|g1|{{"enable":true}}',
        f'3|{now_ms - 1000}|r|g1|{{"enable":false}}',
    ]
    rows = scenelog.parse_gateway_logs(raw, {"g1": "测试规则"}, hours=1.0)
    assert len(rows) == 2
    assert rows[0]["kind"] == "rule"
    assert "规则启用" in rows[0]["text"]
    assert "规则停用" in rows[1]["text"]


@pytest.mark.asyncio
async def test_get_logs_chronological_and_dedup(monkeypatch: pytest.MonkeyPatch) -> None:
    gw = gateway.GatewayManager()
    pages = {0: "line_new_1\nline_new_2", 1: "line_old_1\nline_old_2", 2: "line_old_1\nline_old_2"}

    async def fake_call(method: str, params: dict[str, Any], timeout: float = 25.0) -> str:
        return pages.get(params["num"], "")

    monkeypatch.setattr(gw, "call", fake_call)
    rows = await gw.get_logs(pages=3)
    assert rows == ["line_old_1", "line_old_2", "line_new_1", "line_new_2"]
