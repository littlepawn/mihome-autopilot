"""强静态语义与 Spec 校验器：在预览与写入网关/云端前拦截拓扑、Spec、暗坑与安全错误。"""
from __future__ import annotations

import re
from typing import Any

from . import bridge as bridge_mod
from . import config, device_facts, spec, store

_TRIGGER_TYPES = {
    "onLoad", "alarmClock", "deviceInput", "deviceInputSetVar",
    "timeRange", "varChange", "loop",
}

# Pin 颜色语义（对照实机与官方极客版前端）：
# - _STATE_ONLY_INPUT_TYPES：仅接受状态电平（state / event|state）输出
# - _EVENT_ONLY_OUTPUT_TYPES：仅输出瞬态事件（event），不能接入状态端口
_STATE_ONLY_INPUT_TYPES = {"logicAnd", "logicOr", "logicNot", "statusLast"}
_EVENT_ONLY_OUTPUT_TYPES = {
    "alarmClock", "delay", "deviceOutput", "deviceGet", "varGet",
    "condition", "loop", "signalOr", "onlyNTimes", "modeSwitch",
    "onLoad", "deviceInputSetVar", "deviceGetSetVar",
    "varSetNumber", "varSetString", "eventSequence",
}
_NODE_ID_RE = re.compile(r"^[A-Za-z0-9]+$")

# 1:1 复刻官方极客版前端 varSetNumber 算术表达式校验
_EXPR_OPS = {
    ",": ("comma", 0),
    "+": ("add", 1),
    "-": ("sub", 1),
    "*": ("mul", 2),
    "/": ("div", 2),
    "%": ("mod", 2),
}
_EXPR_FUNCS: dict[str, tuple[int | None, int | None]] = {
    "": (1, None),
    "abs": (1, None), "pow": (2, None), "log": (2, None),
    "sin": (1, None), "cos": (1, None), "tan": (1, None),
    "asin": (1, None), "acos": (1, None), "atan": (1, None),
    "max": (None, 1), "min": (None, 1),
    "round": (1, None), "floor": (1, None), "ceil": (1, None),
    "rand": (0, None), "randint": (2, None),
    "now": (0, None), "year": (0, None), "month": (0, None),
    "date": (0, None), "day": (0, None), "hours": (0, None),
    "minutes": (0, None), "seconds": (0, None),
    "pi": (0, None), "e": (0, None),
}
_UNARY_PRECEDERS = {"e", "+", "-", "*", "/", "%"}


def _eval_expr_arity(text: str) -> int:
    s = text.strip()
    chosen_name, chosen_pri = "number", 4
    split_idx: int | None = None
    depth = 0
    for i, ch in enumerate(s):
        if ch == "(":
            if depth == 0 and chosen_pri > 3:
                chosen_name, chosen_pri = "func", 3
                split_idx = i
            depth += 1
            continue
        if ch == ")":
            depth -= 1
            if depth < 0:
                raise ValueError("括号不匹配")
            continue
        if depth != 0:
            continue
        if ch in ("+", "-"):
            j = i - 1
            while j >= 0 and s[j] == " ":
                j -= 1
            if j >= 0 and s[j] in _UNARY_PRECEDERS:
                continue
        op = _EXPR_OPS.get(ch)
        if op is not None and op[1] <= chosen_pri:
            chosen_name, chosen_pri = op
            split_idx = i
    if depth != 0:
        raise ValueError("括号未闭合")
    if chosen_name == "comma":
        assert split_idx is not None
        return _eval_expr_arity(s[:split_idx]) + _eval_expr_arity(s[split_idx + 1:])
    if chosen_name in ("add", "sub"):
        assert split_idx is not None
        left = s[:split_idx]
        lc = 1 if not left.strip() else _eval_expr_arity(left)
        rc = _eval_expr_arity(s[split_idx + 1:])
        if lc != 1 or rc != 1:
            raise ValueError("二元运算操作数不合法")
        return 1
    if chosen_name in ("mul", "div", "mod"):
        assert split_idx is not None
        if _eval_expr_arity(s[:split_idx]) != 1 or _eval_expr_arity(s[split_idx + 1:]) != 1:
            raise ValueError("二元运算操作数不合法")
        return 1
    if chosen_name == "func":
        assert split_idx is not None
        if not s.endswith(")"):
            raise ValueError("函数调用或括号后存在多余内容")
        fname = s[:split_idx].strip()
        fdef = _EXPR_FUNCS.get(fname)
        if fdef is None:
            raise ValueError(f"不支持的函数「{fname}」")
        inner = s[split_idx + 1:-1]
        argc = 0 if not inner.strip() else _eval_expr_arity(inner)
        exact, min_a = fdef
        if exact is not None and argc != exact:
            raise ValueError(f"函数「{fname or '()'}」需要 {exact} 个参数，实际 {argc} 个")
        if min_a is not None and argc < min_a:
            raise ValueError(f"函数「{fname}」至少需要 {min_a} 个参数")
        return 1
    if not s:
        raise ValueError("缺少操作数")
    if s == "$":
        return 1
    try:
        float(s)
    except ValueError:
        raise ValueError(f"非法操作数「{s}」") from None
    return 1


