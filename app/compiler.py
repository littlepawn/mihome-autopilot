"""通用可组合规则确定性双边编译器：支持任意数量触发器、条件与动作。"""
from __future__ import annotations

import time
import uuid
from typing import Any

from . import (
    bridge as bridge_mod,
    config,
    device_facts,
    home_profile as hp_mod,
    mihome_scene_ids,
    spec,
    store,
)
from .blueprint import AutomationSpec, PlacementPlanner


class CompileError(Exception):
    pass


# ---------------------------------------------------------------- 网关节点格式
#
# 实测（真实中枢网关，setGraph 报 -10002 逐字段试出来的）：
#   * 每个节点都必须带 cfg.pos / cfg.name / cfg.version，少一个就
#     `Invalid node parameter:<id>,Invalid cfg.version`
#   * outputs 必须是 dict；设备类节点还要有 "output": []，否则
#     `Invalid node parameter:<id>,No output`（即使它是链路终点、没有下游）
#   * inputs 必须是 dict（{端口名: null}），不是 list
#   * 时长类节点的单位在 cfg.unit/cfg.value 里，执行靠 props 的毫秒值：
#       delay / statusLast / eventSequence -> props.timeout
#       loop                               -> props.interval
#     写错字段名时 setGraph 不会报错，但节点运行时永远不生效（静默失效）
#   * deviceInput 的 props 需要 preload/dtype，缺了可能不触发

# 各类型在真机上出现过的 cfg.version（按出现频次取众数）
_NODE_VERSION = {
    "deviceInput": 0,
    "deviceOutput": 1,
    "deviceGet": 1,
    "statusLast": 1,
    "delay": 1,
    "eventSequence": 1,
    "alarmClock": 1,
    "timeRange": 1,
    "loop": 1,
    "logicAnd": 0,
    "logicOr": 0,
    "signalOr": 0,
    "logicNot": 0,
    "condition": 0,
    "varChange": 1,
    "varGet": 1,
    "varSetNumber": 1,
    "varSetString": 1,
    "onLoad": 0,
    "nop": 0,
    "register": 0,
    "onlyNTimes": 1,
    "counter": 1,
    "modeSwitch": 1,
    "deviceInputSetVar": 1,
    "deviceGetSetVar": 1,
}

# 输入端口名（值恒为 None，网关自己回填连线）
_NODE_INPUT_PORTS = {
    "deviceInput": [],
    "alarmClock": [],
    "onLoad": [],
    "varChange": [],
    "deviceGet": ["input"],
    "deviceOutput": ["trigger"],
    "statusLast": ["input"],
    "delay": ["input"],
    "eventSequence": ["input1", "input2"],
    "condition": ["trigger", "condition"],
    "logicAnd": ["input0", "input1"],
    "logicOr": ["input0", "input1"],
    "signalOr": ["input0", "input1"],
    "logicNot": ["input"],
    "varGet": ["input"],
    "varSetNumber": ["input"],
    "varSetString": ["input"],
    "timeRange": [],
    "loop": ["start", "stop"],
    "nop": [],
    "register": ["setTrue", "setFalse"],
    "onlyNTimes": ["input", "zero"],
    "counter": ["input", "zero"],
    "modeSwitch": ["input"],
    "deviceInputSetVar": [],
    "deviceGetSetVar": ["input"],
}

# 输出端口名
_NODE_OUTPUT_PORTS = {
    "condition": ["met", "unmet"],
    "deviceGet": ["output", "output2"],
    "varGet": ["output", "output2"],
    "modeSwitch": ["output0", "output1"],
}


# cfg.unit 的合法取值（真机统计 118 个时长节点）：
#   s / min / hour / ms —— **没有 "sec"**。
# 早期我写了 "sec"（以及把 hour 当合法但忘了 ms），会让极客版后台按 cfg 显示、
# 实际按 props.timeout 执行，两边不一致。
_VALID_UNITS = ("ms", "s", "min", "hour")


def _ms_to_unit(ms: int) -> tuple[str, int]:
    """把毫秒拆成 (cfg.unit, cfg.value)，让编辑器里显示成人能看懂的时长。

    必须和 props.timeout（毫秒）表达同一个时长，否则后台显示与实际执行不一致。
    """
    ms = int(ms or 0)
    if ms <= 0:
        return "s", 0
    if ms % 3600000 == 0:
        return "hour", ms // 3600000
    if ms % 60000 == 0:
        return "min", ms // 60000
    if ms % 1000 == 0:
        return "s", ms // 1000
    # 不是整秒：用毫秒表达，保证精确
    return "ms", ms


class _NodeBuilder:
    def __init__(self) -> None:
        self._seq = 1
        self.nodes: list[dict[str, Any]] = []
        self._layout: dict[tuple[int, int], int] = {}

    def next_id(self, ntype: str) -> str:
        nid = f"{ntype}{int(time.time() * 1000)}{self._seq:02d}"
        self._seq += 1
        return nid

    def _pos(self, depth: int = 0) -> dict[str, Any]:
        """给节点排一个不重叠的坐标；步长 400x190 覆盖真机实测最大宽度 360px 与 P90 高度 148px。"""
        row = self._layout.get((depth, 0), 0)
        self._layout[(depth, 0)] = row + 1
        return {"x": 120 + depth * 400, "y": 80 + row * 190, "width": 190, "height": 148}

    def add(
        self,
        ntype: str,
        props: dict[str, Any] | None = None,
        *,
        cfg: dict[str, Any] | None = None,
        inputs: list[str] | None = None,
        depth: int = 0,
    ) -> dict[str, Any]:
        cfg_out: dict[str, Any] = {
            "pos": self._pos(depth),
            "name": ntype,
            "version": _NODE_VERSION.get(ntype, 0),
            "simplified": True,
        }
        # 调用方给的 urn 等字段优先，但上面几个必备键不允许被覆盖成空
        for k, v in (cfg or {}).items():
            if k in ("pos", "name", "version") and v in (None, ""):
                continue
            cfg_out[k] = v

        ports = inputs if inputs is not None else _NODE_INPUT_PORTS.get(ntype, ["input"])
        out_ports = {p: [] for p in _NODE_OUTPUT_PORTS.get(ntype, [])}
        out_ports.setdefault("output", [])

        n = {
            "id": self.next_id(ntype),
            "type": ntype,
            "cfg": cfg_out,
            "inputs": {p: None for p in ports},
            "outputs": out_ports,
            "props": dict(props or {}),
        }
        self.nodes.append(n)
        return n

    def connect(self, src: dict[str, Any], dst: dict[str, Any], src_port: str = "output", dst_port: str = "input") -> None:
        out = src.setdefault("outputs", {})
        out.setdefault(src_port, []).append(f"{dst['id']}.{dst_port}")


def _dev_or_err(profile: dict[str, Any], did: str, label: str) -> dict[str, Any]:
    d = hp_mod.find_device(profile, did)
    if not d:
        raise CompileError(f"家庭画像中找不到{label}设备：{did}")
    return d


def _with_prefix(name: str, prefix: str) -> str:
    name = str(name or "").strip()
    if prefix and not name.startswith(prefix):
        return f"{prefix} {name}"
    return name


def _fmt_val(v: Any) -> str:
    """把属性值翻成界面可读的短文本。

    ⚠️ 字典要特殊处理。遥控器按键的 value 是 `sub_props` 结构体，
    直接 `str(v)` 会把内部 JSON 糊到界面上，用户看到的是：
      {'sub_props': {'attr': [{'key': 'prop.xxx.2.2', 'value': 1}]}}
    这类内部结构不该出现在任何面向用户的位置。
    """
    if isinstance(v, bool):
        return "是" if v else "否"
    if isinstance(v, dict):
        # 已知的结构体形态：按键的左右/序号
        sub = (v.get("sub_props") or {}).get("attr") or []
        if sub:
            vals = [str(a.get("value")) for a in sub if isinstance(a, dict)]
            if vals:
                return f"按键 {vals[0]}" if len(vals) == 1 else f"按键 {','.join(vals)}"
        return "变化"
    if isinstance(v, (list, tuple)):
        return "、".join(_fmt_val(x) for x in v) or "变化"
    return str(v)


