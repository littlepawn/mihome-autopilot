"""聊天助手的工具集：让 AI 真的能「看见」用户的家庭，而不是凭空编。

设计原则（每条都是从 xgg 的实战教训来的）：

1. **工具返回的是「结论」不是「原始数据」**
   网关日志一页 2.5 万行 / 1.7MB。把原始行塞给模型有两个后果：
   上下文被顶爆（实测超 ~90K 字符上游直接吐空流）、模型还会漏看关键行。
   所以这里先在服务端聚合（每个节点被调几次、哪里断了、错误码分布），
   模型只读摘要。

2. **写操作绝不直接执行**
   所有会改网关/云端状态的动作都只返回一张「待确认卡片」（pending action），
   由前端渲染成按钮，用户点了才真的落库。这样：
   - 模型不可能因为理解错一句话就删掉用户手建的真实自动化
   - 用户始终知道「将要发生什么」，而不是事后才发现

3. **工具描述本身就是提示词**
   description 里写清「什么时候用、返回什么、别拿它干什么」，
   比在 system prompt 里写十行「请先查再改」有效得多。

4. **每个工具都要能在网关未连接时优雅失败**
   返回 {"ok": false, "error": "..."}，而不是抛异常把整轮对话打断。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any

from . import config, evolution, home_profile as hp_mod, spec, store
from .gateway import manager as gw_manager

log = logging.getLogger("autopilot.chat_tools")

# 日志聚合缓存：网关日志拉一次要 1-2 秒，一轮对话里多次查同一批日志没必要重拉
_LOG_CACHE: dict[str, Any] = {"at": 0.0, "lines": []}
_LOG_TTL = 20.0


# ---------------------------------------------------------------- 工具定义（给模型看）
TOOL_SPECS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_home_overview",
            "description": (
                "查看这个家的整体情况：设备总数、房间、有几个中枢网关、"
                "中枢上已有的自动化条数和米家云端场景条数。"
                "**排错第一步先调它**，用来确认「网关连上了没」「家里到底有什么」。"
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_devices",
            "description": (
                "按房间或关键词查设备。返回 did、名称、房间、角色、在线状态、"
                "以及它挂在中枢还是只在云端。"
                "需要拿到 did 才能查某台设备的状态，或建自动化时指定目标设备。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "room": {"type": "string", "description": "房间名，留空表示全部房间"},
                    "keyword": {"type": "string", "description": "设备名关键词，如「书房灯」"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_device_state",
            "description": (
                "查某台设备**当前**的属性和取值（比如灯现在是开还是关、温度是多少）。"
                "注意：设备清单里没有实时值，必须用这个工具查。"
                "返回里每条都有 siid.piid、中文属性名、当前值，可直接用于判断。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "device": {"type": "string", "description": "设备 did 或设备名（支持模糊匹配）"},
                },
                "required": ["device"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_automations",
            "description": (
                "列出中枢极客版上的全部自动化，含 id、名称、是否启用、是否本工具托管（名称带前缀）。"
                "用户说「我那条关灯的自动化」时，先用它把候选找出来，再拿 id 去查详情。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string", "description": "按名称关键词过滤，留空列出全部"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_automation_detail",
            "description": (
                "把一条中枢自动化翻译成人能看懂的步骤：触发条件、条件判断、执行动作，"
                "每一步都带中文设备名和属性名。支持 format='text' 紧凑视图与 focus 子图截取。"
                "**判断「这条自动化为什么不触发」必须先用它看清链路结构。**"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "automation_id": {"type": "string", "description": "自动化 id（来自 list_automations）"},
                    "format": {"type": "string", "enum": ["full", "text"], "description": "输出格式：full=中文步骤，text=一行一节点紧凑文本（省 ~79% token）"},
                    "focus": {"type": "array", "items": {"type": "string"}, "description": "仅 format='text' 生效：聚焦的节点 id 列表"},
                    "depth": {"type": "integer", "description": "仅 format='text' 且传 focus 时生效：上下游扩展跳数，默认 1"},
                },
                "required": ["automation_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_consumables",
            "description": (
                "查询全屋所有电池电量与滤芯等耗材剩余百分比（米家云 standard_consumable_items）。"
                "**用户问「哪些设备快没电」「电量低」「换电池」「滤芯剩多少」时必须优先调用此工具**，"
                "不要逐台猜设备调 get_device_state。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "low_only": {"type": "boolean", "description": "是否仅返回低于阈值的低电量/低耗材项，默认 false"},
                    "threshold": {"type": "integer", "description": "低电量预警阈值百分比（1-100），默认 20"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "diagnose_automation",
            "description": (
                "诊断一条自动化「到底有没有跑、跑到哪一步断了」。"
                "服务端会把网关日志按节点聚合成：哪个节点执行过几次、哪个条件恒假、"
                "哪里出现下发超时(-205006)、哪里有报错。"
                "**这是回答「我的自动化没反应」最有力的工具，优先于直接看原始日志。**"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "automation_id": {"type": "string", "description": "自动化 id，留空则体检所有托管自动化"},
                    "hours": {"type": "number", "description": "看最近多少小时的日志，默认 24"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_variables",
            "description": (
                "列出中枢变量（全局和局部），含中文名、类型、当前值、被哪些自动化读/写。"
                "用户提到「那个控制状态的变量」时用它定位。"
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_knowledge",
            "description": (
                "在项目的极客版知识库里检索（协议细节、节点暗坑、错误码含义、排错流程）。"
                "遇到「为什么不能用某个写法」「这个错误码是什么意思」这类问题先查它，"
                "不要凭印象回答。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索关键词，如「-205006」「statusLast 毫秒」"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_device_capabilities",
            "description": (
                "查询某台设备在米家云端 TCA 中支持的真实触发条件（含 key / sc_id / value / sub_props / 中文名）"
                "与可执行动作（含 sa_id / command / value），以及 MIoT Spec 属性摘要。"
                "创建米家 App 自动化，或使用无线开关/遥控器/温湿度/光照触发前，**必须先调此工具拿真实 key 与 value**，不要猜。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "did": {"type": "string", "description": "设备 did"},
                },
                "required": ["did"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_scene_logs",
            "description": (
                "查询米家 App 侧「智能日志」（真实接口 /app/scene/history）。"
                "排查米家云端自动化有没有触发、哪个动作报错（如 -205006 离线）时调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "only_fail": {"type": "boolean", "description": "是否只看失败记录，默认 false"},
                    "hours": {"type": "number", "description": "查询最近多少小时，默认 24"},
                    "query": {"type": "string", "description": "按场景名/设备名/错误码模糊筛选"},
                    "refresh": {"type": "boolean", "description": "是否先向米家云端拉一次最新日志，默认 false（本地无记录时可传 true）"},
                    "limit": {"type": "integer", "description": "返回条数上限，默认 30"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_automation",
            "description": (
                "把用户想要的自动化编译成方案，并做完整的静态校验（MIoT 属性、米家云端 TCA、节点格式与暗坑检查）。"
                "**同时支持中枢网关极客版（gateway_only）、米家 App 云端（mihome_only）、跨端桥接（dual_bridged）和自动选择（auto）。**"
                "只生成待确认卡片，不会直接写入网关或米家云端，等用户点确认才落库。"
                "用户说「帮我建一个中枢/米家自动化」时都用这个工具。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "自动化名称，简短中文（米家云端模式建议纯中文，不含空格与英文字母）"},
                    "preferred_placement": {
                        "type": "string",
                        "enum": ["auto", "gateway_only", "mihome_only", "dual_bridged"],
                        "description": (
                            "部署位置：auto=自动选择（默认）；gateway_only=仅中枢网关极客版（本地运行）；"
                            "mihome_only=仅米家 App 云端场景；dual_bridged=中枢与米家跨端桥接。"
                            "用户明确要求「建到米家 App」时传 mihome_only，要求「建到中枢网关」时传 gateway_only。"
                        ),
                    },
                    "triggers": {
                        "type": "array",
                        "description": (
                            "触发条件数组。每个元素："
                            "kind=device_prop 时给 did/siid/piid/operator/value/last_sec(持续秒数)，也可直接给 TCA 的 key；"
                            "kind=device_event 时给 did/key(如 event.xiaomi.remote.mcn002.2.1012)/value(如 sub_props 结构体，从 get_device_capabilities 抄)；"
                            "kind=schedule 时给 time_hhmm；kind=var_change 时给 scope/id/name；kind=geofence 时给 mode(home/away)"
                        ),
                        "items": {"type": "object"},
                    },
                    "conditions": {
                        "type": "array",
                        "description": "附加条件数组，kind=device_prop / var / time_range",
                        "items": {"type": "object"},
                    },
                    "actions": {
                        "type": "array",
                        "description": (
                            "执行动作数组。kind=device_prop 时给 did/siid/piid/value/delay_sec；"
                            "kind=var_set 时给 scope/id/name/value；kind=speaker_tts 时给 did/text；"
                            "kind=cloud_push 时给 text"
                        ),
                        "items": {"type": "object"},
                    },
                    "trigger_logic": {"type": "string", "enum": ["any", "all"], "description": "多触发是「任一」还是「全部」"},
                    "condition_logic": {"type": "string", "enum": ["all", "any"], "description": "多条件是「全部满足」还是「任一满足」"},
                },
                "required": ["name", "triggers", "actions"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "request_automation_toggle",
            "description": (
                "请求启用或停用一条**本工具托管**的自动化（名称带托管前缀的）。"
                "不会立即执行，只会生成一张待用户确认的卡片。"
                "非托管自动化会被拒绝——那是用户手建的，不能碰。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "automation_id": {"type": "string", "description": "自动化 id"},
                    "enable": {"type": "boolean", "description": "true=启用，false=停用"},
                    "reason": {"type": "string", "description": "为什么要改，写清楚，会记进审计日志"},
                },
                "required": ["automation_id", "enable", "reason"],
            },
        },
    },
]


# ---------------------------------------------------------------- 辅助
# ---------------------------------------------------------------- 待确认动作的一次性令牌
# 安全要点：`/api/chat/pending/confirm` 绝不能采信前端回传的整包 action ——
# 否则任何人（或 DevTools 里改一下）都能提交一份自己编的 plan，直接落库。
# 做法：生成 pending 时把「动作 + 内容摘要」登记到服务端，发一个随机 token 给前端；
# 确认时凭 token 取回**服务端保存的那份**，前端传来的内容只用来比对摘要。
import hashlib
import hmac
import secrets
import threading

_PENDING: dict[str, dict[str, Any]] = {}
_PENDING_LOCK = threading.Lock()
_PENDING_TTL = 30 * 60.0  # 30 分钟，够用户看完再点


def _digest(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def issue_pending(action: dict[str, Any]) -> dict[str, Any]:
    """登记一个待确认动作，返回带 token 的副本给前端。"""
    token = secrets.token_urlsafe(24)
    now = time.time()
    with _PENDING_LOCK:
        # 顺手清过期
        for k in [k for k, v in _PENDING.items() if now - v["at"] > _PENDING_TTL]:
            _PENDING.pop(k, None)
        _PENDING[token] = {"action": action, "at": now, "digest": _digest(action)}
    return {**action, "confirm_token": token}


def take_pending(token: str, claimed_action: dict[str, Any] | None = None) -> dict[str, Any]:
    """凭 token 取回服务端保存的动作（一次性）。

    若调用方也传了 action，会比对摘要：对不上说明前端被改过，直接拒绝。
    """
    token = str(token or "").strip()
    if not token:
        raise ValueError("缺少确认令牌，请重新生成方案")
    now = time.time()
    with _PENDING_LOCK:
        rec = _PENDING.get(token)
        if not rec:
            raise ValueError("这个待确认方案已失效（可能已经执行过，或超过 30 分钟）。请重新生成。")
        if now - rec["at"] > _PENDING_TTL:
            _PENDING.pop(token, None)
            raise ValueError("这个待确认方案已过期（超过 30 分钟）。请重新生成。")
        if claimed_action is not None:
            # ⚠️ 必须剔除 confirm_token 再算摘要。
            #
            # `issue_pending` 是对**不含 token** 的原始 action 算的摘要，
            # 然后返回 `{**action, "confirm_token": token}` 给前端。
            # 前端点「确认执行」时把这张卡片原样回传 → 带了 confirm_token
            # → 摘要必然不等 → 100% 报「提交的方案内容与生成时不一致」。
            # （实测：聊天里点确认永远失败，用户只能重新生成，然后再次失败。）
            claimed_wo_token = {
                k: v for k, v in claimed_action.items() if k != "confirm_token"
            }
            if _digest(claimed_wo_token) != rec["digest"]:
                raise ValueError("提交的方案内容与生成时不一致，已拒绝执行。请重新生成方案。")
        _PENDING.pop(token, None)  # 一次性
        return rec["action"]


def _ok(**kw: Any) -> dict[str, Any]:
    return {"ok": True, **kw}


def _err(msg: str) -> dict[str, Any]:
    return {"ok": False, "error": msg}


def _need_gateway() -> dict[str, Any] | None:
    if not gw_manager().status()["connected"]:
        return _err("中枢网关还没连上。请先到「设备与网关」页连接中枢，再让我查这些。")
    return None


def _clip(obj: Any, limit: int = 3500) -> str:
    """工具结果序列化成字符串，超长就截断并说明（防止把上下文顶爆导致上游吐空流）。"""
    s = json.dumps(obj, ensure_ascii=False)
    if len(s) <= limit:
        return s
    return s[:limit] + f"…（已截断，原始 {len(s)} 字符）"


async def _logs(force: bool = False) -> list[str]:
    """带 TTL 缓存的日志抓取。"""
    now = time.time()
    if not force and now - _LOG_CACHE["at"] < _LOG_TTL and _LOG_CACHE["lines"]:
        return _LOG_CACHE["lines"]
    err = _need_gateway()
    if err:
        return []
    lines = await gw_manager().get_logs(pages=1)
    _LOG_CACHE["at"] = time.time()
    _LOG_CACHE["lines"] = lines
    return lines


def _profile() -> dict[str, Any]:
    return store.get_home_profile() or {}


def _find_automation(automation_id: str) -> dict[str, Any] | None:
    gid = str(automation_id or "").strip()
    if not gid:
        return None
    for item in store.list_managed_automations():
        if item["id"] == gid or item.get("gateway_gid") == gid:
            return {"source": "managed", "item": item, "gid": item.get("gateway_gid") or gid, "name": item["name"]}
    return {"source": "gateway", "item": None, "gid": gid, "name": gid}


# ---------------------------------------------------------------- 各工具实现
async def t_get_home_overview(args: dict[str, Any]) -> dict[str, Any]:
    prof = _profile()
    out: dict[str, Any] = {
        "home_name": prof.get("home_name", "未扫描"),
        "scanned": bool(prof),
        "device_count": prof.get("device_count", 0),
        "room_count": prof.get("room_count", 0),
        "hubs": [{"name": h.get("name"), "did": h.get("did"), "online": h.get("online")} for h in prof.get("hubs") or []],
        "gateway_connected": gw_manager().status()["connected"],
    }
    if out["gateway_connected"]:
        try:
            graphs = await gw_manager().get_graph_list()
            out["gateway_automation_count"] = len(graphs)
        except Exception as exc:  # noqa: BLE001
            out["gateway_automation_count"] = f"读取失败：{exc}"
    try:
        from . import xiaomi_cloud
        if xiaomi_cloud.logged_in():
            home_id = str((config.load().get("gateway") or {}).get("home_id") or "")
            if home_id:
                scenes = await __import__("asyncio").to_thread(xiaomi_cloud.scene_list, home_id)
                out["cloud_scene_count"] = len(scenes)
    except Exception:  # noqa: BLE001
        pass
    return _ok(**out)


async def t_list_devices(args: dict[str, Any]) -> dict[str, Any]:
    prof = _profile()
    if not prof:
        return _err("还没扫描过家庭设备。请先到「设备与网关」页点「扫描全屋设备」。")
    room = str(args.get("room") or "").strip()
    kw = str(args.get("keyword") or "").strip().lower()
    devs = prof.get("devices") or []
    hit = []
    for d in devs:
        if room and room not in str(d.get("room_name") or ""):
            continue
        if kw and kw not in f"{d.get('name','')} {d.get('model','')}".lower():
            continue
        hit.append({
            "did": d.get("did"),
            "name": d.get("name"),
            "room": d.get("room_name"),
            "role": d.get("role"),
            "online": d.get("online"),
            "push_available": d.get("pushAvailable") if "pushAvailable" in d else d.get("push_available"),
            "where": "中枢+云端" if (d.get("in_gateway") and d.get("in_cloud")) else ("中枢" if d.get("in_gateway") else "仅云端"),
        })
    return _ok(count=len(hit), devices=hit[:60])


async def t_get_consumables(args: dict[str, Any]) -> dict[str, Any]:
    """查询全屋电池电量与滤芯等耗材状态（米家云 standard_consumable_items，只读）。"""
    from . import xiaomi_cloud
    if not xiaomi_cloud.logged_in():
        return _err("查询电池电量与耗材需要米家账号登录。请先到「设备与网关」页扫码登录米家。")
    try:
        raw = await asyncio.to_thread(xiaomi_cloud.consumables)
    except Exception as exc:  # noqa: BLE001
        return _err(f"查询米家耗材/电量失败：{exc}")
    prof = _profile() or {}
    dev_map = {str(d.get("did") or ""): d for d in (prof.get("devices") or []) if isinstance(d, dict)}
    th = max(1, min(int(args.get("threshold") or 20), 100))
    low_only = bool(args.get("low_only"))
    items: list[dict[str, Any]] = []
    for it in raw:
        did = str(it.get("did") or "")
        d = dev_map.get(did) or {}
        items.append({
            "did": did,
            "name": it.get("name") or d.get("name") or did,
            "room": d.get("room_name") or "",
            "description": it.get("description") or "",
            "consumable_type": it.get("consumable_type") or "",
            "percent": it.get("percent"),
        })
    low_items = [x for x in items if x["percent"] is not None and x["percent"] <= th]
    shown = low_items if low_only else items
    return _ok(
        total=len(items),
        threshold=th,
        low_count=len(low_items),
        low_items=low_items,
        items=shown[:100],
        truncated=len(shown) > 100,
    )


async def t_get_device_state(args: dict[str, Any]) -> dict[str, Any]:
    """查设备当前属性值。

    ⚠️ 重要事实（真机逐个 RPC 探测过）：**中枢网关没有「读设备属性」的 RPC**。
    getProp / getDeviceProp / deviceGet / getPropList 全部返回
    `{"code":-32603,"message":"cannot read property 'func' of undefined"}`。
    网关侧读值只能靠「在自动化里放 deviceGet 节点」，那是异步的，不适合问答场景。
    所以这里走**米家云端**（api.io.mi.com 的 miotspec/prop/get），
    这也和 knowledge/core/02-api.md 里「设备清单不含实时值」的结论一致。
    """
    prof = _profile()
    ref = str(args.get("device") or "").strip()
    dev = hp_mod.find_device(prof, ref) if prof else None
    if not dev:
        return _err(f"找不到设备「{ref}」。先用 list_devices 查一下确切名称或 did。")

    from . import xiaomi_cloud
    if not xiaomi_cloud.logged_in():
        return _err(
            "读取设备实时状态需要米家账号登录（网关本身不提供读属性接口）。"
            "请先到「设备与网关」页扫码登录米家。"
        )

    urn = str(dev.get("urn") or "")
    items = _guess_props(dev, urn)
    if not items:
        return _err(f"不知道该读「{dev.get('name')}」的哪些属性（缺少 MIoT Spec）。")

    try:
        res = await asyncio.to_thread(xiaomi_cloud.prop_get, str(dev["did"]), items[:8])
    except Exception as exc:  # noqa: BLE001
        return _err(f"从米家云端读取「{dev.get('name')}」失败：{exc}")

    readings: list[dict[str, Any]] = []
    now_ms = int(time.time() * 1000)
    for r in res or []:
        siid, piid = r.get("siid"), r.get("piid")
        val = r.get("value")
        # 米家云端返回的 updateTime 是「这个值最后一次变化的时间」。
        # 设备离线时拿到的是**最后已知值**，不带上时间的话 AI 会把三天前的
        # 缓存当成「现在正开着」，结论就反了。
        ut = r.get("updateTime") or r.get("update_time")
        age_txt = ""
        stale = False
        try:
            if ut:
                ut = float(ut)
                # 米家的 updateTime 是**秒**（10 位，实测 1795846527）。
                # 大于 1e11 才当毫秒（JS 习惯），否则会算出「49 万小时前」。
                ut_ms = ut * 1000.0 if ut < 1e11 else ut
                age_min = max(0, int((int(time.time() * 1000) - ut_ms) / 60000))
                stale = age_min >= 60
                if age_min < 1:
                    age_txt = "刚刚更新"
                elif age_min < 120:
                    age_txt = f"{age_min} 分钟前更新"
                elif age_min < 2880:
                    age_txt = f"{age_min // 60} 小时前更新"
                else:
                    age_txt = f"{age_min // 1440} 天前更新"
        except (TypeError, ValueError):
            pass
        readings.append({
            "siid_piid": f"{siid}.{piid}",
            "property": spec.prop_name(urn, siid, piid) or "",
            "value": val,
            "value_text": spec.value_name(urn, siid, piid, val) or "",
            "updated": age_txt,
            "stale": stale,
        })
    if not readings:
        return _err(
            f"米家云端没有返回「{dev.get('name')}」的属性值（可能设备离线，或该型号不支持这些属性）。"
        )
    result = _ok(
        device={"did": dev.get("did"), "name": dev.get("name"), "room": dev.get("room_name"), "model": dev.get("model")},
        readings=readings,
        source="米家云端（网关不提供读属性接口）",
    )
    if any(x.get("stale") for x in readings):
        result["warning"] = (
            "有一项以上的值是较久以前上报的（设备可能离线），"
            "请把它当作「最后已知状态」而不是「现在的状态」，并在回答里说明。"
        )
    return result


def _guess_props(dev: dict[str, Any], urn: str) -> list[dict[str, Any]]:
    """按角色猜要读哪些属性。有 Spec 就用 Spec，没有就按角色常见值。"""
    hints = dev.get("spec_hints") or {}
    out: list[dict[str, Any]] = []
    for k, siid_k, piid_k in (
        ("power", "power_siid", "power_piid"),
        ("presence", "presence_siid", "presence_piid"),
        ("contact", "contact_siid", "contact_piid"),
        ("lux", "lux_siid", "lux_piid"),
        ("pos", "pos_siid", "pos_piid"),
    ):
        if hints.get(siid_k) and hints.get(piid_k):
            out.append({"siid": int(hints[siid_k]), "piid": int(hints[piid_k]), "label": k})
    if out:
        return out
    role = str(dev.get("role") or "")
    if role in ("light", "plug", "wall_switch"):
        return [{"siid": 2, "piid": 1, "label": "开关"}]
    if role == "presence":
        return [{"siid": 2, "piid": 1, "label": "有人"}]
    if role == "contact":
        return [{"siid": 2, "piid": 1, "label": "门窗"}]
    if role == "illuminance":
        return [{"siid": 2, "piid": 1, "label": "光照"}]
    # 兜底：拿 spec 里 siid=2 的前几个可读属性
    d = spec.get(urn, allow_network=False)
    svc = (d.get("services") or {}).get("2") or {}
    props = svc.get("props") or {}
    for pid in list(props)[:4]:
        out.append({"siid": 2, "piid": int(pid), "label": props[pid]})
    return out


async def t_list_automations(args: dict[str, Any]) -> dict[str, Any]:
    kw = str(args.get("keyword") or "").strip().lower()
    prefix = str(config.load().get("managed_prefix") or "[AP]")
    managed = {m.get("gateway_gid"): m for m in store.list_managed_automations() if m.get("gateway_gid")}
    out: list[dict[str, Any]] = []
    err = _need_gateway()
    if err:
        return err
    try:
        graphs = await gw_manager().get_graph_list()
    except Exception as exc:  # noqa: BLE001
        return _err(f"读取自动化列表失败：{exc}")
    for g in graphs:
        gid = str(g.get("id") or "")
        name = str((g.get("userData") or {}).get("name") or gid)
        if kw and kw not in name.lower():
            continue
        out.append({
            "id": gid,
            "name": name,
            "enabled": bool(g.get("enable", False)),
            "managed": bool(prefix and name.startswith(prefix)),
            "managed_id": (managed.get(gid) or {}).get("id", ""),
        })
    return _ok(count=len(out), automations=out[:80])


async def t_get_automation_detail(args: dict[str, Any]) -> dict[str, Any]:
    err = _need_gateway()
    if err:
        return err
    gid = str(args.get("automation_id") or "").strip()
    if not gid:
        return _err("需要 automation_id。先用 list_automations 查到 id。")
    from . import inspector
    try:
        graph = await gw_manager().get_graph(gid)
        graphs = await gw_manager().get_graph_list()
        cfg = next((x for x in graphs if str(x.get("id")) == gid), None)
        if not cfg:
            return _err(f"网关里找不到 id={gid} 的自动化。")
        prof = _profile()
        dev_map = {str(d["did"]): d for d in (prof.get("devices") or [])}
        try:
            var_list = await gw_manager().get_vars()
        except Exception:  # noqa: BLE001
            var_list = []
        parsed = inspector.parse_gateway_graph(graph, cfg, dev_map, var_list)
    except Exception as exc:  # noqa: BLE001
        return _err(f"读取自动化 {gid} 失败：{exc}")
    if str(args.get("format") or "full").lower() == "text":
        focus_arg = args.get("focus")
        focus_list = [str(x) for x in focus_arg] if isinstance(focus_arg, list) else None
        depth_val = int(args.get("depth") or 1)
        return _ok(
            id=parsed["id"],
            name=parsed["name"],
            enabled=parsed["enable"],
            node_count=parsed["node_count"],
            format="text",
            text=inspector.graph_to_compact_text(graph.get("nodes") or [], focus=focus_list, depth=depth_val),
        )
    return _ok(
        id=parsed["id"], name=parsed["name"], enabled=parsed["enable"], node_count=parsed["node_count"],
        triggers=[c["summary"] for c in parsed["triggers"]],
        conditions=[c["summary"] for c in parsed["conditions"]],
        actions=[c["summary"] for c in parsed["actions"]],
        used_variables=parsed["used_vars"],
    )


async def t_diagnose_automation(args: dict[str, Any]) -> dict[str, Any]:
    """把日志按节点聚合成「跑没跑、断在哪」。这是排错的核心工具。"""
    err = _need_gateway()
    if err:
        return err
    gid_filter = str(args.get("automation_id") or "").strip()
    lines = await _logs()
    if not lines:
        return _err("没拿到网关日志（可能网关刚连上还没有日志）。")

    rows = [r for r in (evolution.parse_log_row(x) for x in lines) if r]
    now = time.time()
    try:
        hours = max(0.1, min(float(args.get("hours") or 24), 168.0))
    except (TypeError, ValueError):
        hours = 24.0
    rows = [r for r in rows if r["ts"] >= now - hours * 3600]

    # 拿全库图做「节点 id -> 中文含义」映射
    graphs: dict[str, dict[str, Any]] = {}
    try:
        for g in await gw_manager().get_graph_list():
            gid = str(g.get("id") or "")
            if gid_filter and gid != gid_filter:
                continue
            graphs[gid] = {"name": str((g.get("userData") or {}).get("name") or gid), "enable": bool(g.get("enable"))}
    except Exception as exc:  # noqa: BLE001
        return _err(f"读取自动化列表失败：{exc}")

    # ⚠️ 画像提到循环外。原来每轮都 `_profile()`，而它要反序列化 185 台设备的
    # 大 JSON（实测 1.07ms/次）—— 30 条自动化就白花 30ms，纯浪费。
    prof = _profile()
    # 日志行按 gid 预分组，避免 O(自动化数 × 日志行数) 的重复扫描
    rows_by_gid: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        rows_by_gid.setdefault(r["gid"], []).append(r)

    report: list[dict[str, Any]] = []
    # 只对「日志最多的前 12 条」拉图结构：诊断目的是找问题，不是给每条都做全量解剖。
    # 每条 get_graph 都是一次网关 RPC，30 条串起来能把界面卡住好几秒。
    by_activity = sorted(graphs.keys(), key=lambda g: -len(rows_by_gid.get(g, [])))
    detail_budget = set(by_activity[:12])
    for gid, meta in graphs.items():
        g_rows = rows_by_gid.get(gid, [])
        if not g_rows and not gid_filter:
            continue
        per_node: dict[str, int] = {}
        errs: list[str] = []
        for r in g_rows:
            if r["src_id"]:
                per_node[r["src_id"]] = per_node.get(r["src_id"], 0) + 1
            if r["is_error"]:
                errs.append(f"{r['detail']}")
            for code in ("-205006", "-10001", "-10006", "-205004"):
                if code in r["value"]:
                    errs.append(f"{code} @ {r['detail'][:60]}")
        item: dict[str, Any] = {
            "id": gid,
            "name": meta["name"],
            "enabled": meta["enable"],
            "log_rows": len(g_rows),
            "nodes_hit": per_node,
            "errors": errs[:8],
            "verdict": _verdict(g_rows, per_node, errs),
        }
        # 用图结构把「哪个节点没被走到」翻成中文。
        # 只对日志最活跃的前 12 条做 —— 每条 get_graph 都是一次网关 RPC，
        # 对全部自动化都拉一遍会把界面卡住好几秒，而诊断价值集中在出问题的那几条。
        if gid in detail_budget:
            try:
                full = await gw_manager().get_graph(gid)
                missing = []
                for n in full.get("nodes") or []:
                    nid = str(n.get("id") or "")
                    if nid and nid not in per_node and str(n.get("type")) in (
                        "deviceOutput", "varSetNumber", "varSetString", "condition", "delay"
                    ):
                        lbl = _node_label(n, prof)   # prof 已提到循环外
                        missing.append(lbl)
                if missing:
                    item["never_reached"] = missing[:8]
            except Exception:  # noqa: BLE001
                pass
        report.append(item)

    report.sort(key=lambda x: (x["log_rows"] == 0, -x["log_rows"]))
    return _ok(
        log_line_count=len(lines),
        window="网关日志当前页（约最近数小时～一天，取决于触发频次）",
        automations=report[:12],
        hint="log_rows=0 表示这条自动化在这段日志里完全没动过；nodes_hit 是每个节点被走到的次数；"
             "never_reached 是「结构上存在但日志里从没走到的执行节点」，通常就是断点。",
    )


def _verdict(g_rows: list[dict[str, Any]], per_node: dict[str, int], errs: list[str]) -> str:
    if not g_rows:
        return "这段时间完全没有执行痕迹——先确认它是不是被停用了，或者触发条件根本没满足。"
    if any("-205006" in e for e in errs):
        return "有下发超时(-205006)：命令发出去了但设备没收到，通常是设备离线或网关到设备这段不稳。"
    if any("-10006" in e for e in errs):
        return "有网关 API 超时(-10006)：多半是多个定时任务撞在同一秒，错开时间即可。"
    if errs:
        return "执行过程中有报错，详见 errors。"
    if len(per_node) <= 1:
        return "只有触发节点动过、后面没有执行痕迹——大概率卡在条件判断（条件恒假）。"
    return "链路走通了，没有报错。"


def _node_label(n: dict[str, Any], prof: dict[str, Any]) -> str:
    t = str(n.get("type") or "")
    props = n.get("props") or {}
    did = str(props.get("did") or "")
    dev = next((d for d in (prof.get("devices") or []) if str(d.get("did")) == did), None)
    name = (dev or {}).get("name") or did
    if t in ("deviceOutput", "deviceGet"):
        val = props.get("value")
        vtxt = ("开启" if val else "关闭") if isinstance(val, bool) else str(val)
        return f"{name} {'下发' + vtxt if t == 'deviceOutput' else '回查'}"
    if t in ("varSetNumber", "varSetString"):
        return f"写变量 {props.get('id')}"
    if t == "condition":
        return "条件闸门"
    if t == "delay":
        return f"延时 {round(float(props.get('timeout') or 0)/1000)}s"
    return t or "未知节点"


async def t_list_variables(args: dict[str, Any]) -> dict[str, Any]:
    err = _need_gateway()
    if err:
        return err
    try:
        vs = await gw_manager().get_vars()
    except Exception as exc:  # noqa: BLE001
        return _err(f"读取变量失败：{exc}")
    return _ok(
        count=len(vs),
        variables=[{"id": v["id"], "name": v["name"], "scope": v["scope"], "type": v["type"], "value": v["value"]} for v in vs[:40]],
    )


async def t_search_knowledge(args: dict[str, Any]) -> dict[str, Any]:
    q = str(args.get("query") or "").strip()
    if not q:
        return _err("需要检索关键词。")
    hits = _search_core(q)
    if not hits:
        return _ok(hits=[], hint="知识库里没找到相关条目。可以基于已有数据分析，但不要编造协议细节。")
    return _ok(hits=hits)


def _search_core(query: str) -> list[dict[str, str]]:
    """在 knowledge/core/*.md 里做轻量检索：按关键词命中密度取最相关的小节。"""
    from pathlib import Path
    d = config.knowledge_dir() / "core"
    if not d.exists():
        return []
    terms = [t for t in re.split(r"[\s,，。;；:：/]+", query.lower()) if len(t) >= 2]
    if not terms:
        return []
    scored: list[tuple[int, str, str]] = []
    for p in sorted(d.glob("*.md")):
        try:
            text = p.read_text(encoding="utf-8")
        except OSError:
            continue
        # 按二级标题切小节，选中命中最多的小节（整篇塞进去会顶爆上下文）
        sections = re.split(r"\n(?=##+ )", text)
        title = p.stem
        for sec in sections:
            low = sec.lower()
            score = sum(low.count(t) for t in terms)
            if score:
                scored.append((score, title, sec.strip()[:1200]))
    scored.sort(key=lambda x: -x[0])
    return [{"doc": t, "excerpt": s} for _, t, s in scored[:3]]


async def t_get_device_capabilities(args: dict[str, Any]) -> dict[str, Any]:
    from . import mihome_scene_ids

    did = str(args.get("did") or "").strip()
    if not did:
        return _err("需要设备 did。")
    prof = _profile()
    dev = next((d for d in (prof.get("devices") or []) if str(d.get("did")) == did), None)
    if not dev:
        return _err(f"在当前家庭画像中找不到设备 did={did}。")
    model = str(dev.get("model") or "")
    tca = await asyncio.to_thread(mihome_scene_ids.describe_model_tca, model)
    return _ok(
        did=did,
        name=dev.get("name"),
        room=dev.get("room_name"),
        model=model,
        urn=dev.get("urn") or "",
        online=bool(dev.get("online")),
        in_gateway=bool(dev.get("in_gateway")),
        in_cloud=bool(dev.get("in_cloud")),
        mihome_tca=tca,
    )


async def t_get_scene_logs(args: dict[str, Any]) -> dict[str, Any]:
    from . import scenelog

    only_fail = bool(args.get("only_fail", False))
    hours = max(0.5, min(float(args.get("hours") or 24), 24 * 30))
    q = str(args.get("query") or "").strip()
    refresh = bool(args.get("refresh", False))
    limit = max(1, min(int(args.get("limit") or 30), 100))

    fetched = None
    if refresh:
        fetched = await scenelog.fetch(limit=200)
    since = time.time() - hours * 3600
    items = await asyncio.to_thread(scenelog.query, limit=limit, only_fail=only_fail, since=since, q=q)
    if not items and not refresh:
        st0 = await asyncio.to_thread(scenelog.stats, hours=hours)
        if st0.get("last_fetch_at", 0) == 0:
            fetched = await scenelog.fetch(limit=200)
            items = await asyncio.to_thread(scenelog.query, limit=limit, only_fail=only_fail, since=since, q=q)
    st = await asyncio.to_thread(scenelog.stats, hours=hours)
    return _ok(stats=st, count=len(items), items=items[:limit], fetched=fetched)


async def t_propose_automation(args: dict[str, Any]) -> dict[str, Any]:
    """只编译 + 校验，返回待确认卡片。绝不写入。"""
    from . import compiler, planner, validator
    from .blueprint import AutomationSpec
    prof = _profile()
    if not prof:
        return _err("还没扫描过家庭设备，无法编译。请先扫描。")
    preferred = str(args.get("preferred_placement") or "auto").strip()
    if preferred == "hybrid":
        preferred = "dual_bridged"
    if preferred not in ("auto", "gateway_only", "mihome_only", "dual_bridged"):
        preferred = "auto"
    raw = {
        "name": str(args.get("name") or "聊天创建的自动化"),
        "triggers": args.get("triggers") or [],
        "conditions": args.get("conditions") or [],
        "actions": args.get("actions") or [],
        "trigger_logic": str(args.get("trigger_logic") or "any"),
        "condition_logic": str(args.get("condition_logic") or "all"),
        "preferred_placement": preferred,
        "home_id": str(prof.get("home_id") or ""),
    }
    empty = []
    if not raw["triggers"]:
        empty.append("触发条件(triggers)")
    if not raw["actions"]:
        empty.append("执行动作(actions)")
    if empty:
        return _err("还缺少：" + "、".join(empty) + "。请补齐后再生成。")
    try:
        plan = compiler.compile_spec(AutomationSpec.from_dict(raw), prof)
        val = validator.validate_plan(plan, prof)
    except Exception as exc:  # noqa: BLE001
        return _err(f"编译失败：{exc}")
    if not val["ok"]:
        return _err("校验没通过，需要你改一下再试：" + "；".join(val["errors"][:5]))

    hs = plan.get("human_summary") or {}
    return _ok(
        pending_action=issue_pending({
            "kind": "deploy_plan",
            "title": f"创建自动化「{plan['name']}」",
            "placement": plan["placement"],
            "placement_label": hs.get("placement_label"),
            "trigger": hs.get("trigger"),
            "condition": hs.get("condition"),
            "action": hs.get("action"),
            "warnings": val.get("warnings") or [],
            "plan": plan,
        }),
        summary=hs,
    )


async def t_request_automation_toggle(args: dict[str, Any]) -> dict[str, Any]:
    gid = str(args.get("automation_id") or "").strip()
    enable = bool(args.get("enable"))
    reason = str(args.get("reason") or "").strip()
    if not gid:
        return _err("需要 automation_id。")
    if not reason:
        return _err("请说明为什么要改（会记进审计日志）。")

    # 安全护栏：只允许动本工具托管的（或明确有 managed 记录）
    found = _find_automation(gid)
    managed_item = (found or {}).get("item")
    if not managed_item:
        return _err(
            "这条自动化不是本工具托管的（没有台账记录），为安全起见我不会去改它。"
            "如果确实要动，请到「自动化」页手动操作。"
        )
    return _ok(
        pending_action=issue_pending({
            "kind": "toggle",
            "managed_id": managed_item["id"],
            "gateway_gid": managed_item.get("gateway_gid"),
            "title": f"{'启用' if enable else '停用'}「{managed_item['name']}」",
            "enable": enable,
            "reason": reason,
        })
    )


# ---------------------------------------------------------------- 分发
_HANDLERS = {
    "get_home_overview": t_get_home_overview,
    "list_devices": t_list_devices,
    "get_consumables": t_get_consumables,
    "get_device_state": t_get_device_state,
    "get_device_capabilities": t_get_device_capabilities,
    "get_scene_logs": t_get_scene_logs,
    "list_automations": t_list_automations,
    "get_automation_detail": t_get_automation_detail,
    "diagnose_automation": t_diagnose_automation,
    "list_variables": t_list_variables,
    "search_knowledge": t_search_knowledge,
    "propose_automation": t_propose_automation,
    "request_automation_toggle": t_request_automation_toggle,
}


async def run_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """执行一个工具。永远返回 dict，绝不抛异常打断整轮对话。"""
    fn = _HANDLERS.get(name)
    if not fn:
        return _err(f"没有这个工具：{name}")
    try:
        return await fn(args if isinstance(args, dict) else {})
    except Exception as exc:  # noqa: BLE001
        log.exception("工具 %s 执行异常", name)
        return _err(f"{name} 执行出错（{type(exc).__name__}）：{exc}")


def invalidate_log_cache() -> None:
    _LOG_CACHE["at"] = 0.0
    _LOG_CACHE["lines"] = []