def check_var_expr(elements: Any) -> str | None:
    """校验 varSetNumber 的 props.elements 算术表达式，非法返回错误原因。"""
    if not isinstance(elements, list) or not elements:
        return "varSetNumber 的 elements 不能为空"
    parts: list[str] = []
    for idx, el in enumerate(elements):
        if not isinstance(el, dict):
            return f"elements[{idx}] 必须是对象"
        et = str(el.get("type") or "")
        if et == "const":
            parts.append(str(el.get("value") if el.get("value") is not None else ""))
        elif et == "var":
            if not str(el.get("id") or el.get("value") or "").strip():
                return f"elements[{idx}] 缺少变量 id"
            parts.append("$")
        else:
            parts.append(str(el.get("value") if el.get("value") is not None else "$"))
    try:
        _eval_expr_arity("".join(parts))
    except ValueError as exc:
        return str(exc)
    return None

# 网关 setGraph 的硬性格式要求（实测 -10002 逐字段试出来的）。
# 这几条不满足时网关会直接拒收整张图，属于「部署必失败」，必须在校验阶段拦下。
_MUST_HAVE_CFG = ("pos", "name", "version")

# 时长类节点：字段名写错网关不报错、但节点永远不生效（静默失效），最坑
_DURATION_FIELD = {
    "delay": "timeout",
    "statusLast": "timeout",
    "eventSequence": "timeout",
    "loop": "interval",
}


# ---- 端口语义（决定「多路写入」算不算冲突）--------------------------------
# 值语义：多路上游写同一端口会**静默覆盖**，后写的赢，网关不报错。
# 事件语义：来一次就触发一次，多路是合法设计（比如 condition.trigger 同时接
#           「按键」和「判据翻真」两条路，这是刻意为之）。
_VALUE_PORTS = {
    "logicAnd": ("input",),      # inputN
    "logicOr": ("input",),
    "logicNot": ("input",),
    "statusLast": ("input",),
    "condition": ("condition",),
}
_EVENT_PORTS = {
    "condition": ("trigger",),
    "loop": ("start", "stop"),
    "register": ("setTrue", "setFalse"),
    "onlyNTimes": ("input", "zero"),
    "counter": ("input", "zero"),
    "modeSwitch": ("input",),
    "deviceOutput": ("trigger",),
    "deviceGet": ("input",),
    "deviceGetSetVar": ("input",),
    "delay": ("input",),
}


def _is_value_port(ntype: str, port: str) -> bool:
    prefixes = _VALUE_PORTS.get(ntype)
    if not prefixes:
        return False
    return any(port == p or (p == "input" and port.startswith("input")) for p in prefixes)