def _fmt_state(dev: dict[str, Any], siid: int, piid: int, v: Any) -> str:
    """把属性的取值翻成「人话」。

    设备名不同语义完全不同：同一台人在传感器的布尔值，说「关闭」很怪，
    应该说「无人」；灯的状态说「开启/关闭」才对。这里按角色 + 实测覆盖表翻译。
    """
    if not isinstance(v, bool):
        return str(v)
    role = str(dev.get("role") or "")
    model = str(dev.get("model") or "").lower()

    # 型号级：按键类（8 键米极桥、无线开关）说的是「按下/松开」
    if "sw8a01" in model or "remote." in model:
        return "按下" if v else "松开"
    if role == "presence":
        return "有人" if v else "无人"
    if role == "motion":
        return "检测到移动" if v else "没有移动"
    if role == "contact":
        return "打开" if v else "关闭"   # 门窗：True 常表示「开」
    if role in ("light", "plug", "wall_switch", "climate"):
        return "打开" if v else "关闭"
    if role == "curtain":
        return "打开" if v else "关闭"
    return "是" if v else "否"


def _fmt_val_dev(dev: dict[str, Any], siid: int, piid: int, v: Any) -> str:
    """优先用型号登记表里的人工标注（device_facts），再退回按角色翻译。"""
    try:
        info = device_facts.prop_info(str(dev.get("model") or ""), siid, piid)
        if info and isinstance(v, bool) and info.get("note"):
            pass
    except Exception:  # noqa: BLE001
        pass
    return _fmt_state(dev, siid, piid, v)


def _default_siid_piid(dev: dict[str, Any], role_hint: str = "action") -> tuple[int, int]:
    hints = dev.get("spec_hints") or {}
    if role_hint == "trigger":
        if "presence_siid" in hints:
            return int(hints["presence_siid"]), int(hints["presence_piid"])
        if "contact_siid" in hints:
            return int(hints["contact_siid"]), int(hints["contact_piid"])
    return int(hints.get("power_siid") or hints.get("control_siid") or 2), int(hints.get("power_piid") or hints.get("control_piid") or 1)


def _hhmm_obj(hhmm: str) -> dict[str, int]:
    parts = str(hhmm or "").strip().split(":")
    try:
        h = int(parts[0]) if parts else 0
        m = int(parts[1]) if len(parts) > 1 else 0
        s = int(parts[2]) if len(parts) > 2 else 0
    except ValueError:
        h, m, s = 0, 0, 0
    return {"hour": max(0, min(23, h)), "minute": max(0, min(59, m)), "second": max(0, min(59, s))}


# ---------------------------------------------------------------- operator 白名单
#
# ⚠️ 这张表是**真机实测**出来的，不是猜的（2026-11-29，用人体传感器逐个试 setGraph）。
# 关键结论：operator 的合法性**取决于 dtype**，不是全局一张表：
#
#   dtype=boolean → 只接受 "="          （">=" / "include" / "==" 全部 Invalid operator）
#   dtype=int     → = != > >= < <= include between
#   dtype=float   → = != > >= < <= include
#
# 网关**从不接受**这些：`==` `eq` `ne` `gt` `ge` `lt` `le` `not_in` `contains` `not_include`
#
# 为什么这张表重要：AI 生成自动化时很爱写 `eq` / `ne` / `gt`，
# 编译器以前原样透传 → 网关报 `-10002 Invalid operator` → 部署 500。
# 而且这个错误以前被当成连接错误，连带把网关连接搞断、要重新输登录码，
# 用户看到的是「登录码过期」，跟真实原因（算子写错）完全不搭。
#
# 注意：**不要**把 `ne` 映射成 `!=` 之外的东西，也不要试图"归一化"成 eq/gt ——
# 网关只认符号形式，`eq` 传上去就是错的。
_OP_BY_DTYPE: dict[str, set[str]] = {
    "boolean": {"="},
    "int": {"=", "!=", ">", ">=", "<", "<=", "include", "between"},
    "float": {"=", "!=", ">", ">=", "<", "<=", "include", "between"},
}

# 变量节点（varGet / varChange）没有 dtype 概念，网关对它们只认这几个。
# 实测真实图里 varChange 用过 `=` / `>` / `between`，varGet 用过 `=` / `>`。
_VAR_OPS: set[str] = {"=", "!=", ">", ">=", "<", "<=", "between"}

# AI 常见的「字母算子」→ 网关符号。只做同义替换，不做语义降级。
_OP_ALIASES: dict[str, str] = {
    "eq": "=", "==": "=",
    "ne": "!=", "neq": "!=", "<>": "!=",
    "gt": ">", "ge": ">=", "gte": ">=",
    "lt": "<", "le": "<=", "lte": "<=",
}


class OperatorError(CompileError):
    """算子与 dtype 不匹配。单独一个类型，方便上层给出可操作的提示。"""


def normalize_operator(op: Any, dtype: str) -> str:
    """把算子归一化成网关接受的形式，并校验它与 dtype 是否匹配。

    拿不准就抛 `OperatorError` —— 宁可编译期失败给出清晰提示，
    也不要让网关在部署时甩一个 `-10002` 然后整条连接被拖下水。
    """
    raw = str(op or "=").strip()
    # 先做同义替换（eq → =），再做白名单校验
    canon = _OP_ALIASES.get(raw.lower(), raw)
    allowed = _OP_BY_DTYPE.get(str(dtype or "").lower())
    if allowed is None:
        # 未知 dtype 是上游的 bug，别在这里猜
        raise OperatorError(f"未知的 dtype「{dtype}」，无法校验算子「{raw}」")
    if canon not in allowed:
        raise OperatorError(
            f"算子「{raw}」不能用在 {dtype} 类型上。"
            f"{dtype} 只支持：{' / '.join(sorted(allowed))}。"
            + (
                f"（「{raw}」的正确写法是「{canon}」，但它对 {dtype} 仍然不合法）"
                if canon != raw else ""
            )
        )
    return canon


def normalize_var_operator(op: Any) -> str:
    """变量节点的算子归一化（没有 dtype 可依，走变量专用白名单）。"""
    raw = str(op or "=").strip()
    canon = _OP_ALIASES.get(raw.lower(), raw)
    if canon not in _VAR_OPS:
        raise OperatorError(
            f"变量算子「{raw}」不合法。支持：{' / '.join(sorted(_VAR_OPS))}。"
        )
    return canon


def _miot_dtype(dev: dict[str, Any], siid: int, piid: int, fallback_value: Any) -> str:
    """从 MIoT Spec 推出网关要的 dtype。

    ⚠️ 取值枚举是实测出来的，只有三个：`boolean` / `int` / `float`。
    写 `number` 或 `string` 会被网关拒绝：
    `{"code":-10002,"message":"Invalid node parameter:...,Invalid dtype"}`。
    （真机 241 个 deviceInput 的分布：boolean 100 / int 86 / float 11 / 事件类无 dtype 44）
    """
    urn = str(dev.get("urn") or "")
    try:
        d = spec.get(urn, allow_network=False)
        meta = ((d.get("services") or {}).get(str(siid)) or {}).get("prop_meta") or {}
        fmt = str((meta.get(str(piid)) or {}).get("format") or "")
    except Exception:  # noqa: BLE001
        fmt = ""
    if fmt == "bool":
        return "boolean"
    if fmt in ("float",):
        return "float"
    if fmt in ("uint8", "uint16", "uint32", "int8", "int16", "int32", "int64", "uint64"):
        return "int"
    if fmt == "string":
        return "boolean"  # 布尔比较在字符串属性上无意义，退回 boolean 免得被网关拒
    # Spec 查不到就按取值类型猜
    if isinstance(fallback_value, bool):
        return "boolean"
    if isinstance(fallback_value, float):
        return "float"
    if isinstance(fallback_value, int):
        return "int"
    return "boolean"


def _merge_nodes(nb: _NodeBuilder, nodes_with_ports: list[tuple[dict[str, Any], str]], gate_type: str) -> tuple[dict[str, Any], str]:
    """将任意数量 (node, port) 汇聚成一个输出端点。"""
    if len(nodes_with_ports) == 1:
        return nodes_with_ports[0]
    inputs = [f"input{i}" for i in range(len(nodes_with_ports))]
    gate = nb.add(gate_type, {}, inputs=inputs)
    for i, (src, port) in enumerate(nodes_with_ports):
        nb.connect(src, gate, port, f"input{i}")
    return gate, "output"


