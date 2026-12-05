"""自动化与中枢变量全景解析器：将极客版节点图与米家云端场景解析为小白可读的步骤卡片。"""
from __future__ import annotations

import json
from typing import Any

from . import spec

_TYPE_LABELS = {
    "deviceInput": "设备状态/事件触发",
    "deviceInputSetVar": "设备事件写入变量",
    "alarmClock": "定时触发",
    "onLoad": "自动化启用/重载",
    "timeRange": "时间段限制",
    "varChange": "变量变化触发",
    "loop": "轮询循环",
    "statusLast": "状态持续保持",
    "delay": "延时等待",
    "eventSequence": "事件顺序触发",
    "condition": "条件分支",
    "logicAnd": "逻辑与 (AND)",
    "logicOr": "逻辑或 (OR)",
    "logicNot": "逻辑非 (NOT)",
    "signalOr": "信号合并 (OR)",
    "register": "状态锁存器",
    "onlyNTimes": "限次执行",
    "counter": "计数阈值",
    "modeSwitch": "多模式轮换",
    "deviceGet": "读取设备当前状态",
    "deviceGetSetVar": "读取设备写入变量",
    "deviceOutput": "执行设备控制/事件",
    "varGet": "读取中枢变量",
    "varSetNumber": "设置数值变量",
    "varSetString": "设置文本变量",
    "nop": "画布备注",
}

_TRIGGER_SET = {"deviceInput", "deviceInputSetVar", "alarmClock", "onLoad", "varChange", "loop", "eventSequence", "register"}
_COND_SET = {"timeRange", "statusLast", "condition", "logicAnd", "logicOr", "logicNot", "signalOr", "onlyNTimes", "counter", "modeSwitch", "varGet", "deviceGet"}
_ACT_SET = {"deviceOutput", "deviceGetSetVar", "varSetNumber", "varSetString", "delay"}


def graph_to_compact_text(
    nodes: list[dict[str, Any]],
    *,
    focus: list[str] | None = None,
    depth: int = 1,
) -> str:
    """将节点图转为「一行一节点」紧凑文本（相对原始 JSON 节省 ~79% 体积），支持 focus 子图截取。"""
    dict_nodes = [n for n in (nodes or []) if isinstance(n, dict) and n.get("id")]
    if focus:
        by_id = {str(n["id"]): n for n in dict_nodes}
        adj: dict[str, set[str]] = {nid: set() for nid in by_id}
        for n in dict_nodes:
            nid = str(n["id"])
            for arr in (n.get("outputs") or {}).values():
                for dst in arr or []:
                    tid = str(dst).split(".", 1)[0]
                    if tid in by_id:
                        adj[nid].add(tid)
                        adj[tid].add(nid)
        keep = {str(f) for f in focus if str(f) in by_id}
        frontier = set(keep)
        for _ in range(max(0, int(depth))):
            nxt: set[str] = set()
            for u in frontier:
                nxt.update(adj.get(u, ()))
            nxt -= keep
            keep |= nxt
            frontier = nxt
        dict_nodes = [n for n in dict_nodes if str(n["id"]) in keep]

    keys = (
        "did", "siid", "piid", "eiid", "aiid", "operator", "v1", "v2",
        "value", "timeout", "interval", "id", "scope", "preload",
    )
    lines: list[str] = []
    for n in dict_nodes:
        nid = str(n.get("id") or "")
        ntype = str(n.get("type") or "")
        p = n.get("props") or {}
        parts = [f"{k}={p[k]}" for k in keys if k in p and p[k] is not None]
        if ntype == "timeRange" and isinstance(p.get("start"), dict) and isinstance(p.get("end"), dict):
            s, e = p["start"], p["end"]
            parts.append(f"{s.get('hour', 0):02d}:{s.get('minute', 0):02d}-{e.get('hour', 0):02d}:{e.get('minute', 0):02d}")
        outs = [
            f"{port}->{','.join(str(x) for x in arr)}"
            for port, arr in (n.get("outputs") or {}).items()
            if arr
        ]
        line = f"{nid} {ntype}" + (" " + " ".join(parts) if parts else "")
        if outs:
            line += " | " + " ; ".join(outs)
        lines.append(line)
    return "\n".join(lines)