def _validate_wiring(
    nodes: list[dict[str, Any]],
    by_id: dict[str, dict[str, Any]],
    wired_in: dict[str, set[str]],
    errors: list[str],
    warnings: list[str],
) -> None:
    """检查两类**网关不会报错、但会让自动化静默失效**的接线问题。

    ① **端口冲突**：多个上游写同一个「值语义」端口 → 后者覆盖前者。
       真实事故：logicAnd 只有 input0/input1，却接了 4 路上游，
       两路写 input0、两路写 input1；图上看着逻辑完整，
       实际「18-20 点只要灯亮就关」，与人在不在无关。网关零报错。

    ② **logicAnd 悬空输入**：`inputs` 里声明了没有上游的端口时，
       整个节点根本不求值（不是只影响那个端口），而且连输入边日志都不打。
       真实事故：删掉一个传感器后 andGate 仍声明 input0..input3，input2 悬空，
       导致该节点两天零求值、灯一次没开，排查时还以为是 delay 坏了。
       （logicOr / signalOr 不受此影响，所以只查 logicAnd。）
    """
    # ① 端口冲突
    incoming: dict[tuple[str, str], list[str]] = {}
    for n in nodes:
        src = str(n.get("id") or "")
        for port, dsts in (n.get("outputs") or {}).items():
            for dst in dsts or []:
                if "." not in str(dst):
                    continue
                d_id, d_port = str(dst).rsplit(".", 1)
                incoming.setdefault((d_id, d_port), []).append(f"{src}.{port}")

    for (d_id, d_port), srcs in incoming.items():
        if len(srcs) <= 1:
            continue
        d_type = str((by_id.get(d_id) or {}).get("type") or "")
        if _is_value_port(d_type, d_port):
            errors.append(
                f"端口冲突：{d_id}.{d_port} 被 {len(srcs)} 路上游同时写入"
                f"（{'、'.join(srcs)}）。网关不报错，但后写的会静默覆盖前面的，"
                f"这条自动化的判断会只生效一路。请给每路上游分配独立端口。"
            )

    # ③ timeRange 是时间窗口源（event|state）：无输入端口，输出既可连到
    #    logicAnd/logicOr/logicNot/condition.condition 做状态与门，也可作事件源。
    for n in nodes:
        nid = str(n.get("id") or "")
        ntype = str(n.get("type") or "")
        if ntype == "timeRange" and nid != "timeRange" and (n.get("inputs") or {}):
            errors.append(f"timeRange 节点 {nid} 不应该有输入端口（它是时间窗口源，不是闸门）")

    # ④ nop 禁止连入/连出；Pin 颜色兼容校验（纯事件输出不能连到纯状态输入）
    for n in nodes:
        nid = str(n.get("id") or "")
        ntype = str(n.get("type") or "")
        for port, dsts in (n.get("outputs") or {}).items():
            for dst in dsts or []:
                if "." not in str(dst):
                    continue
                d_id, d_port = str(dst).rsplit(".", 1)
                if ntype == "nop":
                    errors.append(f"备注节点 nop（{nid}）禁止向外连线（{dst}）")
                d_node = by_id.get(d_id)
                if not d_node:
                    continue
                d_type = str(d_node.get("type") or "")
                if d_type == "nop":
                    errors.append(f"节点 {nid}.{port} 禁止连入备注节点 nop（{d_id}）")
                if ntype in _EVENT_ONLY_OUTPUT_TYPES:
                    if d_type in _STATE_ONLY_INPUT_TYPES or (d_type == "condition" and d_port == "condition"):
                        errors.append(
                            f"节点 {nid}（{ntype}）只输出瞬态事件，不能连到状态输入 {d_id}（{d_type}）.{d_port}"
                        )

    # ② 逻辑类节点悬空输入
    # logicAnd 最严重（整节点不求值），但 logicOr / signalOr 有同类风险：
    # 声明了永远不会有上游的端口，要么永假要么行为未定义。
    for n in nodes:
        if str(n.get("type")) not in ("logicAnd", "logicOr", "signalOr"):
            continue
        nid = str(n.get("id") or "")
        declared = set((n.get("inputs") or {}).keys())
        used = wired_in.get(nid, set())
        dangling = declared - used
        if dangling:
            errors.append(
                f"{n.get('type')} 节点 {nid} 声明了没有上游的端口：{'、'.join(sorted(dangling))}。"
                f"这种节点在网关侧**整个都不会求值**（不是只影响那个端口），"
                f"而且日志里连输入边都不打，非常难查。请让 inputs 恰好等于已接线的端口集合。"
            )