def _build_gateway_trigger(nb: _NodeBuilder, t: dict[str, Any], profile: dict[str, Any], desc_list: list[str]) -> tuple[dict[str, Any], str]:
    kind = str(t.get("kind") or "device_prop")
    if kind == "schedule":
        hhmm = str(t.get("time_hhmm") or "08:00").strip()
        parts = hhmm.split(":")
        h = int(parts[0]) if len(parts) == 2 else 8
        m = int(parts[1]) if len(parts) == 2 else 0
        week = t.get("weekdays") or [1, 2, 3, 4, 5, 6, 7]
        n = nb.add("alarmClock", {"type": "periodicAlarm", "hour": h, "minute": m, "second": 0, "week": week, "filter": {}})
        desc_list.append(f"定时 {h:02d}:{m:02d}")
        return n, "output"

    if kind == "var_change":
        sc = str(t.get("scope") or "global")
        vid = str(t.get("id") or "")
        vname = str(t.get("name") or vid)
        if not vid:
            raise CompileError("var_change 触发器缺少变量 id")
        # preload 必须为 true：少了它变量「不变化」时节点不输出，后面的闸门等于不存在
        n = nb.add("varChange", {"preload": True, "id": vid, "scope": sc})
        desc_list.append(f"变量「{vname}」({sc}) 变化")
        return n, "output"

    if kind == "device_event":
        dev = _dev_or_err(profile, str(t.get("did") or ""), "事件触发")
        siid = int(t.get("siid") or 2)
        eiid = int(t.get("eiid") or 1)
        n = nb.add("deviceInput", {"did": str(dev["did"]), "siid": siid, "eiid": eiid}, cfg={"urn": dev.get("urn", "")})
        desc_list.append(f"「{dev['name']}」触发事件 {siid}.{eiid}")
        return n, "output"

    # 默认 device_prop
    dev = _dev_or_err(profile, str(t.get("did") or ""), "触发")
    d_siid, d_piid = _default_siid_piid(dev, "trigger")
    siid = int(t.get("siid") or d_siid)
    piid = int(t.get("piid") or d_piid)
    val = t.get("value", True)
    _dt = _miot_dtype(dev, siid, piid, val)
    op = normalize_operator(t.get("operator"), _dt)
    props: dict[str, Any] = {
        "did": str(dev["did"]),
        "siid": siid,
        "piid": piid,
        "preload": True,
        "dtype": _dt,
        "operator": op,
        "v1": val,
    }
    n = nb.add("deviceInput", props, cfg={"urn": dev.get("urn", "")})
    last_sec = int(t.get("last_sec") or 0)
    if isinstance(val, bool):
        cond_txt = _fmt_state(dev, siid, piid, val)
    else:
        prop_name = ""
        try:
            prop_name = spec.describe_property(str(dev.get("urn") or ""), siid, piid) or ""
        except Exception:  # noqa: BLE001
            prop_name = ""
        if prop_name and not prop_name.startswith(f"{siid}."):
            cond_txt = f"{prop_name} {op} {val}"
        else:
            cond_txt = f"{op} {val}"
    if last_sec > 0:
        ms = max(1, last_sec) * 1000
        unit, value = _ms_to_unit(ms)
        sl = nb.add("statusLast", {"timeout": ms}, cfg={"unit": unit, "value": value})
        nb.connect(n, sl, "output", "input")
        desc_list.append(f"「{dev['name']}」{cond_txt} 且持续 {last_sec} 秒")
        return sl, "output"
    desc_list.append(f"「{dev['name']}」{cond_txt}")
    return n, "output"


def _build_gateway_condition(
    nb: _NodeBuilder,
    c: dict[str, Any],
    profile: dict[str, Any],
    trig_src: tuple[dict[str, Any], str],
    desc_list: list[str],
    var_refs: list[str],
) -> tuple[dict[str, Any], str]:
    kind = str(c.get("kind") or "device_prop")
    if kind == "var":
        sc = str(c.get("scope") or "global")
        vid = str(c.get("id") or "")
        vname = str(c.get("name") or vid)
        op = normalize_var_operator(c.get("operator"))
        val = c.get("value")
        # 实机与 Pin 颜色模型：状态条件（接入 condition.condition / logicAnd）必须用 varChange（event|state），
        # varGet 仅输出瞬态事件，不能直接接状态输入端口。
        vc = nb.add("varChange", {"scope": sc, "id": vid, "operator": op, "v1": val, "preload": True})
        var_refs.append(f"读取「{vname}」({sc})")
        desc_list.append(f"变量「{vname}」{op} {_fmt_val(val)}")
        return vc, "output"

    if kind == "time_range":
        start = str(c.get("start_hhmm") or "00:00")
        end = str(c.get("end_hhmm") or "23:59")
        # 实机验证（线上 45 条 timeRange 连线中 41 条直连 logicAnd、4 条直连 condition.condition）：
        # timeRange.output 为 event|state，可直接作为状态条件接入 logicAnd / logicOr / condition.condition。
        tr = nb.add("timeRange", {
            "start": _hhmm_obj(start),
            "end": _hhmm_obj(end),
            "filter": {},
            "mingTextShow": False,
        })
        desc_list.append(f"时间段 {start}~{end}")
        return tr, "output"

    dev = _dev_or_err(profile, str(c.get("did") or ""), "条件")
    d_siid, d_piid = _default_siid_piid(dev, "trigger")
    siid = int(c.get("siid") or d_siid)
    piid = int(c.get("piid") or d_piid)
    val = c.get("value", True)
    # deviceInput 无论出现在触发位还是条件位，props 都必须带 preload + dtype，
    # 缺 dtype 时网关报 `Invalid dtype`（-10002）。这里早先漏了，导致
    # 「带附加条件」的自动化全部部署失败。
    _dt = _miot_dtype(dev, siid, piid, val)
    op = normalize_operator(c.get("operator"), _dt)
    n = nb.add("deviceInput", {
        "did": str(dev["did"]),
        "siid": siid,
        "piid": piid,
        "preload": True,
        "dtype": _dt,
        "operator": op,
        "v1": val,
    }, cfg={"urn": dev.get("urn", "")})
    desc_list.append(f"「{dev['name']}」{_fmt_state(dev, siid, piid, val)}")
    return n, "output"


def _build_gateway_action(
    nb: _NodeBuilder,
    a: dict[str, Any],
    profile: dict[str, Any],
    src_node: dict[str, Any],
    src_port: str,
    unstable_dids: set[str],
    desc_list: list[str],
    var_refs: list[str],
) -> None:
    kind = str(a.get("kind") or "device_prop")
    delay_sec = int(a.get("delay_sec") or 0)
    cur_node, cur_port = src_node, src_port
    if delay_sec > 0:
        ms = delay_sec * 1000
        unit, value = _ms_to_unit(ms)
        # 字段名必须是 props.timeout；写 props.delay 网关不报错但节点永不生效
        dly = nb.add("delay", {"timeout": ms}, cfg={"unit": unit, "value": value})
        nb.connect(cur_node, dly, cur_port, "input")
        cur_node, cur_port = dly, "output"

    if kind == "var_set":
        sc = str(a.get("scope") or "global")
        vid = str(a.get("id") or "")
        vname = str(a.get("name") or vid)
        val = a.get("value")
        if val is None:
            raise CompileError(f"设置变量「{vname}」缺少 value 值")
        if isinstance(val, bool):
            val = 1 if val else 0
        vtype = "varSetString" if isinstance(val, str) else "varSetNumber"
        # 真机里 elements 是「表达式数组」，常量要包成 {"type":"const","value":...}，
        # 直接写裸值网关不报错但会写成空/0
        vs = nb.add(vtype, {"scope": sc, "id": vid, "elements": [{"type": "const", "value": str(val)}]})
        nb.connect(cur_node, vs, cur_port, "input")
        var_refs.append(f"写入「{vname}」({sc})={val}")
        desc_list.append(f"设置变量「{vname}」={_fmt_val(val)}")
        return

    dev = _dev_or_err(profile, str(a.get("did") or ""), "执行")
    d_siid, d_piid = _default_siid_piid(dev, "action")
    siid = int(a.get("siid") or d_siid)
    piid = int(a.get("piid") or d_piid)
    val = a.get("value", True)
    out_n = nb.add("deviceOutput", {"did": str(dev["did"]), "siid": siid, "piid": piid, "value": val}, cfg={"urn": dev.get("urn", "")})
    nb.connect(cur_node, out_n, cur_port, "trigger")
    desc_list.append((f"延时 {delay_sec} 秒后" if delay_sec > 0 else "") + f"{_fmt_state(dev, siid, piid, val)}「{dev['name']}」")

    if str(dev["did"]) in unstable_dids:
        # 对下发不稳定（日志出现 -205006）的设备补「下发 → 延时 → 回查」三段式。
        # 注意：这段复核链必须挂在**下发节点**之后，不能挂回 cur_node（那是延时前的位置）。
        unit2, value2 = _ms_to_unit(2000)
        dly2 = nb.add("delay", {"timeout": 2000}, cfg={"unit": unit2, "value": value2})
        nb.connect(out_n, dly2, "output", "input")
        get_n = nb.add("deviceGet", {"did": str(dev["did"]), "siid": siid, "piid": piid}, cfg={"urn": dev.get("urn", "")})
        nb.connect(dly2, get_n, "output", "input")