def _fmt_val(v: Any) -> str:
    """取值 → 人话。

    注意 list 不能 `json.dumps` 出来（用户会看到 `[2]`），
    枚举值要先过 `_vals()` 翻成中文名；这里只兜「没有 spec 可查」的情况。
    """
    if v is None:
        return "空"
    if isinstance(v, bool):
        return "开启" if v else "关闭"
    if isinstance(v, (list, tuple)):
        return "、".join(_fmt_val(x) for x in v) if v else "空"
    if isinstance(v, dict):
        return json.dumps(v, ensure_ascii=False)
    return str(v)


# 网关算子的中文写法。`include` 直接写 "属于" 比留英文好读。
_OP_CN = {
    "=": "是", "!=": "不是", ">": "大于", ">=": "不小于",
    "<": "小于", "<=": "不大于",
    "include": "属于", "notInclude": "不属于", "not_include": "不属于",
    "between": "介于",
}


def _vals(v: Any, urn: str, siid: Any, piid: Any) -> str:
    """枚举型取值渲染：`[2]` → 「有人」（查 MIoT spec 的取值表）。

    这是「用户看不懂」最主要的来源：`Status include [2]` 里那个 `[2]`
    对用户毫无意义，但 spec 里明确写着 2 = 有人。
    查不到就退回数字，**不编造**。
    """
    items = v if isinstance(v, (list, tuple)) else [v]
    out = []
    for x in items:
        nm = ""
        try:
            nm = spec.value_name(urn, siid, piid, x)
        except Exception:  # noqa: BLE001 — spec 缺数据不该让整个详情页崩
            nm = ""
        out.append(nm or _fmt_val(x))
    return "、".join(out)


def _ms_text(ms: Any) -> str:
    """毫秒 → 人话。

    亚秒不取整成 0（`0.5 秒` 比 `0 秒` 准确），整分/整时不显示成 `60000 秒`。
    """
    try:
        n = float(ms)
    except (TypeError, ValueError):
        return str(ms)
    if n <= 0:
        return "0 秒"
    if n >= 3600000 and n % 3600000 == 0:
        return f"{n / 3600000:g} 小时"
    if n >= 60000 and n % 60000 == 0:
        return f"{n / 60000:g} 分钟"
    if n >= 1000:
        return f"{n / 1000:g} 秒"
    return f"{n:g} 毫秒"


def _prop_label(urn: str, siid: Any, piid: Any) -> str:
    """属性名。查不到就用「属性 2.1」这种坐标，至少不会显示英文类型名。"""
    nm = ""
    try:
        nm = spec.prop_name(urn, siid, piid)
    except Exception:  # noqa: BLE001
        nm = ""
    return nm or f"属性 {siid}.{piid}"


def _action_label(urn: str, siid: Any, aiid: Any) -> str:
    """动作名（deviceOutput 的 aiid）。

    以前直接打印 `触发动作 4.1 (None)` —— siid.aiid 是坐标不是名字，
    括号里还是 `_fmt_val(props['value'])` 而 deviceOutput 根本没有 value 字段，
    于是永远显示 None。这是用户看到的最莫名其妙的一行。
    """
    try:
        d = spec.get(urn, allow_network=False)
        svc = (d.get("services") or {}).get(str(siid)) or {}
        nm = spec.clean((svc.get("actions") or {}).get(str(aiid)) or "")
    except Exception:  # noqa: BLE001
        nm = ""
    if nm:
        return nm
    # 查不到动作名时，退一步用服务名 + 动作编号，比光秃秃的 4.1 有用
    svc_name = ""
    try:
        svc_name = spec.service_name(urn, siid)
    except Exception:  # noqa: BLE001
        svc_name = ""
    return f"{svc_name}的「动作 {aiid}」" if svc_name else f"动作 {siid}.{aiid}"


