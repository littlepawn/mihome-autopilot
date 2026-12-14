"""扫码登录后自动接管中枢网关（自动取 6 位码 + 连接 + 扫描）。

## 为什么要有这个模块

用户的真实诉求只有一句：**扫码登录完就该能用，别让我再点三次。**

但「自动取 6 位码」有个硬约束：这个码是**一次性**的，每次调用
`miIO.get_central_link_passcode` 都会让上一个码立即失效，而且这是云端接口，
高频调用有风控风险。所以自动接管不能简单地「每次需要就连一次」，必须：

1. **串行**：同一时刻只允许一个接管流程在跑（`_LOCK`）。
2. **节流**：同一个 hub 两次取码之间至少间隔 `MIN_INTERVAL`，除非拿到明确信号
   说明旧码确实废了（握手被网关拒绝）。
3. **退避**：连续失败时指数退避，绝不无限重试。重试次数上限内放弃，
   并把「需要人工介入」明确告诉用户。
4. **可解释**：每次不取码时都要说清「为什么没取」，否则用户只会看到
   「转圈但不动」，比报错还难受。

## 关键设计：复用而不是重取

`xiaomi_cloud.fetch_passcode` 本身有 60 秒窗口和 `_LAST_PASSCODE` 复用。
本模块在它之上再加一层「流程级」状态：记住**上次自动接管用的码是什么时候取的**，
窗口内直接复用同一个码重试握手 —— 因为「码是对的，只是 TCP 被掐了」这种情况
非常常见（网关对空闲连接约 60 秒就发 FIN），此时重取码纯属浪费且有害。

只有确认「码被网关拒绝」（`PasscodeRejected`）时，才允许打破节流立即重取。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from . import config, xiaomi_cloud
from .central_link.client import PasscodeRejected
from .gateway import manager as gw_manager

log = logging.getLogger("autopilot.link")

# 同一个 hub 两次「取码」之间的最小间隔（秒）。
# 60 秒是实测安全值：官方 App 刷新登录码的节奏也在这个量级。
MIN_INTERVAL = 60.0

# 自动接管的连续失败上限。超过就停手，让用户自己决定 ——
# 无限重试既打接口又让用户以为「系统在努力」，其实是空转。
MAX_ATTEMPTS = 3

# 退避基数：第 n 次失败后等 BASE * 2^(n-1) 秒
BACKOFF_BASE = 5.0
BACKOFF_CAP = 45.0

_LOCK = asyncio.Lock()

# 流程级状态：只记录「我们自动取码」这件事，不保存码本身
# （码只在 fetch_passcode 内部和调用栈里流转，绝不落盘、绝不进日志）
_STATE: dict[str, Any] = {
    "hub_did": "",
    "last_fetch_at": 0.0,   # time.monotonic()
    "failures": 0,
    "last_error": "",
    "running": False,
}


def status() -> dict[str, Any]:
    """给前端看的自动接管状态。**绝不包含码本身。**"""
    now = time.monotonic()
    last = float(_STATE.get("last_fetch_at") or 0.0)
    return {
        "hub_did": _STATE.get("hub_did") or "",
        "running": bool(_STATE.get("running")),
        "failures": int(_STATE.get("failures") or 0),
        "last_error": _STATE.get("last_error") or "",
        "seconds_since_fetch": round(now - last, 1) if last else None,
        "cooldown_left": max(0.0, round(MIN_INTERVAL - (now - last), 1)) if last else 0.0,
    }


def _reset_for(hub_did: str) -> None:
    if _STATE.get("hub_did") != hub_did:
        _STATE.update({
            "hub_did": hub_did, "last_fetch_at": 0.0, "failures": 0, "last_error": "",
        })


async def auto_connect(
    *, reason: str = "login", force: bool = False
) -> dict[str, Any]:
    """扫码成功（或用户显式要求）后自动接管中枢网关。

    返回结构固定为 `{ok, connected, skipped, message, ...}`，
    **永远不抛异常** —— 它的调用点在扫码成功回调里，那里抛异常会把
    「登录成功」这个好消息一起吞掉。

    Args:
        reason: 触发原因，写进日志和返回值，便于事后追溯。
        force: 用户手动点「连接」时为 True —— 表示这是明确的用户意图，
            可以打破节流窗口。
    """
    cfg = config.load()
    gw_cfg = cfg.get("gateway") or {}

    # 用户明确关掉了自动连接：尊重它，但要说清「去哪开」
    if not force and not bool(gw_cfg.get("auto_connect", True)):
        return {
            "ok": False, "connected": False, "skipped": True,
            "message": "自动连接已关闭（设置里可打开）。请手动点「连接中枢网关」。",
        }

    if not xiaomi_cloud.logged_in():
        return {
            "ok": False, "connected": False, "skipped": True,
            "message": "米家账号未登录，无法自动连接中枢。",
        }

    # 已经在连着就别重复折腾
    st = gw_manager().status()
    if st.get("connected"):
        return {
            "ok": True, "connected": True, "skipped": True,
            "message": f"已连接中枢网关 {st.get('host')}",
            "gateway": st,
        }

    if _LOCK.locked():
        return {
            "ok": False, "connected": False, "skipped": True,
            "message": "自动接管正在进行中，请稍候。",
        }

    async with _LOCK:
        _STATE["running"] = True
        try:
            return await _do_connect(gw_cfg, reason=reason, force=force)
        finally:
            _STATE["running"] = False


async def _do_connect(gw_cfg: dict[str, Any], *, reason: str, force: bool) -> dict[str, Any]:
    hub_did = str(gw_cfg.get("hub_did") or "").strip()
    host = str(gw_cfg.get("host") or "").strip()
    port = int(gw_cfg.get("port") or 80)

    # 没配 hub 就自己找一个（扫码后第一次进来的正常路径）
    if not hub_did:
        try:
            hubs = await asyncio.to_thread(xiaomi_cloud.find_hubs)
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False, "connected": False,
                "message": f"查找中枢网关失败：{exc}",
            }
        if not hubs:
            return {
                "ok": False, "connected": False, "skipped": True,
                "message": "这个家里没有找到中枢网关。极客版自动化功能需要中枢网关，"
                           "其它功能（设备列表、云端场景）不受影响。",
            }
        # find_hubs 已按「真中枢优先 + 在线优先」排过序，取第一个
        hub = hubs[0]
        hub_did = str(hub.get("did") or "")
        host = host or str(hub.get("localip") or "").strip()
        log.info("自动选中中枢网关：%s (%s) @ %s", hub.get("name"), hub_did, host or "无局域网 IP")

    _reset_for(hub_did)

    if not host:
        return {
            "ok": False, "connected": False,
            "message": "识别到中枢网关，但云端没返回它的局域网 IP。"
                       "请确认手机/本机和网关在同一网段，或在页面上手动填写 IP。",
            "hub_did": hub_did,
        }

    # ---- 节流判断：这一层是为了不打爆取码接口 ----
    now = time.monotonic()
    since = now - float(_STATE.get("last_fetch_at") or 0.0)
    reusing = False
    if not force and _STATE.get("last_fetch_at") and since < MIN_INTERVAL:
        # 窗口内：不取新码，交给 gateway.connect 去复用上次的码
        reusing = True
        log.info(
            "节流生效：%.0f 秒前刚取过码，本次复用旧码重试握手（%s）", since, reason
        )

    if not force and int(_STATE.get("failures") or 0) >= MAX_ATTEMPTS:
        return {
            "ok": False, "connected": False,
            "message": f"自动连接已连续失败 {MAX_ATTEMPTS} 次，先停下来避免反复请求云端。"
                       "请到「设备与网关」页手动点「连接中枢网关」，"
                       "或稍后再试。",
            "hub_did": hub_did, "last_error": _STATE.get("last_error") or "",
        }
    if force:
        _STATE["failures"] = 0

    # ---- 真正连接 ----
    # force=True 时 fresh_passcode=True（用户明确要连，必须给新码）；
    # 否则交给 gateway.connect 按自己的规则取码/复用。
    try:
        if not reusing:
            _STATE["last_fetch_at"] = time.monotonic()
        res = await gw_manager().connect(
            hub_did=hub_did, host=host, port=port, fresh_passcode=bool(force),
        )
        _STATE["failures"] = 0
        _STATE["last_error"] = ""
        log.info("自动接管成功：%s @ %s:%s", hub_did, host, port)
        return {
            "ok": True, "connected": True, "reused_passcode": reusing,
            "message": f"已自动连接中枢网关 {host}:{port}",
            "gateway": res, "hub_did": hub_did,
        }
    except PasscodeRejected as exc:
        # 码被网关拒了 —— 这是唯一允许「立刻打破节流重取」的信号。
        _STATE["failures"] = int(_STATE.get("failures") or 0) + 1
        _STATE["last_error"] = str(exc)
        _STATE["last_fetch_at"] = 0.0   # 允许下一轮立刻取新码
        log.warning("自动接管被网关拒绝登录码（第 %s 次）：%s", _STATE["failures"], exc)
        return {
            "ok": False, "connected": False, "retryable": True,
            "message": "网关拒绝了自动获取的登录码。这通常是码已过期或已被使用 —— "
                       "稍后会自动重试一次；若仍失败，请到米家 App 里手动查看登录码。",
            "hub_did": hub_did,
        }
    except Exception as exc:  # noqa: BLE001
        _STATE["failures"] = int(_STATE.get("failures") or 0) + 1
        _STATE["last_error"] = f"{type(exc).__name__}: {exc}"
        log.warning("自动接管失败（第 %s 次）：%s", _STATE["failures"], exc)
        backoff = min(BACKOFF_CAP, BACKOFF_BASE * (2 ** max(0, int(_STATE["failures"]) - 1)))
        return {
            "ok": False, "connected": False, "retryable": True,
            "retry_after": backoff,
            "message": f"自动连接失败：{exc}。{int(backoff)} 秒后可重试。",
            "hub_did": hub_did,
        }


async def retry_later(*, reason: str = "retry") -> dict[str, Any]:
    """按退避策略再试一次。给「扫码后自动接管」的后台任务用。

    刻意做成独立函数而不是在 `auto_connect` 里循环：
    调用方（扫码回调）不该被阻塞几十秒，后台任务可以。
    """
    st = status()
    if int(st.get("failures") or 0) == 0:
        return await auto_connect(reason=reason)
    backoff = min(BACKOFF_CAP, BACKOFF_BASE * (2 ** max(0, int(st["failures"]) - 1)))
    log.info("自动接管退避 %.0f 秒后重试", backoff)
    await asyncio.sleep(backoff)
    return await auto_connect(reason=reason)