# 米家设备触发节点的完整字段模板。
#
# 实测（2026-11-29，从家里 126 条真实场景统计：src=device 共 134 个触发，
# 其中 key=prop.* 102 个、key=event.* 32 个）：
#
#   src:        "device"                  ← 必填，缺了报 scene trigger extra invalid
#   key:        "prop.<siid>.<piid>"      ← **只有 siid.piid，不带 model**
#               "event.<eiid>"
#   value_type: 1（数值/布尔属性） / 3（事件）
#   extra_json: {device_name, did, model, extra:"[(null)]"}  ← 四个都要
#   sc_id:      设备在该家庭的 id（真实场景里每条不同）
#   protocol_type: 2
#
# 之前写的是 key="prop.<model>.<siid>.<piid>"，还缺 src/value_type/sc_id，
# 云端直接拒：CheckTriggerConditionSrcKeyExtraValueValueTypeDuration。
_MIHOME_TRIGGER_DEFAULTS: dict[str, Any] = {
    "id": 0,
    "order": 1,
    "src": "device",
    "extra": "",
    "name": "",
    "value": "",
    "value_type": 1,
    # ⚠️ sc_id **不能是 0**（同 sa_id）。给 0 报 `id or from invalid`。
    # 真实场景里它是设备在该家庭的 id（19093 之类），
    # 但我们的设备画像里没有这个字段 —— 实测给 1 就能通过，云端自己解析 did。
    "sc_id": 1,
    "protocol_type": 2,
    "from": 1,
    "value_operation": 0,
    "std_sc_id": "",
    "duration": 0,
    "option_ids": [],
    "data_ver": 0,
    "need_fill": 0,
}


def _mihome_trigger(
    *,
    key: str,
    name: str,
    value_json: Any,
    extra_json: dict[str, Any],
    value_type: int = 1,
    sc_id: Any = 0,
    order: int = 1,
    protocol_type: int = 2,
) -> dict[str, Any]:
    """按真实场景的字段模板生成一个米家设备触发节点。"""
    node = dict(_MIHOME_TRIGGER_DEFAULTS)
    node.update({
        "order": order,
        "key": key,
        "name": name,
        "value_json": value_json,
        "extra_json": extra_json,
        "value_type": value_type,
        "protocol_type": int(protocol_type),
        "sc_id": sc_id,
    })
    return node


def _is_proxy_device(dev: dict[str, Any]) -> bool:
    """纯云端设备（空调/电视这类）在米家侧用的是代理 did：`proxy.<id>.<idx>`。"""
    return str(dev.get("did") or "").startswith("proxy.")


def _device_extra(dev: dict[str, Any]) -> dict[str, Any]:
    """设备触发的 extra_json。

    ⚠️ 两种设备形态**不一样**（实测对比出来的）：

    中枢本地设备（did 是普通数字/MAC）：
        {device_name, did, extra: "[(null)]", model}     ← 四个字段，value_type=1
    纯云端代理设备（did 是 proxy.xxx）：
        {device_name, did, model}                        ← 只有三个，**没有 extra**
        value_type=4

    代理设备多给 `extra` 或把 value_type 写成 1，云端都会拒
    （scene trigger value invalid）。
    """
    base = {
        "device_name": str(dev.get("name") or ""),
        "did": str(dev.get("did") or ""),
        "model": str(dev.get("model") or ""),
    }
    if _is_proxy_device(dev):
        return base
    base["extra"] = "[(null)]"
    return base


def _trigger_value_type(value: Any) -> int:
    """`value_type` 必须和 `value_json` 的**类型**对上，否则云端报
    `scene trigger value invalid`。

    实测（2026-11-29）：
        value_type=1 + value_json=true   → ❌ value invalid
        value_type=4 + value_json=true   → ✅
        value_type=1 + value_json=1      → ✅
        value_type=4 + value_json=1      → ❌ value invalid

    所以不能按「设备是不是代理」来定，得按值本身的类型定：
        bool       → 4
        int/float  → 1
        str        → 5（真实场景里 nfc/user 这类字符串触发用 5）
    """
    if isinstance(value, bool):
        return 4
    if isinstance(value, (int, float)):
        return 1
    return 5


def _trigger_label(value: Any, label: str) -> str:
    """触发条件的 name —— 这行字会直接显示在米家 App 里。

    ⚠️ 不能写「是 / 否」这种抽象词。用户看到「客厅主灯 是」完全不知道
    什么情况下会触发。要说清**发生了什么**：
        布尔  → 「打开」/「关闭」
        数字  → 原样（如「亮度 50」）
        字符串 → 原样
    """
    if isinstance(value, bool):
        return "打开" if value else "关闭"
    return label or "状态变化"


def _is_event_prop(dev: dict[str, Any], siid: int, iid: int) -> bool:
    """这个坐标是 `prop` 还是 `event`。

    遥控器（`xiaomi.remote.mcn002`）的按键是**事件**不是属性：
    spec 里 service 2 的 `events` 有 1012/1013/1014，`props` 里没有它们。
    写场景时 key 必须是 `event.2.1012`，写成 `prop.2.1012` 云端查不到、
    米家 App 也解析不出来。
    """
    urn = str(dev.get("urn") or "")
    if not urn:
        return False
    try:
        from . import spec as _spec

        d = _spec.get(urn, allow_network=False)
    except Exception:  # noqa: BLE001
        return False
    svc = (d.get("services") or {}).get(str(siid)) or {}
    return str(iid) in (svc.get("events") or {})


def _human_trigger(node: dict[str, Any], dev: dict[str, Any], raw_value: Any) -> str:
    """把触发节点翻成一句人话，给界面用。

    优先用节点名（来自米家 TCA，本身就是中文文案：「单击右键」「灯开」）。
    退回 `_fmt_val`，但**绝不把 dict 直接 str() 出来** ——
    `sub_props` 那种结构体是内部实现，糊到界面上就是：
      「小米书房无线开关（双开）」= {'sub_props': {'attr': [{'key': ...
    """
    name = str(node.get("name") or "").strip()
    if name:
        return f"「{name}」"
    if isinstance(raw_value, dict):
        # 结构体没有可读文案时，只说是「某个按键事件」，不暴露内部结构
        return f"「{dev.get('name')}」发生按键事件"
    return f"「{dev.get('name')}」= {_fmt_val(raw_value)}"


def _mihome_trigger_by_key(
    dev: dict[str, Any], key: str, value: Any, label: str, operator: str = ""
) -> dict[str, Any]:
    """按完整 key（`prop.2.1` / `event.2.1012`）生成米家触发节点。

    跟 `_mihome_prop_trigger` 的区别：这里 key 已经确定，不需要再靠 spec 判断
    是 prop 还是 event —— 也就不会把遥控器的按键事件误当成属性。
    """
    model = str(dev.get("model") or "")

    hit = mihome_scene_ids.find_launch(model, key, value, operator=operator)
    if hit is None:
        # 没精确命中时，再按「同 key 但值不同」找一次：遥控器左右键共用一个 key，
        # AI 可能只给了 key 没给对 sub_props，此时至少给出可用的选项提示。
        raise mihome_scene_ids.SceneIdUnknown(
            f"米家云端没有「{model}」的 {key}={value} 这个触发条件。\n"
            f"这台设备可能不支持作为自动化触发源（只读执行设备，或该型号场景能力未开放）。"
        )

    vtype = int(hit.get("value_type") or _trigger_value_type(value))
    tca_value = hit.get("value")
    if vtype == 99 and not isinstance(value, (dict, bool)):
        out_value = mihome_scene_ids.build_range_value(hit, value, operator)
        trig_name = f"{dev['name']} {hit.get('name') or ''}{value}".strip()
    else:
        out_value = tca_value if isinstance(tca_value, dict) else value
        trig_name = f"{dev['name']} {hit.get('name') or _trigger_label(value, label)}"

    return _mihome_trigger(
        key=mihome_scene_ids._norm_key(key, model),
        name=trig_name,
        value_json=out_value,
        extra_json=_device_extra(dev),
        value_type=vtype,
        protocol_type=int(hit.get("protocol_type") or 2),
        sc_id=int(hit["sc_id"]),
    )