def parse_mihome_scene(scene: dict[str, Any], managed_prefix: str = "[AP]") -> dict[str, Any]:
    """解析单条米家 App 云端场景为中文结构。"""
    sid = str(scene.get("scene_id") or scene.get("id") or "")
    name = str(scene.get("name") or sid)
    enable = bool(scene.get("enable", True))
    is_managed = bool(managed_prefix and name.startswith(managed_prefix))

    triggers = []
    for t in ((scene.get("scene_trigger") or {}).get("triggers")) or []:
        extra = t.get("extra_json") or {}
        if isinstance(extra, str):
            try:
                extra = json.loads(extra)
            except Exception:
                extra = {}
        dev_name = str(extra.get("device_name") or "")
        val = t.get("value_json")
        triggers.append({
            "name": str(t.get("name") or t.get("key") or "触发条件"),
            "device": dev_name,
            "detail": _fmt_val(val) if val not in (None, "") else "",
        })

    conditions = []
    for c in ((scene.get("scene_condition") or {}).get("conditions")) or []:
        conditions.append({
            "name": str(c.get("name") or c.get("key") or "附加条件"),
            "detail": _fmt_val(c.get("value_json")) if c.get("value_json") not in (None, "") else "",
        })

    actions = []
    for a in ((scene.get("scene_action") or {}).get("actions")) or []:
        pj = a.get("payload_json") or {}
        if isinstance(pj, str):
            try:
                pj = json.loads(pj)
            except Exception:
                pj = {}
        dev_name = str(pj.get("device_name") or "")
        actions.append({
            "name": str(a.get("name") or pj.get("command") or "执行动作"),
            "device": dev_name,
            "detail": _fmt_val(pj.get("value")) if pj.get("value") not in (None, "") else "",
        })

    return {
        "id": sid,
        "source": "mihome",
        "name": name,
        "enable": enable,
        "is_managed": is_managed,
        "triggers": triggers,
        "conditions": conditions,
        "actions": actions,
        "timewindow": scene.get("timewindow") or {},
        "raw": scene,
    }


def _scope_label(sc: str) -> str:
    s = str(sc or "").strip()
    if not s or s == "global":
        return "全局"
    if s.startswith("R") and s[1:].isdigit():
        return "本条内部"
    return s


def _resolve_var_name(vid: str, sc: str, var_map: dict[str, dict[str, Any]]) -> str:
    vinfo = var_map.get(f"{sc}::{vid}") or var_map.get(vid) or {}
    return str(vinfo.get("name") or vid)


def _fmt_elements(raw: Any, var_map: dict[str, dict[str, Any]]) -> str:
    """把极客版 varSetString / varSetNumber 的 elements 表达式数组翻成小白可读文本。"""
    if not isinstance(raw, list):
        return _fmt_val(raw)
    if not raw:
        return "空"
    if not any(isinstance(x, dict) and x.get("type") in ("const", "var") for x in raw):
        return _fmt_val(raw)

    parts: list[str] = []
    for item in raw:
        if not isinstance(item, dict):
            parts.append(_fmt_val(item))
            continue
        t = item.get("type")
        if t == "const":
            v = str(item.get("value") if item.get("value") is not None else "")
            if len(raw) == 1:
                return v if v != "" else "空"
            if v.strip():
                parts.append(f"「{v.strip()}」")
        elif t == "var":
            vid = str(item.get("id") or "")
            sc = str(item.get("scope") or "global")
            vn = _resolve_var_name(vid, sc, var_map)
            parts.append(f"〔{vn}〕")
        else:
            parts.append(_fmt_val(item))
    if not parts:
        return "空"
    if len(parts) > 8:
        return " + ".join(parts[:6]) + f" + …（共 {len(parts)} 项拼接）"
    return " + ".join(parts)