def _validate_node_shape(nid: str, n: dict[str, Any], errors: list[str]) -> None:
    ntype = str(n.get("type") or nid)

    cfg = n.get("cfg")
    if not isinstance(cfg, dict):
        errors.append(f"节点 {nid} 缺少 cfg（网关会报 Invalid cfg.version）")
    else:
        for k in _MUST_HAVE_CFG:
            if cfg.get(k) in (None, ""):
                errors.append(f"节点 {nid}({ntype}) 缺少 cfg.{k}（网关会报 Invalid cfg.version）")

    if not isinstance(n.get("inputs"), dict):
        errors.append(f"节点 {nid}({ntype}) 的 inputs 必须是字典，实际是 {type(n.get('inputs')).__name__}")

    outs = n.get("outputs")
    if not isinstance(outs, dict):
        errors.append(f"节点 {nid}({ntype}) 的 outputs 必须是字典，实际是 {type(outs).__name__}")
    elif "output" not in outs:
        # 设备类节点即使没有下游也必须显式给 "output": []
        errors.append(f"节点 {nid}({ntype}) 的 outputs 缺少「output」端口（网关会报 No output）")

    # logicAnd 的 inputs 必须**恰好等于**已接线端口集合。
    # 声明了没有上游的端口时，整个节点根本不求值（不是只影响那个端口），
    # 而且连「上游 → 它」的输入边日志都不打，看起来像上游没产出 —— 极难排查。
    # 实测：logicOr / signalOr 不受影响，只有 logicAnd 有这个问题。
    if ntype == "logicAnd":
        declared = set((n.get("inputs") or {}).keys())
        # 由调用方在跑完连线分析后回填 _wired_in；这里先跳过，见 _validate_wiring
        pass

    # dtype 只接受三个值（真机实测）。写 number/string 会被网关 -10002 拒收。
    props = n.get("props") or {}
    if "dtype" in props:
        dt = str(props.get("dtype"))
        if dt not in ("boolean", "int", "float"):
            errors.append(
                f"节点 {nid}({ntype}) 的 props.dtype={dt!r} 非法，"
                f"网关只认 boolean / int / float（写 number 或 string 会被 -10002 拒收）"
            )

    # cfg.unit 只认 ms/s/min/hour（真机 118 个时长节点统计），写 "sec" 会让
    # 后台显示与 props.timeout 不一致。
    if ntype in _DURATION_FIELD:
        unit = (n.get("cfg") or {}).get("unit")
        if unit is not None and str(unit) not in ("ms", "s", "min", "hour"):
            errors.append(
                f"节点 {nid}({ntype}) 的 cfg.unit={unit!r} 非法，"
                f"只认 ms / s / min / hour（注意不是 sec）"
            )

    want = _DURATION_FIELD.get(ntype)
    if want:
        props = n.get("props") or {}
        if want not in props:
            errors.append(
                f"节点 {nid}({ntype}) 的时长必须写在 props.{want}，当前没有该字段（网关不报错但永不生效）"
            )
        else:
            try:
                if float(props[want]) <= 0:
                    errors.append(f"节点 {nid}({ntype}) 的 props.{want} 必须大于 0")
            except (TypeError, ValueError):
                errors.append(f"节点 {nid}({ntype}) 的 props.{want} 不是数字")