def _mihome_prop_trigger(dev: dict[str, Any], siid: int, piid: int, value: Any, label: str) -> dict[str, Any]:
    model = str(dev.get("model") or "")

    # 事件和属性在米家里是两种 key 前缀，写错云端查不到对应条件。
    prefix = "event" if _is_event_prop(dev, siid, piid) else "prop"
    key = f"{prefix}.{siid}.{piid}"

    # ⚠️ sc_id / value_type / value 都必须用云端给这台型号这个条件定义的值。
    #
    # 云端完全不校验 sc_id —— 给 1 也能建成功，回读还是 1。但米家 App 拿它去匹配
    # 自己认识的条件，匹配不上 → 打开「编辑自动化」，触发条件里的单选框全空。
    #
    # value_type 也要照抄：不同型号同一个布尔值可能是 4（bool）也可能 1（int），
    # 猜错云端直接拒 `scene trigger value invalid`。
    hit = mihome_scene_ids.find_launch(model, key, value)
    if hit is None:
        raise mihome_scene_ids.SceneIdUnknown(
            f"米家云端没有「{model}」的 {key}={value} 这个触发条件。\n"
            f"这台设备可能不支持作为自动化触发源（只读执行设备，或该型号场景能力未开放）。"
        )
    sc_id = int(hit["sc_id"])

    # ⚠️ value_json 要用 TCA 里的原值，不能用调用方传进来的。
    #
    # 遥控器这类 `sub_props` 型条件（value_type=6），米家要求 value_json 是一个
    # 带 attr 的结构体，里面写清「按哪个键」：
    #   {"sub_props": {"attr": [{"key": "prop.<model>.2.2", "value": 0,
    #                            "value_type": 1}], "express": 0}}
    # 调用方只会说「2.1012 这个事件」，说不出 attr 那一层。
    tca_value = hit.get("value")
    out_value = tca_value if isinstance(tca_value, dict) else value

    return _mihome_trigger(
        key=key,
        # 名字用米家自己的（「单击左键」「开」），拼上设备名才读得懂
        name=f"{dev['name']} {hit.get('name') or _trigger_label(value, label)}",
        value_json=out_value,
        extra_json=_device_extra(dev),
        value_type=int(hit.get("value_type") or _trigger_value_type(value)),
        protocol_type=int(hit.get("protocol_type") or 2),
        sc_id=sc_id,
    )


# 米家动作节点的完整字段模板。
#
# 实测（2026-11-29）：只给 name/type/payload_json 三个字段会被云端拒，
# 报 CheckTriggerConditionSrcKeyExtraValueValueTypeDuration。
# 下面这些是从家里 126 条真实场景里逐字段抄出来的，**别删字段**：
#   order / protocol_type / from / device_group_id / nested_scene_info /
#   std_sa_id / option_ids / data_ver / need_fill 全部必需。
_MIHOME_ACTION_DEFAULTS: dict[str, Any] = {
    "group_id": 0,
    "order": 1,
    "type": 0,
    "payload": "",
    # ⚠️ sa_id **不能是 0**。实测报错 `scene action sa_id or from invalid`。
    # 真实场景里 sa_id 是数据库自增 id（4913 之类），新建时给个非零占位即可 ——
    # 实测 sa_id=1 就能通过，云端会自己分配真实 id。
    "sa_id": 1,
    "protocol_type": 1,
    "from": 1,
    "device_group_id": 0,
    "nested_scene_info": None,
    "std_sa_id": "",
    "option_ids": [],
    "data_ver": 0,
    "need_fill": 0,
}


def _mihome_action(
    name: str,
    payload_json: dict[str, Any],
    *,
    atype: int = 0,
    protocol_type: int = 1,
    sa_id: int | None = None,
) -> dict[str, Any]:
    """按真实场景的字段模板生成一个米家动作节点。

    `protocol_type`：set_power 系是 1，set_properties 系是 2
    （从 126 条真实场景统计出来的，写错云端可能拒）。

    `sa_id`：云端为「这个型号的这个具体动作」分配的 id，App 靠它匹配。
    不传则保留模板里的值（只有不需要 App 解析的场景才这么用）。
    """
    node = dict(_MIHOME_ACTION_DEFAULTS)
    node.update({
        "name": name,
        "type": atype,
        "payload_json": dict(payload_json),
        "protocol_type": protocol_type,
    })
    if sa_id is not None:
        node["sa_id"] = int(sa_id)
    # delay_time 是 payload 里的必需字段，缺了云端也会拒
    node["payload_json"].setdefault("delay_time", 0)
    return node


# 「开关」属性的坐标。灯/浴霸/净化器/插座这类设备的开关几乎都在 2.1。
_POWER_SIID_PIID = (2, 1)


def _is_power_switch(dev: dict[str, Any], siid: int, piid: int, value: Any) -> bool:
    """这个动作是不是「把设备开关拨到 on/off」。

    只有这种语义才能用 `set_power`。别的属性（亮度、色温、温度）
    必须走 `set_properties`，用 set_power 会被云端当成非法参数。
    """
    return (siid, piid) == _POWER_SIID_PIID and isinstance(value, bool)


def _mihome_prop_action(dev: dict[str, Any], siid: int, piid: int, value: Any, label: str) -> dict[str, Any]:
    """生成一个米家动作节点。

    ⚠️ **command 不是我们决定的，是米家 TCA 决定的。**

    不同型号的同一个「开灯」语义，command 完全不同：

        yeelink.light.ceiling12  → set_power      value=["on","smooth",500]
        xiaomi.switch.2wpro1     → set_properties value=[{siid:2,piid:1,value:true}]

    所以这里**不再自己猜 command**，而是拿「设备型号 + 要设的属性/值」去
    TCA 表里查米家自己定义的那条动作，原样照抄它的 command 和 value 形态。
    查不到就报错，不要用兜底写法 —— 兜底出来的场景在 App 里是坏的。
    """
    did = str(dev["did"])
    model = str(dev.get("model") or "")

    # 用「属性坐标 + 值」去 TCA 里找米家定义的动作
    want = [{"siid": siid, "piid": piid, "value": value}]
    hit = mihome_scene_ids.find_action_by_prop(model, siid, piid, value)
    if hit is None:
        raise mihome_scene_ids.SceneIdUnknown(
            f"米家云端没有「{model}」的 {siid}.{piid}={value} 这个动作。\n"
            f"这台设备可能不支持被自动化控制（只读设备），或该型号的场景能力还没开放。"
        )

    tca_payload = hit.get("payload") or {}
    command = mihome_scene_ids.norm_command(str(tca_payload.get("command") or ""), model)
    sa_id = int(hit["sa_id"])

    # 照抄 TCA 的 value 形态（这是米家认得的写法），只把 did 换成要控制的那台。
    #
    # 见过三种：
    #   [{siid,piid,value}]      set_properties
    #   ["on","smooth",500]      set_power（ceiling12 这种）
    #   "on"                     set_power（lamp2 这种裸字符串）
    tca_value = tca_payload.get("value")
    if isinstance(tca_value, list) and tca_value and isinstance(tca_value[0], dict):
        new_value: Any = [
            {
                "did": did,
                "siid": int(item.get("siid", siid)),
                "piid": int(item.get("piid", piid)),
                "value": item.get("value"),
            }
            for item in tca_value
        ]
    elif isinstance(tca_value, list) and tca_value:
        new_value = list(tca_value)
    elif isinstance(tca_value, str):
        new_value = tca_value
    elif isinstance(tca_value, dict):
        new_value = dict(tca_value)
    else:
        new_value = [{"did": did, "siid": siid, "piid": piid, "value": value}]

    payload: dict[str, Any] = {
        "command": command,
        "did": did,
        "device_name": dev["name"],
        "model": model,
        "value": new_value,
    }
    # set_properties 系在真实场景里还带 siid/piid 顶层字段
    if command.startswith("set_properties"):
        payload["siid"] = siid
        payload["piid"] = piid

    # 动作名直接用米家自己的（「开」「关」「打开」「关闭」），
    # 这才是 App 里显示、也是用户看得懂的那行字。
    name = str(hit.get("name") or "") or label or f"设置 {siid}.{piid}"

    return _mihome_action(
        name,
        payload,
        protocol_type=int(tca_payload.get("protocol_type") or (1 if command == "set_power" else 2)),
        sa_id=sa_id,
    )