def _describe_node(n: dict[str, Any], dev_map: dict[str, dict[str, Any]], var_map: dict[str, dict[str, Any]]) -> dict[str, Any]:
    nid = str(n.get("id") or "")
    ntype = str(n.get("type") or "")
    props = n.get("props") or {}
    cfg = n.get("cfg") or {}
    did = str(props.get("did") or "")
    dev = dev_map.get(did) or {}
    dev_name = str(dev.get("name") or (f"设备({did})" if did else ""))
    urn = str((cfg.get("urn") if isinstance(cfg, dict) else "") or dev.get("urn") or "")

    summary = _TYPE_LABELS.get(ntype, ntype)
    ref_vars: list[str] = []

    if ntype in ("deviceInput", "deviceOutput", "deviceGet"):
        siid, piid, eiid, aiid = props.get("siid"), props.get("piid"), props.get("eiid"), props.get("aiid")
        if eiid is not None:
            # 事件名优先级：① 参数里的虚拟事件名（兼容 arguments 与 args 两种字段名）
            # ② MIoT spec 的官方事件名 ③ 坐标兜底。
            ev = ""
            for a in (props.get("arguments") or props.get("args") or []):
                if isinstance(a, dict) and isinstance(a.get("v1"), str) and a["v1"].strip():
                    ev = a["v1"].strip()
                    break
            if not ev:
                ev = spec.event_name(urn, siid, eiid)
            if str(siid) == "4" and str(eiid) == "1" and ev:
                summary = f"{dev_name} · 收到虚拟事件「{ev}」"
            elif ev:
                summary = f"{dev_name} · 收到「{ev}」"
            else:
                summary = f"{dev_name} · 收到一个事件（该型号无官方名称）"
        elif aiid is not None:
            # 动作：中枢虚拟事件 siid=4, aiid=1 直接译为「发出虚拟事件」
            is_virtual_emit = str(siid) == "4" and str(aiid) == "1"
            act = "发出虚拟事件" if is_virtual_emit else _action_label(urn, siid, aiid)
            detail = ""
            parts = []
            for i in (props.get("ins") or []):
                if not isinstance(i, dict):
                    continue
                if i.get("value") not in (None, ""):
                    parts.append(str(i["value"]))
                elif i.get("id"):
                    ivid = str(i["id"])
                    ivn = _resolve_var_name(ivid, str(i.get("scope") or "global"), var_map)
                    parts.append(f"取自变量「{ivn}」" if ivn and ivn != ivid else "变量内容")
            if parts:
                joined = "、".join(parts)
                detail = f"（{joined}）" if any(p.startswith("取自变量") for p in parts) else f"「{joined}」"
            summary = f"{dev_name} · {act}{detail}"
        elif piid is not None:
            pn = _prop_label(urn, siid, piid)
            op_raw = str(props.get("operator") or "=")
            op_cn = _OP_CN.get(op_raw, op_raw)
            if ntype == "deviceInput":
                if op_raw in ("include", "notInclude", "not_include", "between"):
                    val = _vals(props.get("v1"), urn, siid, piid)
                    if op_raw == "between":
                        val = f"{val} ~ {_vals(props.get('v2'), urn, siid, piid)}"
                else:
                    val = _fmt_val(props.get("v1"))
                summary = f"{dev_name} · {pn} {op_cn} {val}"
            elif ntype == "deviceOutput":
                summary = f"{dev_name} · {pn} → {_fmt_val(props.get('value'))}"
            else:
                # deviceGet 是「查当前值再比较」，光写「读取 XX」丢掉比较条件，
                # 用户看不出这条闸门到底在卡什么。
                if op_raw in ("include", "notInclude", "not_include"):
                    val = _vals(props.get("v1"), urn, siid, piid)
                    summary = f"确认 {dev_name} · {pn} {op_cn} {val}"
                elif props.get("v1") is not None:
                    summary = f"确认 {dev_name} · {pn} {op_cn} {_fmt_val(props.get('v1'))}"
                else:
                    summary = f"读取 {dev_name} · {pn}"
    elif ntype == "statusLast":
        summary = f"状态持续保持满 {_ms_text(props.get('timeout'))}"
    elif ntype == "delay":
        # ⚠️ delay 节点的时长在 **props.timeout**，不是 props.delay。
        # （写 props.delay 会永远拿到 None，显示成「延时等待 None」。）
        # cfg 里还有一份 {unit:'min', value:10} 的人类可读形式，优先用它 ——
        # 它保留了用户当初填的单位（10 分钟 比 600 秒 更贴近原意）。
        txt = ""
        cu, cv = str((cfg or {}).get("unit") or ""), (cfg or {}).get("value")
        if cu and cv is not None:
            unit_cn = {"hour": "小时", "min": "分钟", "minute": "分钟",
                       "second": "秒", "s": "秒", "ms": "毫秒"}.get(cu)
            if unit_cn:
                txt = f"{cv:g} {unit_cn}" if isinstance(cv, (int, float)) else f"{cv} {unit_cn}"
        if not txt:
            txt = _ms_text(props.get("timeout"))
        # 0 秒延时是编译器自动塞的占位节点，说「延时等待 0 秒」
        # 只会让用户以为哪里配错了。
        summary = "（无实际延时）" if txt in ("0 秒", "") else f"延时等待 {txt}"
    elif ntype == "alarmClock":
        hhmm = f"{int(props.get('hour', 0)):02d}:{int(props.get('minute', 0)):02d}"
        week = props.get("week") or []
        # week 为空 = 每天都触发（网关语义），不能显示成「星期 []」。
        # 网关的星期是 0=周日…6=周六，这里转成中文，用户才对得上日历。
        if not week:
            when = "每天"
        else:
            names = ["日", "一", "二", "三", "四", "五", "六"]
            try:
                days = sorted({int(w) % 7 for w in week})
                when = "周" + "、".join(names[d] for d in days)
            except (TypeError, ValueError):
                when = "每周"
        summary = f"{when} {hhmm} 定时触发"
    elif ntype in ("varGet", "varChange", "varSetNumber", "varSetString"):
        vid = str(props.get("id") or "")
        sc = str(props.get("scope") or "global")
        sc_cn = _scope_label(sc)
        vname = _resolve_var_name(vid, sc, var_map)
        ref_vars.append(f"{sc}::{vname}")
        op_raw = str(props.get("operator") or "").strip()
        op_cn = _OP_CN.get(op_raw, op_raw)
        v1 = props.get("v1")
        if ntype == "varGet":
            if op_raw and v1 is not None and v1 != "":
                summary = f"确认{sc_cn}变量「{vname}」{op_cn} {_fmt_val(v1)}"
            else:
                summary = f"读取{sc_cn}变量「{vname}」"
        elif ntype == "varChange":
            if op_raw and v1 is not None and v1 != "":
                verb = "变为" if op_raw == "=" else op_cn
                summary = f"{sc_cn}变量「{vname}」{verb} {_fmt_val(v1)}"
            else:
                summary = f"{sc_cn}变量「{vname}」发生变化"
        else:
            raw_val = props.get("elements") if props.get("elements") is not None else props.get("value")
            val_txt = _fmt_elements(raw_val, var_map)
            summary = f"将{sc_cn}变量「{vname}」设为 {val_txt}"

    return {
        "id": nid,
        "type": ntype,
        "type_label": _TYPE_LABELS.get(ntype, ntype),
        "summary": summary,
        "did": did,
        "ref_vars": ref_vars,
        "outputs": n.get("outputs") or {},
    }