def _validate_gateway_graph(
    graph: dict[str, Any],
    dev_map: dict[str, dict[str, Any]],
    hub_dids: set[str],
    errors: list[str],
    warnings: list[str],
) -> None:
    nodes = graph.get("nodes") or []
    if not isinstance(nodes, list) or not nodes:
        errors.append("中枢自动化节点列表不能为空")
        return

    ids: set[str] = set()
    by_id: dict[str, dict[str, Any]] = {}
    for n in nodes:
        nid = str(n.get("id") or "")
        if not nid:
            errors.append("存在缺少 id 的节点")
            continue
        if nid in ids:
            errors.append(f"节点 id 重复：{nid}")
        if not _NODE_ID_RE.match(nid):
            warnings.append(f"节点 id「{nid}」含非字母数字字符，建议改用 [A-Za-z0-9]+ 以兼容官方编辑器")
        ids.add(nid)
        by_id[nid] = n
        _validate_node_shape(nid, n, errors)

    if not any(str(n.get("type")) in _TRIGGER_TYPES for n in nodes):
        errors.append("自动化缺少触发源节点（deviceInput / alarmClock / onLoad / loop 等）")

    # 记录每个节点被连入的端口
    wired_in: dict[str, set[str]] = {nid: set() for nid in by_id}
    for n in nodes:
        outputs = n.get("outputs") or {}
        if not isinstance(outputs, dict):
            errors.append(f"节点 {n.get('id')} 的 outputs 必须是字典")
            continue
        for port, dsts in outputs.items():
            for dst in dsts or []:
                if "." not in str(dst):
                    errors.append(f"非法连线目标：{dst}（缺少端口）")
                    continue
                d_id, d_port = str(dst).rsplit(".", 1)
                if d_id not in by_id:
                    errors.append(f"悬空连线：目标节点 {d_id} 不存在")
                    continue
                wired_in[d_id].add(d_port)

    _validate_wiring(nodes, by_id, wired_in, errors, warnings)
    _seen_access_warn: set[str] = set()

    for n in nodes:
        nid = str(n.get("id") or "")
        ntype = str(n.get("type") or "")
        props = n.get("props") or {}
        cfg = n.get("cfg") or {}
        inputs = n.get("inputs") or {}

        # 必选输入声明校验
        if ntype == "deviceOutput" and "trigger" not in inputs:
            errors.append(f"deviceOutput 节点 {nid} 缺少 inputs=['trigger'] 声明")
        if ntype == "deviceGet" and "input" not in inputs:
            errors.append(f"deviceGet 节点 {nid} 缺少 inputs=['input'] 声明")

        # 暗坑校验：statusLast 必须为毫秒
        if ntype == "statusLast":
            timeout = props.get("timeout")
            try:
                t_val = float(timeout) if timeout is not None else None
            except (TypeError, ValueError):
                t_val = None
            if t_val is not None and t_val < 1000:
                errors.append(f"statusLast 节点 {nid} timeout={timeout} 疑似使用秒而非毫秒（必须 >= 1000）")
            elif timeout is None:
                errors.append(f"statusLast 节点 {nid} timeout={timeout} 疑似使用秒而非毫秒（必须 >= 1000）")

        # 暗坑校验：loop 必须有 start 输入
        if ntype == "loop" and "start" not in wired_in.get(nid, set()):
            errors.append(f"loop 节点 {nid} 缺少 start 连线，将永远不会启动")

        # varSetNumber 算术表达式语法校验（与官方极客版前端 1:1 对齐）
        if ntype == "varSetNumber" and props.get("elements") is not None:
            expr_err = check_var_expr(props.get("elements"))
            if expr_err:
                errors.append(f"varSetNumber 节点 {nid} 表达式非法：{expr_err}")

        # 中枢全局变量写入提醒（不阻塞，但提示影响面）
        if ntype in ("varSetNumber", "varSetString") and str(props.get("scope") or "") == "global":
            vid = str(props.get("id") or "")
            warnings.append(f"节点 {nid} 将写入中枢全局变量「{vid}」，可能影响其他引用该变量的自动化")

        # 设备与 Spec 校验
        if ntype in ("deviceInput", "deviceInputSetVar", "deviceOutput", "deviceGet", "deviceGetSetVar"):
            did = str(props.get("did") or "")
            if not did:
                errors.append(f"{ntype} 节点 {nid} 缺少 did")
                continue
            is_hub = did in hub_dids
            dev = dev_map.get(did)
            if not dev and not is_hub:
                errors.append(f"{ntype} 节点 {nid} 引用的设备 did={did} 不在当前家庭画像中")
                continue
            if ntype in ("deviceInput", "deviceInputSetVar") and dev:
                push_ok = dev.get("pushAvailable") if "pushAvailable" in dev else dev.get("push_available")
                if push_ok is False:
                    warnings.append(
                        f"{ntype} 节点 {nid} 引用的设备「{dev.get('name') or did}」不支持本地推送"
                        f"（pushAvailable=false），可能无法在网关本地触发"
                    )

            urn = str((cfg.get("urn") if isinstance(cfg, dict) else "") or (dev.get("urn") if dev else "") or "")
            siid = props.get("siid")
            piid = props.get("piid")
            eiid = props.get("eiid")
            aiid = props.get("aiid")

            # 网关虚拟事件总线 siid=4, aiid=1 / eiid=1 跳过外部 spec
            if is_hub and str(siid) == "4":
                continue

            if urn and siid is not None:
                if piid is not None:
                    need_write = ntype == "deviceOutput"
                    ok, msg = spec.validate_property(urn, siid, piid, need_write=need_write)
                    if msg == "unknown_access":
                        # 只有写操作（deviceOutput）才关心属性是否可写；触发器/读取节点读只读属性是正常行为
                        if need_write:
                            wkey = f"{did}:{siid}.{piid}"
                            if wkey not in _seen_access_warn:
                                _seen_access_warn.add(wkey)
                                warnings.append(
                                    f"无法确认「{dev.get('name', did) if dev else did}」的 {siid}.{piid} 是否可写"
                                    f"（本地缺少该设备的可读写信息）。如果这条自动化不生效，"
                                    f"多半是写到了只读属性上。"
                                )
                    elif not ok:
                        errors.append(f"节点 {nid} Spec 校验失败：{msg}")
                    if ntype == "deviceGet" and spec.is_enum_property(urn, siid, piid):
                        errors.append(f"节点 {nid} 使用 deviceGet 读取枚举属性 {siid}.{piid}（实测会恒返回 0），请改用 deviceInput")
                if eiid is not None:
                    ok, msg = spec.validate_event(urn, siid, eiid)
                    if not ok:
                        errors.append(f"节点 {nid} 事件校验失败：{msg}")
                if aiid is not None:
                    ok, msg = spec.validate_action(urn, siid, aiid)
                    if not ok:
                        errors.append(f"节点 {nid} 动作校验失败：{msg}")

            # 离线提示（警告不阻塞）
            if dev and not dev.get("online"):
                warnings.append(f"设备「{dev.get('name', did)}」当前显示离线，自动化部署后可能暂不响应")