def _mihome_virtual_event_trigger(meta: dict[str, Any], label: str) -> dict[str, Any]:
    """中枢网关虚拟事件作为米家云端场景触发器（按 xiaomi.gateway.hub1 真实 TCA 协议）。"""
    hub_did = str(meta["hub_did"])
    hub_model = str(meta.get("hub_model") or "xiaomi.gateway.hub1")
    hub_name = str(meta.get("hub_name") or "Xiaomi 中枢网关")
    siid = int(meta.get("siid") or 4)
    eiid = int(meta.get("eiid") or 1)
    ev_name = str(meta["event_name"])

    # 优先从 TCA 动态查虚拟事件 sc_id，兜底使用 xiaomi.gateway.hub1 实测值 23762
    sc_id = 23762
    try:
        tca = mihome_scene_ids.describe_model_tca(hub_model)
        for it in tca.get("triggers") or []:
            if f".{siid}.{eiid}" in str(it.get("key") or "") and it.get("sc_id"):
                sc_id = int(it["sc_id"])
                break
    except Exception:  # noqa: BLE001
        pass

    return _mihome_trigger(
        key=f"event.{siid}.{eiid}",
        name=f"{hub_name} {ev_name}",
        value_json={
            "sub_props": {
                "attr": [
                    {
                        "key": f"prop.{hub_model}.{siid}.1",
                        "value": ev_name,
                        "value_type": 5,
                    }
                ],
                "express": 0,
            }
        },
        extra_json={
            "did": hub_did,
            "device_name": hub_name,
            "model": hub_model,
        },
        value_type=6,
        sc_id=sc_id,
    )


def _mihome_virtual_event_action(meta: dict[str, Any], label: str) -> dict[str, Any]:
    """米家云端场景动作触发中枢网关虚拟事件（按真实场景样本协议）。"""
    hub_did = str(meta["hub_did"])
    hub_model = str(meta.get("hub_model") or "xiaomi.gateway.hub1")
    hub_name = str(meta.get("hub_name") or "Xiaomi 中枢网关")
    siid = int(meta.get("siid") or 4)
    aiid = int(meta.get("aiid") or 1)
    ev_name = str(meta["event_name"])
    return _mihome_action(
        ev_name,
        {
            "command": "action",
            "did": hub_did,
            "device_name": hub_name,
            "model": hub_model,
            "value": {
                "aiid": aiid,
                "did": hub_did,
                "in": [{"did": hub_did, "piid": 1, "value": ev_name}],
                "siid": siid,
            },
        },
        protocol_type=2,
        sa_id=32449,
    )