def parse_gateway_graph(
    graph: dict[str, Any],
    cfg: dict[str, Any] | None,
    dev_map: dict[str, dict[str, Any]],
    var_list: list[dict[str, Any]] | None = None,
    managed_prefix: str = "[AP]",
) -> dict[str, Any]:
    """解析单条中枢极客版自动化为分步中文详情卡片。"""
    gid = str(graph.get("id") or (cfg or {}).get("id") or "")
    name = str(((cfg or {}).get("userData") or {}).get("name") or gid)
    enable = bool((cfg or {}).get("enable", False))
    is_managed = bool(managed_prefix and name.startswith(managed_prefix))

    var_map: dict[str, dict[str, Any]] = {}
    for v in var_list or []:
        var_map[str(v.get("key") or "")] = v
        var_map[str(v.get("id") or "")] = v

    nodes = graph.get("nodes") or []
    triggers, conditions, actions, others = [], [], [], []
    used_vars: set[str] = set()

    for n in nodes:
        card = _describe_node(n, dev_map, var_map)
        used_vars.update(card["ref_vars"])
        nt = card["type"]
        if nt in _TRIGGER_SET:
            triggers.append(card)
        elif nt in _COND_SET:
            conditions.append(card)
        elif nt in _ACT_SET:
            actions.append(card)
        else:
            others.append(card)

    return {
        "id": gid,
        "source": "gateway",
        "name": name,
        "enable": enable,
        "is_managed": is_managed,
        "node_count": len(nodes),
        "triggers": triggers,
        "conditions": conditions,
        "actions": actions,
        "others": others,
        "used_vars": sorted(used_vars),
        "raw": {"id": gid, "cfg": cfg, "nodes": nodes},
    }


def analyze_variable_usage(variables: list[dict[str, Any]], graphs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """统计每个中枢变量被哪些自动化读/写。"""
    readers: dict[str, list[str]] = {}
    writers: dict[str, list[str]] = {}

    for g in graphs:
        gname = str(g.get("name") or g.get("id") or "")
        for n in g.get("nodes") or []:
            nt = str(n.get("type") or "")
            props = n.get("props") or {}
            vid = str(props.get("id") or "")
            sc = str(props.get("scope") or "global")
            if not vid:
                continue
            key = f"{sc}::{vid}"
            if nt in ("varGet", "varChange"):
                readers.setdefault(key, [])
                if gname not in readers[key]:
                    readers[key].append(gname)
            elif nt in ("varSetNumber", "varSetString"):
                writers.setdefault(key, [])
                if gname not in writers[key]:
                    writers[key].append(gname)

    out = []
    for v in variables:
        k = str(v.get("key") or f"{v.get('scope')}::{v.get('id')}")
        out.append({
            **v,
            "readers": readers.get(k, []),
            "writers": writers.get(k, []),
        })
    return out