def _validate_mihome_scene(
    scene: dict[str, Any],
    prefix: str,
    errors: list[str],
    warnings: list[str],
) -> None:
    name = str(scene.get("name") or "")
    if prefix and not name.startswith(prefix):
        errors.append(f"米家场景「{name}」缺少托管前缀「{prefix}」，已拦截")
    if not scene.get("home_id"):
        errors.append("米家场景缺少 home_id")
    trigs = ((scene.get("scene_trigger") or {}).get("triggers")) or []
    acts = ((scene.get("scene_action") or {}).get("actions")) or []
    if not trigs:
        errors.append("米家场景缺少触发条件 triggers")
    if not acts:
        errors.append("米家场景缺少执行动作 actions")


def _rule_matches_scope(rule: dict[str, Any], plan: dict[str, Any], dev_map: dict[str, dict[str, Any]]) -> bool:
    st = str(rule.get("scope_type") or "global")
    sk = str(rule.get("scope_key") or "").strip()
    if st == "global" or not sk:
        return True
    bp = plan.get("blueprint") or {}
    if st == "room":
        if sk in str(plan.get("name") or ""):
            return True
        for item in (bp.get("triggers") or []) + (bp.get("conditions") or []) + (bp.get("actions") or []):
            d = dev_map.get(str(item.get("did") or ""))
            if d and d.get("room_name") == sk:
                return True
        return False
    if st in ("device", "model"):
        return sk in str(bp)
    return True


def _check_learned_guards(
    plan: dict[str, Any],
    rules: list[dict[str, Any]],
    dev_map: dict[str, dict[str, Any]],
    warnings: list[str],
    errors: list[str],
) -> None:
    bp = plan.get("blueprint") or {}
    for r in rules:
        if not r.get("enabled"):
            continue
        guard = r.get("guard") or {}
        if not guard or not _rule_matches_scope(r, plan, dev_map):
            continue
        min_no_person = guard.get("min_no_person_sec")
        if min_no_person is not None:
            for t in bp.get("triggers") or []:
                last_sec = t.get("last_sec")
                if last_sec is not None and int(last_sec) < int(min_no_person):
                    errors.append(
                        f"命中已学习规则「{r['title']}」：当前持续延时 {last_sec}s 低于保护下限 {min_no_person}s"
                    )
        forbid_did = str(guard.get("forbid_did") or "")
        if forbid_did and forbid_did in str(bp):
            warnings.append(f"注意已学习规则「{r['title']}」：{r['content']}")