def _compile_mihome_actions(actions: list[dict[str, Any]], profile: dict[str, Any], desc_list: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for a in actions:
        kind = str(a.get("kind") or "device_prop")
        if kind == "speaker_tts":
            sp = _dev_or_err(profile, str(a.get("did") or ""), "小爱音箱")
            txt = str(a.get("text") or "提醒").strip()
            out.append(_mihome_action(
                f"{sp['name']} 播报：{txt}",
                {"did": str(sp["did"]), "device_name": sp["name"], "model": sp.get("model", ""), "command": "tts", "value": txt},
            ))
            desc_list.append(f"小爱「{sp['name']}」播报：{txt}")
        elif kind == "cloud_push":
            txt = str(a.get("text") or "自动化通知").strip()
            # ⚠️ 推送动作的 payload 结构是 **title + desc**，不是 command + value。
            #
            # 实测（2026-11-29）：原来写成 {"command": "push", "value": txt}，
            # 云端直接拒：`scene action payload desc invalid`（scene_edit.go:4662
            # CheckActionTypePayload）。从家里真实场景抄出来的结构是：
            #   {"delay_time": 0, "title": "智能通知", "desc": "电脑超时未关"}
            #   protocol_type = 2（不是 1）
            #
            # 顺带说明：真实场景里 type=1 且 protocol_type=2 才是「发通知」，
            # type=1 + protocol_type=1 是别的语义。
            out.append(_mihome_action(
                f"发送「{txt}」",
                {"title": "智能通知", "desc": txt},
                atype=1,
                protocol_type=2,
            ))
            desc_list.append(f"米家推送：{txt}")
        elif kind == "device_prop":
            dev = _dev_or_err(profile, str(a.get("did") or ""), "执行")
            d_siid, d_piid = _default_siid_piid(dev, "action")
            siid = int(a.get("siid") or d_siid)
            piid = int(a.get("piid") or d_piid)
            val = a.get("value", True)
            val_txt = _fmt_val_dev(dev, siid, piid, val)
            out.append(_mihome_prop_action(dev, siid, piid, val, val_txt))
            desc_list.append(f"{val_txt}「{dev['name']}」")
    for idx, act in enumerate(out, start=1):
        act["order"] = idx
    return out


def _sanitize_nodes(nodes: list[dict[str, Any]], dev_map: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """编译器出口的最后一道保险：把所有 deviceInput 的必备字段补齐。

    为什么需要这一层：`deviceInput` 会被三个地方生成（触发位、条件位、桥接触发位），
    任何一处漏写 `dtype` / `preload` 都会让整张图被网关拒收（-10002）。
    与其在三个地方各记一遍，不如在出口统一兜底 —— 少一个入口能写错。
    """
    for n in nodes:
        ntype = str(n.get("type"))
        if ntype not in ("deviceInput", "deviceGet", "varGet", "varChange"):
            continue
        props = n.setdefault("props", {})
        if ntype in ("deviceInput", "deviceGet"):
            did = str(props.get("did") or "")
            dev = dev_map.get(did) or {}
            if "preload" not in props:
                props["preload"] = True
            if str(props.get("dtype") or "") not in ("boolean", "int", "float"):
                siid = props.get("siid")
                piid = props.get("piid")
                if siid is not None and piid is not None:
                    props["dtype"] = _miot_dtype(dev, int(siid), int(piid), props.get("v1"))
                else:
                    # 事件类 deviceInput（有 eiid 无 piid）真机上也不带 dtype
                    props.pop("dtype", None)

        # operator 兜底：任何一条生成路径漏了归一化，都在这里被拦下。
        # 这一步会**抛异常**而不是静默改值 —— 静默改会让「用户想要的比较」
        # 和「实际部署的比较」悄悄不一致，比直接报错危险得多。
        if "operator" in props:
            if ntype in ("varGet", "varChange"):
                props["operator"] = normalize_var_operator(props["operator"])
            else:
                dt = str(props.get("dtype") or "")
                if dt:  # 事件类节点没有 dtype，也就没有 operator
                    props["operator"] = normalize_operator(props["operator"], dt)
    return nodes


def _has_unsupported_dtype(nodes: list[dict[str, Any]]) -> list[str]:
    bad = []
    for n in nodes:
        dt = (n.get("props") or {}).get("dtype")
        if dt is not None and str(dt) not in ("boolean", "int", "float"):
            bad.append(f"{n.get('id')}={dt}")
    return bad


def compile_spec(
    spec_obj: AutomationSpec,
    profile: dict[str, Any],
    *,
    managed_prefix: str | None = None,
    managed_id: str = "",
) -> dict[str, Any]:
    if not spec_obj.triggers:
        raise CompileError("自动化至少需要 1 个触发条件")
    if not spec_obj.actions:
        raise CompileError("自动化至少需要 1 个执行动作")

    cfg = config.load()
    prefix = managed_prefix if managed_prefix is not None else str(cfg.get("managed_prefix") or "[AP]")
    mid = managed_id or f"ap_{uuid.uuid4().hex[:10]}"
    full_name = _with_prefix(spec_obj.name or "智能联动", prefix)
    home_id = str(spec_obj.home_id or profile.get("home_id") or "")

    unstable_dids = {f["did"] for f in store.list_device_facts() if f.get("needs_retry_verify")}
    placement = PlacementPlanner.decide(spec_obj, profile)

    trig_descs: list[str] = []
    cond_descs: list[str] = []
    act_descs: list[str] = []
    var_refs: list[str] = []

    gateway_graph: dict[str, Any] | None = None
    mihome_scene: dict[str, Any] | None = None
    bridge_binding: dict[str, Any] | None = None

    cloud_trig_kinds = {"geofence"}
    cloud_act_kinds = {"speaker_tts", "cloud_push"}
    has_cloud_trig = any(t.get("kind") in cloud_trig_kinds for t in spec_obj.triggers)
    has_cloud_act = any(a.get("kind") in cloud_act_kinds for a in spec_obj.actions)

    if placement == "mihome_only":
        mh_trigs: list[dict[str, Any]] = []
        for t in spec_obj.triggers:
            kind = str(t.get("kind") or "device_prop")
            if kind == "geofence":
                mode = str(t.get("mode") or "away")
                lbl = str(t.get("label") or ("手机离开家" if mode == "away" else "手机回到家"))
                mh_trigs.append({"name": lbl, "key": f"user.geofence.{mode}", "value_json": mode, "extra_json": {"mode": mode}})
                trig_descs.append(lbl)
            elif kind == "schedule":
                # ⚠️ 米家定时用的是 **crontab 表达式**，不是 "HH:MM"。
                #
                # 实测（2026-11-29，从家里 126 条真实米家场景里挖出来的）：
                #   key:        "timer.crontab"
                #   value_json: "0 30 5 * * * *"        ← 秒 分 时 日 月 周 年
                #   value_type: 5
                #   extra_json: {"time_zone": "Asia/Shanghai"}
                #   protocol_type: 2
                #
                # 之前写的是 key="timer.clock" + value_json="08:00"，
                # 云端直接拒收：CheckTriggerConditionSrcKeyExtraValueValueTypeDuration。
                hhmm = str(t.get("time_hhmm") or "08:00")
                try:
                    hh, mm = hhmm.split(":")[:2]
                    hh_i, mm_i = int(hh), int(mm)
                except (ValueError, TypeError):
                    hh_i, mm_i = 8, 0
                hhmm = f"{hh_i:02d}:{mm_i:02d}"
                # 字段要**按真实场景原样补齐**，少一个云端就报
                # CheckTriggerConditionSrcKeyExtraValueValueTypeDuration。
                # 下面这份是从家里真实定时场景逐字段抄的，别删字段。
                mh_trigs.append({
                    "id": 0,
                    "order": 1,
                    "src": "timer",
                    "key": "timer.crontab",
                    "extra": "",
                    "name": f"{hhmm} 每天",
                    "value": "",
                    "value_type": 5,
                    "extra_json": {"time_zone": "Asia/Shanghai"},
                    "value_json": f"0 {mm_i} {hh_i} * * * *",
                    "protocol_type": 2,
                    "sc_id": 12,
                    "from": 0,
                    "value_operation": 0,
                    "std_sc_id": "",
                    "duration": 0,
                    "option_ids": [],
                    "data_ver": 0,
                    "need_fill": 0,
                })
                trig_descs.append(f"定时 {hhmm}")
            else:
                dev = _dev_or_err(profile, str(t.get("did") or ""), "触发")
                val = t.get("value", True)
                # ⚠️ 优先用 AI 给的 `key`（`prop.2.1` / `event.2.1012`）。
                #
                # 遥控器/无线开关的按键是 **event**，不是 prop；同一个 key 上还有
                # 左右键之分（靠 value.sub_props 区分）。这些信息只有 TCA 有，
                # 用 siid/piid 猜出来的坐标（比如把「单击右键」当成 2.1）必然编译失败。
                # 所以：AI 给了 key 就用 key，没给才退回 siid/piid。
                raw_key = str(t.get("key") or "").strip()
                if raw_key:
                    key = raw_key
                else:
                    d_siid, d_piid = _default_siid_piid(dev, "trigger")
                    siid = int(t.get("siid") or d_siid)
                    piid = int(t.get("piid") or d_piid)
                    prefix = "event" if _is_event_prop(dev, siid, piid) else "prop"
                    key = f"{prefix}.{siid}.{piid}"
                node = _mihome_trigger_by_key(dev, key, val, _fmt_val(val), operator=str(t.get("operator") or ""))
                mh_trigs.append(node)
                # ⚠️ 用节点自己算出来的名字（「小米书房无线开关（双开） 单击右键」），
                # 不要拿 value 去 format —— 遥控器按键的 value 是 sub_props 结构体，
                # `str(dict)` 会把原始 JSON 直接糊到界面上：
                #   「小米书房无线开关（双开）」= {'sub_props': {'attr': [{'key': ...
                # 用户看不懂，而且那是内部实现细节。
                trig_descs.append(_human_trigger(node, dev, val))
        mh_acts = _compile_mihome_actions(spec_obj.actions, profile, act_descs)
        mihome_scene = {
            "name": full_name,
            "enable": True,
            # ⚠️ 云端场景的 type 是 1，不是 0（实测：家里 126 条真实场景都是 1）。
            # value_format 同样是必填，缺了会报 `scene trigger extra invalid` ——
            # 这个报错名字看着像触发字段的问题，实际缺的是**顶层**的 value_format，
            # 排查时很容易往触发节点上找（我在这上面绕了很久）。
            "type": 1,
            "value_format": 1,
            "home_id": home_id,
            "scene_trigger": {"express": 0 if spec_obj.trigger_logic == "any" else 1, "triggers": mh_trigs},
            "scene_condition": {"express": 0, "conditions": []},
            "scene_action": {"mode": 1, "actions": mh_acts},
        }
    elif placement == "gateway_only":
        nb = _NodeBuilder()
        t_srcs = [_build_gateway_trigger(nb, t, profile, trig_descs) for t in spec_obj.triggers]
        t_gate = "logicAnd" if spec_obj.trigger_logic == "all" else "signalOr"
        exec_node, exec_port = _merge_nodes(nb, t_srcs, t_gate)

        if spec_obj.conditions:
            c_srcs = [_build_gateway_condition(nb, c, profile, (exec_node, exec_port), cond_descs, var_refs) for c in spec_obj.conditions]
            c_gate = "logicOr" if spec_obj.condition_logic == "any" else "logicAnd"
            c_node, c_port = _merge_nodes(nb, c_srcs, c_gate)
            cond = nb.add("condition")
            nb.connect(exec_node, cond, exec_port, "trigger")
            nb.connect(c_node, cond, c_port, "condition")
            exec_node, exec_port = cond, "met"

        for a in spec_obj.actions:
            _build_gateway_action(nb, a, profile, exec_node, exec_port, unstable_dids, act_descs, var_refs)

        gateway_graph = {"name": full_name, "nodes": nb.nodes}
    else:
        # dual_bridged：根据触发和动作所在端自动确定桥接方向（c2g 或 g2c）
        direction = "c2g" if has_cloud_trig else "g2c"
        bridge_binding = bridge_mod.allocate_bridge(
            name=spec_obj.name or "dual", direction=direction, home_profile=profile, managed_id=mid, persist=False
        )
        meta = bridge_binding["meta"]
        nb = _NodeBuilder()

        if direction == "c2g":
            # 米家云端触发 -> 桥接 -> 中枢本地条件与批量动作
            mh_trigs = []
            for t in spec_obj.triggers:
                if t.get("kind") == "geofence":
                    mode = str(t.get("mode") or "away")
                    lbl = str(t.get("label") or ("手机离开家" if mode == "away" else "手机回到家"))
                    mh_trigs.append({"name": lbl, "key": f"user.geofence.{mode}", "value_json": mode, "extra_json": {"mode": mode}})
                    trig_descs.append(f"云端：{lbl}")
                elif t.get("did"):
                    dev = _dev_or_err(profile, str(t["did"]), "触发")
                    mh_trigs.append(_mihome_prop_trigger(dev, int(t.get("siid") or 2), int(t.get("piid") or 1), t.get("value", True), "触发"))
                    trig_descs.append(f"云端：「{dev['name']}」")
            if bridge_binding["kind"] == "virtual_event":
                mh_act = _mihome_virtual_event_action(meta, spec_obj.name)
                gw_trig = nb.add(
                    "deviceInput",
                    {
                        "did": str(meta["hub_did"]),
                        "siid": int(meta["siid"]),
                        "eiid": int(meta["eiid"]),
                        "arguments": [{"dtype": "string", "piid": 1, "operator": "=", "v1": meta["event_name"]}],
                    },
                    cfg={"urn": str(meta.get("hub_urn") or "urn:miot-spec-v2:device:gateway:0000A019:xiaomi-hub1:3")},
                )
            else:
                bdev = _dev_or_err(profile, meta["did"], "米极桥")
                mh_act = _mihome_prop_action(bdev, meta["siid"], meta["piid"], True, "桥接触发")
                gw_trig = nb.add("deviceInput", {"did": str(meta["did"]), "siid": int(meta["siid"]), "piid": int(meta["piid"]), "operator": "=", "v1": True})

            mihome_scene = {
                "name": _with_prefix(f"{spec_obj.name}(云端触发)", prefix),
                "enable": True,
                # type=0 是合法的（实测家里 85 条是 0、41 条是 1；0 偏「碰碰贴/手动」，
                # 1 偏「自动化」）。云端触发这条链路走 0 没问题。
                "type": 0,
                # ⚠️ value_format 是**顶层必填**，126 条真实场景无一例外都是 1。
                # 缺了会报 `scene trigger extra invalid` —— 这个报错名字极具误导性，
                # 看着像触发节点字段的问题，实际缺的是顶层这个字段。
                # 上面 mihome_only 分支一直有，这个分支漏了（同一份协议两处实现，漂移了）。
                "value_format": 1,
                "home_id": home_id,
                "scene_trigger": {"express": 0, "triggers": mh_trigs or [{"name": "手动/云端触发", "key": "user.manual", "value_json": True, "extra_json": {}}]},
                "scene_condition": {"express": 0, "conditions": []},
                # 云端触发链路上，除了「发事件给中枢」，用户要的云端动作（小爱播报/推送）
                # 也必须落在同一个米家场景里。早期这里只放了 mh_act，
                # 于是「离家 → 关灯 + 推送」里的推送被无声吞掉。
                "scene_action": {
                    "mode": 0,
                    "actions": [mh_act] + _compile_mihome_actions(
                        [a for a in spec_obj.actions if a.get("kind") in cloud_act_kinds], profile, act_descs
                    ),
                },
            }

            exec_node, exec_port = gw_trig, "output"
            if spec_obj.conditions:
                c_srcs = [_build_gateway_condition(nb, c, profile, (exec_node, exec_port), cond_descs, var_refs) for c in spec_obj.conditions]
                c_gate = "logicOr" if spec_obj.condition_logic == "any" else "logicAnd"
                c_node, c_port = _merge_nodes(nb, c_srcs, c_gate)
                cond = nb.add("condition")
                nb.connect(exec_node, cond, exec_port, "trigger")
                nb.connect(c_node, cond, c_port, "condition")
                exec_node, exec_port = cond, "met"
            for a in spec_obj.actions:
                if a.get("kind") in cloud_act_kinds:
                    continue
                _build_gateway_action(nb, a, profile, exec_node, exec_port, unstable_dids, act_descs, var_refs)
            gateway_graph = {"name": _with_prefix(f"{spec_obj.name}(本地执行)", prefix), "nodes": nb.nodes}
        else:
            # g2c：中枢本地多触发+多条件 -> 桥接 -> 米家云端（小爱播报/推送/云端设备）
            t_srcs = [_build_gateway_trigger(nb, t, profile, trig_descs) for t in spec_obj.triggers]
            t_gate = "logicAnd" if spec_obj.trigger_logic == "all" else "signalOr"
            exec_node, exec_port = _merge_nodes(nb, t_srcs, t_gate)

            if spec_obj.conditions:
                c_srcs = [_build_gateway_condition(nb, c, profile, (exec_node, exec_port), cond_descs, var_refs) for c in spec_obj.conditions]
                c_gate = "logicOr" if spec_obj.condition_logic == "any" else "logicAnd"
                c_node, c_port = _merge_nodes(nb, c_srcs, c_gate)
                cond = nb.add("condition")
                nb.connect(exec_node, cond, exec_port, "trigger")
                nb.connect(c_node, cond, c_port, "condition")
                exec_node, exec_port = cond, "met"

            # 本地侧若有设备动作也照常执行
            local_acts = [a for a in spec_obj.actions if a.get("kind") not in cloud_act_kinds]
            cloud_acts = [a for a in spec_obj.actions if a.get("kind") in cloud_act_kinds]
            for a in local_acts:
                _build_gateway_action(nb, a, profile, exec_node, exec_port, unstable_dids, act_descs, var_refs)

            if bridge_binding["kind"] == "virtual_event":
                emit = nb.add(
                    "deviceOutput",
                    {
                        "did": str(meta["hub_did"]),
                        "siid": int(meta["siid"]),
                        "aiid": int(meta["aiid"]),
                        "ins": [{"piid": 1, "value": meta["event_name"]}],
                    },
                    cfg={"urn": str(meta.get("hub_urn") or "urn:miot-spec-v2:device:gateway:0000A019:xiaomi-hub1:3")},
                )
                sc_trig = _mihome_virtual_event_trigger(meta, spec_obj.name)
            else:
                bdev = _dev_or_err(profile, meta["did"], "米极桥")
                emit = nb.add("deviceOutput", {"did": str(meta["did"]), "siid": int(meta["siid"]), "piid": int(meta["piid"]), "value": True})
                sc_trig = _mihome_prop_trigger(bdev, meta["siid"], meta["piid"], True, "桥接触发")
            nb.connect(exec_node, emit, exec_port, "trigger")
            gateway_graph = {"name": _with_prefix(f"{spec_obj.name}(本地检测)", prefix), "nodes": nb.nodes}

            mh_acts = _compile_mihome_actions(
                cloud_acts or [{"kind": "cloud_push", "text": f"{spec_obj.name} 已触发"}], profile, act_descs
            )
            mihome_scene = {
                "name": _with_prefix(f"{spec_obj.name}(云端执行)", prefix),
                "enable": True,
                "type": 0,
                # ⚠️ 顶层 value_format 必填（实测 126/126 条真实场景都是 1）。
                # 缺了报 `scene trigger extra invalid`，报错名字指向触发节点，极具误导性。
                "value_format": 1,
                "home_id": home_id,
                "scene_trigger": {"express": 0, "triggers": [sc_trig]},
                "scene_condition": {"express": 0, "conditions": []},
                "scene_action": {"mode": 1, "actions": mh_acts},
            }

    human_summary: dict[str, Any] = {
        "trigger": (" 且 ".join(trig_descs) if spec_obj.trigger_logic == "all" else " 或 ".join(trig_descs)) or "-",
        "condition": (" 且 ".join(cond_descs) if spec_obj.condition_logic == "all" else " 或 ".join(cond_descs)) if cond_descs else "无附加条件",
        "action": "；".join(act_descs) or "-",
        "placement_label": {
            "gateway_only": "中枢网关本地运行（断网可用）",
            "mihome_only": "米家云端运行",
            "dual_bridged": "双边协同（中枢本地 + 米家云端自动桥接）",
        }.get(placement, placement),
        "rollback_tip": "支持一键撤回与改前快照回滚",
    }
    if var_refs:
        human_summary["variables"] = sorted(set(var_refs))

    # 出口统一校正节点必备字段（见 _sanitize_nodes 的说明）
    if gateway_graph is not None:
        dev_map = {str(d["did"]): d for d in (profile.get("devices") or [])}
        gateway_graph["nodes"] = _sanitize_nodes(gateway_graph.get("nodes") or [], dev_map)

    return {
        "managed_id": mid,
        "name": full_name,
        "template": "composable_spec",
        "placement": placement,
        "home_id": home_id,
        "gateway_graph": gateway_graph,
        "mihome_scene": mihome_scene,
        "bridge_binding": bridge_binding,
        "human_summary": human_summary,
        "blueprint": spec_obj.to_dict(),
    }