def _validate_operators(graph: dict[str, Any], errors: list[str]) -> None:
    """检查每个节点的 operator 是否被网关接受。

    存在的理由：这个 bug 的形态是「编译绿灯、网关红灯」——
    编译层校验全过，用户看到 validation.ok=true 放心点部署，
    然后网关甩一个 `-10002 Invalid operator` 回来。
    所以必须在**部署前**就把算子问题变成 visible error。

    判据与编译器共用 `normalize_operator`，保证两层不会漂移。
    """
    from .compiler import OperatorError, normalize_operator, normalize_var_operator

    for n in graph.get("nodes") or []:
        ntype = str(n.get("type"))
        props = n.get("props") or {}
        if "operator" not in props:
            continue
        nid = str(n.get("id") or "?")
        try:
            if ntype in ("varGet", "varChange"):
                normalize_var_operator(props["operator"])
            elif ntype in ("deviceInput", "deviceGet"):
                dt = str(props.get("dtype") or "")
                if dt:
                    normalize_operator(props["operator"], dt)
        except OperatorError as exc:
            errors.append(f"节点 {nid}({ntype})：{exc}")


def _validate_global_variables(
    graph: dict[str, Any],
    gateway_vars: list[dict[str, Any]] | None,
    errors: list[str],
) -> None:
    if gateway_vars is None:
        return
    known: dict[str, str] = {}
    for v in gateway_vars:
        if not isinstance(v, dict) or not v.get("id"):
            continue
        scope = str(v.get("scope") or ("global" if v.get("is_global", True) else "local"))
        if scope == "global":
            known[str(v["id"])] = str(v.get("type") or v.get("varType") or "")
    for n in graph.get("nodes") or []:
        if not isinstance(n, dict):
            continue
        ntype = str(n.get("type") or "")
        if ntype not in ("varChange", "varGet", "varSetNumber", "varSetString"):
            continue
        p = n.get("props") or {}
        sc = str(p.get("scope") or "global")
        vid = str(p.get("id") or "")
        if sc != "global" or not vid:
            continue
        nid = str(n.get("id") or "")
        if vid not in known:
            errors.append(f"节点 {nid}（{ntype}）引用的中枢全局变量「{vid}」不存在")
            continue
        vt = known[vid]
        if ntype == "varSetNumber" and vt and vt != "number":
            errors.append(f"节点 {nid}（varSetNumber）写入全局变量「{vid}」，但该变量类型为 {vt}")
        elif ntype == "varSetString" and vt and vt != "string":
            errors.append(f"节点 {nid}（varSetString）写入全局变量「{vid}」，但该变量类型为 {vt}")


def validate_plan(
    plan: dict[str, Any],
    home_profile: dict[str, Any],
    *,
    learned_rules: list[dict[str, Any]] | None = None,
    gateway_vars: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    cfg = config.load()
    prefix = str(cfg.get("managed_prefix") or "[AP]")

    dev_map = {str(d["did"]): d for d in (home_profile.get("devices") or [])}
    hub_dids = {str(h["did"]) for h in (home_profile.get("hubs") or [])}
    cfg_hub = str((cfg.get("gateway") or {}).get("hub_did") or "")
    if cfg_hub:
        hub_dids.add(cfg_hub)

    if plan.get("gateway_graph"):
        _validate_gateway_graph(plan["gateway_graph"], dev_map, hub_dids, errors, warnings)
        _validate_operators(plan["gateway_graph"], errors)
        _validate_global_variables(plan["gateway_graph"], gateway_vars, errors)
    if plan.get("mihome_scene"):
        _validate_mihome_scene(plan["mihome_scene"], prefix, errors, warnings)
    if not plan.get("gateway_graph") and not plan.get("mihome_scene"):
        errors.append("编译结果既无中枢自动化也无米家场景")

    # 双边环路检测
    cycle_errs = bridge_mod.detect_bridge_cycles()
    errors.extend(cycle_errs)

    rules = learned_rules if learned_rules is not None else store.list_learned_rules(only_enabled=True)
    _check_learned_guards(plan, rules, dev_map, warnings, errors)

    # 自反馈风险：同一条规则里「改了某设备 → 又用它当触发」，可能自己触发自己。
    # 网关不会拦，但会形成无限循环（改了 → 触发 → 再改 → …）。
    try:
        bp2 = plan.get("blueprint") or {}
        trig_pairs = set()
        for t in bp2.get("triggers") or []:
            if t.get("did") and t.get("siid") is not None and t.get("piid") is not None:
                trig_pairs.add((str(t["did"]), int(t["siid"]), int(t["piid"])))
        for a in bp2.get("actions") or []:
            if a.get("kind", "device_prop") != "device_prop":
                continue
            did_a = str(a.get("did") or "")
            d_a = dev_map.get(did_a) or {}
            hints = d_a.get("spec_hints") or {}
            # 动作里没写明 siid/piid 时，编译器会按设备默认值补齐 ——
            # 这里也要用同一套默认值，否则「触发和动作其实是同一属性」永远比不出来。
            siid_a = a.get("siid")
            piid_a = a.get("piid")
            if siid_a is None or piid_a is None:
                siid_a = hints.get("power_siid") or hints.get("control_siid")
                piid_a = hints.get("power_piid") or hints.get("control_piid")
            if siid_a is None or piid_a is None:
                continue
            key = (did_a, int(siid_a), int(piid_a))
            if key in trig_pairs:
                d = dev_map.get(key[0]) or {}
                warnings.append(
                    f"「{d.get('name', key[0])}」既是这条自动化的触发条件、又是它的执行动作"
                    f"（同一个属性 {key[1]}.{key[2]}）。可能形成「改了就触发、触发又去改」的自我循环，"
                    f"建议换一个触发条件，或确认不会互相触发。"
                )
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"自我循环检查未完成：{exc}")

    # 用户指定的执行位置如果实现不了，必须**明确报错**，不能静默改成别的位置。
    # 实测过的坑：强制「仅中枢本地」但又要求小爱播报，播报节点被塞进网关图里，
    # 网关根本播不了，这条自动化会静默失效 —— 而校验器当时直接放行。
    try:
        from .blueprint import AutomationSpec, unsatisfiable_reasons
        bp = plan.get("blueprint") or {}
        if bp:
            reasons = unsatisfiable_reasons(AutomationSpec.from_dict(bp), home_profile)
            from .blueprint import placement_caveats
            for cav in placement_caveats(AutomationSpec.from_dict(bp), home_profile):
                warnings.append(cav)
            if reasons:
                where = "仅中枢本地" if bp.get("preferred_placement") == "gateway_only" else "仅米家云端"
                other = "只用米家自动化" if bp.get("preferred_placement") == "gateway_only" else "只用中枢极客版"
                errors.append(
                    f"你选的执行位置「{where}」做不了这条自动化：" + "；".join(reasons)
                    # 可视化编排里没有「智能推荐」这个选项，只能二选一，
                    # 所以提示要给出**它实际能点的那个按钮**。
                    + f"。可以换成「{other}」，或者去掉做不到的那部分再试。"
                )
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"执行位置检查未完成：{exc}")

    # 设备实情检查：型号级的硬事实（不上报的设备、分钟档枚举、电池设备等）。
    # 这一层是「spec 校验查不到、但真机会踩」的部分，见 app/device_facts.py。
    try:
        fp = device_facts.check_plan(plan, home_profile)
        errors.extend(fp.get("errors") or [])
        warnings.extend(fp.get("warnings") or [])
    except Exception as exc:  # noqa: BLE001
        # 这层是增强，不能因为它崩了就把整个校验搞挂
        warnings.append(f"设备实情检查未能完成：{exc}")

    return {"ok": len(errors) == 0, "errors": errors, "warnings": warnings}
