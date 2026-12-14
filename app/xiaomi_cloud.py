"""小米米家云端客户端（扫码登录 + RC4-1024 签名 + 读写场景 + 安全护栏）。"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import struct
import threading
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from . import config, store

log = logging.getLogger("autopilot.cloud")

UA = "Android-7.1.1-1.0.0-ONEPLUS A3010-136-APP/xiaomi.smarthome APPV/62830"
API_BASE = "https://api.io.mi.com"
ACCOUNT_BASE = "https://account.xiaomi.com"
SCENE_PATH = "/app/appgateway/miot/appsceneservice/AppSceneService"
MIOTSPEC_GET = "/app/miotspec/prop/get"
KV_KEY = "xiaomi_cloud"

_WRITE_LOCK = threading.Lock()
_LAST_WRITE_AT = 0.0


class CloudError(Exception):
    pass


class CloudGuardError(CloudError):
    """触发安全护栏（例如试图修改非本项目托管的米家既有场景）。"""


# ---------------------------------------------------------------- 域名校验
_DEFAULT_ALLOW = (".xiaomi.com", ".mi.com")


def validate_qr_url(url: str) -> str:
    p = urlparse(str(url or "").strip())
    host = (p.hostname or "").lower()
    if p.scheme != "https" or not host:
        raise CloudError(f"非法 URL：{url}")
    if not any(host == d.lstrip(".") or host.endswith(d) for d in _DEFAULT_ALLOW):
        raise CloudError(f"拒绝访问非小米域名：{host}")
    return str(url)


# ---------------------------------------------------------------- RC4-1024 + 签名
def _rc4_stream(key: bytes, data: bytes) -> bytes:
    s = list(range(256))
    j = 0
    klen = len(key)
    for i in range(256):
        j = (j + s[i] + key[i % klen]) & 0xFF
        s[i], s[j] = s[j], s[i]
    i = j = 0
    for _ in range(1024):
        i = (i + 1) & 0xFF
        j = (j + s[i]) & 0xFF
        s[i], s[j] = s[j], s[i]
    out = bytearray(len(data))
    for k, b in enumerate(data):
        i = (i + 1) & 0xFF
        j = (j + s[i]) & 0xFF
        s[i], s[j] = s[j], s[i]
        out[k] = b ^ s[(s[i] + s[j]) & 0xFF]
    return bytes(out)


def _encrypt(key_b64: str, text: str) -> str:
    return base64.b64encode(_rc4_stream(base64.b64decode(key_b64), text.encode("utf-8"))).decode()


def _decrypt(key_b64: str, b64_text: str) -> str:
    return _rc4_stream(base64.b64decode(key_b64), base64.b64decode(b64_text)).decode("utf-8", errors="replace")


def _gen_nonce() -> str:
    r = secrets.token_bytes(8)
    mins = int(time.time() // 60)
    buf = bytearray()
    while True:
        b = mins & 0x7F
        mins >>= 7
        if mins:
            buf.append(b | 0x80)
        else:
            buf.append(b)
            break
    return base64.b64encode(r + bytes(buf)).decode()


def _signed_nonce(ssecurity: str, nonce: str) -> str:
    m = hashlib.sha256()
    m.update(base64.b64decode(ssecurity))
    m.update(base64.b64decode(nonce))
    return base64.b64encode(m.digest()).decode()


def _enc_signature(path: str, method: str, signed_nonce: str, params: dict[str, str]) -> str:
    parts = [method.upper(), path.replace("/app/", "/")]
    parts.extend(f"{k}={v}" for k, v in params.items())
    parts.append(signed_nonce)
    return base64.b64encode(hashlib.sha1("&".join(parts).encode()).digest()).decode()


# ---------------------------------------------------------------- 凭证存储
def load_cred() -> dict[str, Any]:
    raw = store.kv_get(KV_KEY) or ""
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {}


def save_cred(data: dict[str, Any]) -> None:
    store.kv_set(KV_KEY, json.dumps(data, ensure_ascii=False))


def clear_cred() -> None:
    store.kv_set(KV_KEY, "")


def logged_in() -> bool:
    c = load_cred()
    return bool(c.get("passToken") and c.get("userId"))


# ---------------------------------------------------------------- 扫码登录与续期
def qr_start() -> dict[str, Any]:
    try:
        r = httpx.get(
            f"{ACCOUNT_BASE}/longPolling/loginUrl",
            params={"_json": "true", "sid": "xiaomiio", "_locale": "zh_CN"},
            headers={"User-Agent": UA},
            timeout=20,
            follow_redirects=False,
        )
    except httpx.HTTPError as exc:
        raise CloudError(f"扫码入口请求失败：{exc}") from exc
    body = r.text.replace("&&&START&&&", "").strip()
    try:
        d = json.loads(body)
    except json.JSONDecodeError as exc:
        raise CloudError(f"扫码入口返回异常：{body[:200]}") from exc
    if d.get("code") != 0:
        raise CloudError(f"扫码入口失败：{d.get('description') or d}")
    return {"lp": d["lp"], "qr": d["qr"], "timeout": int(d.get("timeout") or 300)}


def qr_wait(lp: str, timeout: float = 300.0) -> dict[str, Any]:
    lp = validate_qr_url(lp)
    try:
        r = httpx.get(lp, headers={"User-Agent": UA}, timeout=timeout + 15, follow_redirects=False)
    except httpx.HTTPError as exc:
        raise CloudError(f"等待扫码超时或失败：{exc}") from exc
    body = r.text.replace("&&&START&&&", "").strip()
    try:
        d = json.loads(body)
    except json.JSONDecodeError as exc:
        raise CloudError(f"扫码回调异常：{body[:200]}") from exc
    if d.get("code") != 0:
        raise CloudError(f"扫码未完成：{d.get('description') or d}")
    cred: dict[str, Any] = {
        "userId": str(d.get("userId") or ""),
        "passToken": str(d.get("passToken") or ""),
        "ssecurity": str(d.get("ssecurity") or ""),
        "updatedAt": int(time.time()),
    }
    loc = str(d.get("location") or "")
    if loc:
        loc = validate_qr_url(loc)
        try:
            r2 = httpx.get(loc, headers={"User-Agent": UA}, timeout=20, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise CloudError(f"换取 serviceToken 失败：{exc}") from exc
        st = r2.cookies.get("serviceToken") or ""
        if st:
            cred["serviceToken"] = st
    save_cred(cred)
    return {"userId": cred["userId"], "hasServiceToken": bool(cred.get("serviceToken"))}


# 刷新凭证的互斥锁（见 refresh() 的说明）。
# 必须定义在 refresh 之前，因为它在这个模块被 import 时就要存在。
_REFRESH_LOCK = threading.Lock()
# 凭证「足够新鲜」的判定窗口：这期间排队进来的刷新请求直接复用，不重复登录
_REFRESH_FRESH_SECONDS = 60


def refresh() -> dict[str, Any]:
    """刷新 serviceToken。

    ⚠️ 必须互斥。Token 过期那一瞬间，多个接口会同时拿到 401、同时调到这里：
    - 并发登录容易被云端风控
    - 更糟的是互相覆盖 `ssecurity`：A 用旧 ssecurity 加密的请求发出去了，
      B 已经把新 ssecurity 写盘，A 的响应解不开 → 表现为随机「解密失败」

    加锁 + 双重检查：排队进来的第二个请求发现凭证已经被别人刷新过，直接复用。
    """
    with _REFRESH_LOCK:
        cred = load_cred()
        if not cred.get("passToken") or not cred.get("userId"):
            raise CloudError("尚未登录米家账号，请先扫码登录")
        # 双重检查：可能在我排队等锁期间，别的线程已经刷新过了
        _age = int(time.time()) - int(cred.get("updatedAt") or 0)
        if cred.get("serviceToken") and _age < _REFRESH_FRESH_SECONDS:
            return {"userId": cred["userId"], "refreshed": False, "reused": True}
        return _refresh_locked(cred)


def _refresh_locked(cred: dict[str, Any]) -> dict[str, Any]:
    """真正执行刷新的部分（调用方必须已持有 _REFRESH_LOCK）。"""
    cookies = {"userId": str(cred["userId"]), "passToken": str(cred["passToken"])}
    try:
        r = httpx.get(
            f"{ACCOUNT_BASE}/pass/serviceLogin",
            params={"_json": "true", "sid": "xiaomiio"},
            cookies=cookies,
            headers={"User-Agent": UA},
            timeout=20,
            follow_redirects=False,
        )
    except httpx.HTTPError as exc:
        raise CloudError(f"刷新凭证请求失败：{exc}") from exc
    body = r.text.replace("&&&START&&&", "").strip()
    try:
        d = json.loads(body)
    except json.JSONDecodeError as exc:
        raise CloudError(f"刷新凭证失败：{body[:200]}") from exc
    if d.get("code") != 0 or not d.get("location") or not d.get("ssecurity"):
        raise CloudError("米家登录凭证已失效，请重新扫码登录")
    loc = validate_qr_url(str(d["location"]))
    try:
        r2 = httpx.get(loc, headers={"User-Agent": UA}, timeout=20, follow_redirects=False)
    except httpx.HTTPError as exc:
        raise CloudError(f"换取 serviceToken 失败：{exc}") from exc
    st = r2.cookies.get("serviceToken") or ""
    if not st:
        raise CloudError("未能换取 serviceToken，请重新扫码")
    cred["ssecurity"] = str(d["ssecurity"])
    cred["serviceToken"] = st
    cred["updatedAt"] = int(time.time())
    save_cred(cred)
    return {"userId": cred["userId"], "refreshed": True}


# ---------------------------------------------------------------- 底层加密请求
def _ensure_cred() -> dict[str, Any]:
    cred = load_cred()
    if not cred.get("passToken") or not cred.get("userId"):
        raise CloudError("尚未登录米家账号，请先扫码登录")
    if not cred.get("serviceToken") or not cred.get("ssecurity"):
        refresh()
        cred = load_cred()
    return cred


def _api(path: str, payload: dict[str, Any], cred: dict[str, Any] | None = None, *, retry_auth: bool = True) -> dict[str, Any]:
    cred = cred or _ensure_cred()
    nonce = _gen_nonce()
    sn = _signed_nonce(cred["ssecurity"], nonce)
    raw_params = {"data": json.dumps(payload, separators=(",", ":"), ensure_ascii=False)}
    raw_params["rc4_hash__"] = _enc_signature(path, "POST", sn, raw_params)
    enc_params = {k: _encrypt(sn, v) for k, v in raw_params.items()}
    enc_params["signature"] = _enc_signature(path, "POST", sn, enc_params)
    enc_params["_nonce"] = nonce
    enc_params["ssecurity"] = cred["ssecurity"]

    headers = {
        "User-Agent": UA,
        "x-xiaomi-protocal-flag-cli": "PROTOCAL-HTTP2",
        "MIOT-ENCRYPT-ALGORITHM": "ENCRYPT-RC4",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    cookies = {
        "userId": str(cred["userId"]),
        "serviceToken": str(cred["serviceToken"]),
        "locale": "zh_CN",
        "timezone": "Asia/Shanghai",
    }
    try:
        r = httpx.post(f"{API_BASE}{path}", data=enc_params, headers=headers, cookies=cookies, timeout=25)
    except httpx.HTTPError as exc:
        raise CloudError(f"云端请求失败 {path}：{exc}") from exc

    if r.status_code == 401 and retry_auth:
        refresh()
        return _api(path, payload, load_cred(), retry_auth=False)

    plain = _decrypt(sn, r.text) if r.text and not r.text.strip().startswith("{") else r.text
    try:
        d = json.loads(plain)
    except json.JSONDecodeError as exc:
        raise CloudError(f"云端响应非 JSON（HTTP {r.status_code}）：{plain[:200]}") from exc
    if d.get("code") != 0:
        if d.get("code") in (4, -401) and retry_auth:
            refresh()
            return _api(path, payload, load_cred(), retry_auth=False)
        raise CloudError(f"云端返回错误 code={d.get('code')}: {d.get('message') or d}")
    return d


# ---------------------------------------------------------------- 读接口
def homes() -> list[dict[str, Any]]:
    try:
        d = _api(
            "/app/v2/homeroom/gethome_merged",
            {"fg": True, "fetch_share": True, "fetch_share_dev": True,
             "fetch_cariot": True, "limit": 300, "app_ver": 7, "plat_form": 0},
        )
        hl = ((d.get("result") or {}).get("homelist")) or []
        if hl:
            out: list[dict[str, Any]] = []
            for h in hl:
                if not h.get("id"):
                    continue
                rooms = h.get("roomlist") or []
                out.append({
                    "id": str(h.get("id") or ""),
                    "name": str(h.get("name") or ""),
                    "uid": int(h.get("uid") or 0),
                    "roomlist": rooms,
                    "manual_count": len(rooms),
                })
            out.sort(key=lambda h: (h["manual_count"] > 0, "家" in h["name"], h["manual_count"]), reverse=True)
            return out
    except CloudError:
        pass
    d = _api(f"{SCENE_PATH}/GetAllHomeManualSceneList", {})
    out = []
    for h in d.get("result") or []:
        out.append({
            "id": str(h.get("home_id") or ""),
            "name": str(h.get("home_name") or ""),
            "uid": 0,
            "roomlist": [],
            "manual_count": len(h.get("manual_scene_info_list") or h.get("scene_list") or []),
        })
    out.sort(key=lambda h: (h["manual_count"] > 0, "家" in h["name"], h["manual_count"]), reverse=True)
    return out


def device_list() -> list[dict[str, Any]]:
    """分页拉取全部家庭设备（/home/home_device_list + gethome_merged 房间映射），失败回退旧接口。"""
    try:
        hl = homes()
        rmap: dict[str, str] = {}
        for h in hl:
            for rm in (h.get("roomlist") or []):
                rname = str(rm.get("name") or "").strip()
                if rname:
                    for did in (rm.get("dids") or []):
                        rmap[str(did)] = rname
        by_did: dict[str, dict[str, Any]] = {}
        for h in hl:
            if not h.get("uid"):
                continue
            start_did = ""
            for _ in range(20):
                d = _api(
                    "/app/home/home_device_list",
                    {
                        "home_owner": int(h["uid"]),
                        "home_id": int(h["id"]),
                        "limit": 200,
                        "start_did": start_did,
                        "get_split_device": True,
                        "support_smart_home": True,
                        "get_cariot_device": True,
                        "get_third_device": True,
                    },
                )
                res = d.get("result") or {}
                for item in (res.get("device_info") or []):
                    if not isinstance(item, dict) or not item.get("did"):
                        continue
                    did = str(item["did"])
                    if did not in by_did:
                        entry = dict(item)
                        entry.setdefault("home_id", str(h["id"]))
                        if not entry.get("roomName") and did in rmap:
                            entry["roomName"] = rmap[did]
                        by_did[did] = entry
                nxt = str(res.get("max_did") or "")
                if not (res.get("has_more") and nxt and nxt != start_did):
                    break
                start_did = nxt
        if by_did:
            return list(by_did.values())
    except CloudError:
        pass
    d = _api("/app/home/device_list", {"getVirtualModel": False, "getHuamiDevices": 0})
    return ((d.get("result") or {}).get("list")) or []


def consumables(home_id: str = "") -> list[dict[str, Any]]:
    """查询家庭耗材/低电量状态（/v2/home/standard_consumable_items，只读）。"""
    hl = homes()
    targets = [h for h in hl if (not home_id or str(h["id"]) == str(home_id)) and h.get("uid")]
    items: list[dict[str, Any]] = []
    for h in targets:
        d = _api(
            "/app/v2/home/standard_consumable_items",
            {"home_id": int(h["id"]), "owner_id": int(h["uid"]), "filter_ignore": True},
        )
        for grp in ((d.get("result") or {}).get("items")) or []:
            for ci in (grp.get("consumes_data") or []):
                det = ci.get("details")
                if isinstance(det, list) and det:
                    det = det[0]
                det = det if isinstance(det, dict) else {}
                raw_val = det.get("value")
                try:
                    pct = int(float(raw_val)) if raw_val not in (None, "") else None
                except (TypeError, ValueError):
                    pct = None
                items.append({
                    "did": str(ci.get("did") or ""),
                    "name": ci.get("name") or "",
                    "home_id": str(h["id"]),
                    "description": det.get("description") or "",
                    "consumable_type": det.get("consumable_type") or "",
                    "value": raw_val,
                    "percent": pct,
                })
    items.sort(key=lambda x: (x["percent"] is None, x["percent"] if x["percent"] is not None else 999, x["name"]))
    return items


def find_hubs() -> list[dict[str, Any]]:
    devs = device_list()
    hubs = [
        x for x in devs
        if "hub" in str(x.get("model", "")).lower() or "gateway" in str(x.get("model", "")).lower()
    ]
    # 真正的中枢网关（含 hub 或名称含中枢）优先排在多模网关之前
    hubs.sort(
        key=lambda x: (
            "hub" in str(x.get("model", "")).lower() or "中枢" in str(x.get("name", "")),
            bool(x.get("isOnline")),
        ),
        reverse=True,
    )
    return hubs


_PASSCODE_LOCK = threading.Lock()
_PASSCODE_AT = 0.0
_PASSCODE_MIN_INTERVAL = 60.0


# 上一次成功取到的码（给「用户连点」时复用，避免把码顶掉）
_LAST_PASSCODE: dict[str, Any] = {"did": "", "code": "", "at": 0.0}


def invalidate_passcode(did: str = "") -> None:
    """标记「上次取的码已经废了」，让下一次 fetch_passcode 立刻取新码。

    什么时候该调：网关在握手阶段明确拒绝了码（`PasscodeRejected`）。
    那是唯一能确认「这个码确实没用了」的信号 —— 网络抖动、TCP 被掐、
    超时都不能作为依据，因为那些情况下码还是好的，重取反而把好码顶掉。
    """
    global _PASSCODE_AT
    with _PASSCODE_LOCK:
        if did and _LAST_PASSCODE.get("did") not in ("", did):
            return          # 不是同一个网关，别乱动
        _PASSCODE_AT = 0.0
        _LAST_PASSCODE.update({"code": "", "at": 0.0})
    log.info("已作废缓存的 6 位登录码（网关拒绝过它），下次将重新获取")


def fetch_passcode(did: str, *, force: bool = False) -> str:
    """取中枢网关的 6 位动态登录码。

    ⚠️ 限流是必要的：这个码是**一次性**的，频繁获取会让先前那个立刻失效
    （表现为刚拿到码就连不上），而且每次都要打一次云端接口。
    云端对这个接口有风控，短时间内反复调可能被限。

    但**自动重连必须能强制取新码** —— 断线后旧码必然已失效，
    如果还被限流挡住，就会出现「退避越来越长、但永远连不上」的死循环
    （实测踩过：重连 5 次全被自己的限流拒掉）。
    所以 force=True 时跳过限流窗口，但仍然记录时间、仍然互斥。

    返回的码只走调用栈，**绝不落盘、绝不进日志**（日志只记「取到了」）。
    """
    global _PASSCODE_AT
    if not did:
        raise CloudError("必须指定中枢网关 hub_did")
    # ⚠️ 整个「检查 → 取码 → 记录」必须在同一把锁里完成。
    #
    # 原来只锁了「检查」和「记录」两段，`_api()` 落在锁外，而且 `_PASSCODE_AT`
    # 在发请求**之前**就写好了。两个后果，都是实测能踩到的：
    #
    #   1. 并发取码会互相顶废 —— 这个码是**一次性**的，两个请求同时打到云端，
    #      后拿到的那个把先拿到的顶掉，先那个立刻失效（表现为「刚拿到码就连不上」）。
    #   2. 请求失败会造成 60 秒假限流 —— `_PASSCODE_AT` 已经写成 now 了，
    #      接下来一分钟内所有请求都被自己的限流挡住，而且没有可复用的码。
    #
    # 正确做法：锁内做完网络请求，**只有真正拿到 6 位码之后**才更新时间戳。
    with _PASSCODE_LOCK:
        now = time.monotonic()
        if not force and _PASSCODE_AT and now - _PASSCODE_AT < _PASSCODE_MIN_INTERVAL:
            # 限流窗口内：**直接复用一个刚取的码**，而不是报错。
            # 报错会变成「用户点了重新连接，被自己 58 秒前的一次请求挡住」——
            # 完全不该发生在用户主动操作上。只有频繁自动请求才需要退让。
            if _LAST_PASSCODE.get("did") == did and _LAST_PASSCODE.get("code"):
                log.info("复用 6 位登录码（%.0f 秒前取的）", now - _PASSCODE_AT)
                return str(_LAST_PASSCODE["code"])
            raise CloudError(
                f"登录码刚取过（{int(now - _PASSCODE_AT)} 秒前），请等 "
                f"{int(_PASSCODE_MIN_INTERVAL - (now - _PASSCODE_AT))} 秒后再试。"
                "频繁获取会让上一个码失效。"
            )
        # 网络请求在锁内（会短暂阻塞其他取码请求，但这正是我们想要的互斥）
        d = _api(f"/app/home/rpc/{did}", {"method": "miIO.get_central_link_passcode", "params": {}})
        code = str(((d.get("result") or {}).get("passcode")) or "")
        if not (code.isdigit() and len(code) == 6):
            # 失败**不更新时间戳** —— 否则会造成 60 秒假限流
            raise CloudError(f"未获取到 6 位中枢登录码：{str(d)[:160]}")
        # 成功之后才记录：时间戳 + 可复用码
        _PASSCODE_AT = time.monotonic()
        _LAST_PASSCODE.update({"did": did, "code": code, "at": _PASSCODE_AT})
    log.info("已获取新的 6 位登录码（网关 %s）", did)
    return code


def fetch_gateway_url(did: str) -> str:
    """通过米家云 RPC 获取中枢网关极客版地址（含端口，兼容路由器/中控屏中枢）。"""
    if not did:
        raise CloudError("必须指定中枢网关 hub_did")
    d = _api(f"/app/home/rpc/{did}", {"method": "miIO.get_autowebconfig_url", "params": []})
    url = str(((d.get("result") or {}).get("url")) or "").strip()
    if not (url.startswith("http://") or url.startswith("https://")):
        raise CloudError(f"云端未返回有效网关地址：{str(d)[:200]}")
    return url


def prop_get(
    did: str,
    items: list[dict[str, int]],
    *,
    datasource: int | None = None,
) -> list[dict[str, Any]]:
    params = [{"did": str(did), "siid": int(it["siid"]), "piid": int(it["piid"])} for it in items]
    body: dict[str, Any] = {"params": params}
    if datasource in (1, 2, 3):
        body["datasource"] = datasource
    d = _api(MIOTSPEC_GET, body)
    return (d.get("result") or []) or []


# 米家场景的触发源类型（实测 GetSceneList 的 scene_trigger.triggers[].src）：
#   device -> 设备状态变化（真正的「自动化」）
#   timer  -> 定时
#   nfc    -> 碰碰贴（NFC 贴纸），在米家 App 的「碰碰贴」入口建，不在「自动化」里
#   user   -> 手动点击执行
# 界面上必须区分，否则用户会以为系统凭空多出来一堆自动化。
_SCENE_SRC_LABEL = {
    "device": "设备触发",
    "timer": "定时",
    "nfc": "碰碰贴",
    "user": "手动",
}


def scene_trigger_kinds(scene: dict[str, Any]) -> list[str]:
    """返回这条场景的触发源种类（已翻译成中文）。"""
    kinds: list[str] = []
    for t in ((scene.get("scene_trigger") or {}).get("triggers")) or []:
        if not isinstance(t, dict):
            continue
        src = str(t.get("src") or "").strip()
        label = _SCENE_SRC_LABEL.get(src, src or "未知")
        if label not in kinds:
            kinds.append(label)
    if not kinds:
        kinds.append("手动")
    return kinds


def scene_category(scene: dict[str, Any]) -> str:
    """把场景归类成「automation / nfc / manual / timer」。

    用于界面分组与筛选：碰碰贴和手动场景不该混进「自动化」列表里冒充自动化。
    """
    kinds = scene_trigger_kinds(scene)
    if "碰碰贴" in kinds:
        return "nfc"
    if all(k == "手动" for k in kinds):
        return "manual"
    if "设备触发" in kinds or "定时" in kinds:
        return "automation"
    return "manual"


# ---------------------------------------------------------------- 场景列表缓存
#
# ⚠️ 为什么必须缓存：`GetSceneList` 一次要 ~0.4-1.0s（走米家云）。
# 而页面每次刷新会同时命中 `/api/overview/automations` 和 `/api/automations`
# 两个接口，各自拉一遍 → 一次刷新 1.4s+，网络差时更久。
# 实测（2026-11-29）：/api/overview/automations 0.99s、/api/automations 0.42s。
#
# 场景列表是**低频变化**的数据（用户改自动化才会变），没必要每次刷新都回源。
# 用短 TTL 缓存 + 写操作主动失效，既能快，又不会看到过期数据。
_SCENE_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_SCENE_CACHE_LOCK = threading.Lock()
_SCENE_CACHE_TTL = 20.0   # 秒。够覆盖一次页面刷新的多个请求，又不会太旧


def invalidate_scene_cache() -> None:
    """清掉场景缓存。任何会改变场景列表的操作之后都必须调它。"""
    with _SCENE_CACHE_LOCK:
        _SCENE_CACHE.clear()


def scene_list(home_id: str, *, use_cache: bool = True) -> list[dict[str, Any]]:
    """拉取家庭里的全部「场景」。

    ⚠️ 注意：这个接口返回的**不只是自动化**，还包含碰碰贴、手动场景、定时。
    调用方必须用 scene_category() 区分，否则会把 NFC 贴纸当成自动化展示给用户。

    带短 TTL 缓存（见上方说明）。写操作后由调用方 invalidate_scene_cache() 失效。
    """
    if not home_id:
        raise CloudError("查询米家场景必须提供 home_id")
    key = str(home_id)
    if use_cache:
        now = time.time()
        with _SCENE_CACHE_LOCK:
            hit = _SCENE_CACHE.get(key)
        if hit and now - hit[0] < _SCENE_CACHE_TTL:
            return hit[1]

    d = _api(f"{SCENE_PATH}/GetSceneList", {"home_id": key})
    items = ((d.get("result") or {}).get("scene_info_list")) or []
    if use_cache:
        with _SCENE_CACHE_LOCK:
            _SCENE_CACHE[key] = (time.time(), items)
    return items


def scene_info(scene_id: str) -> dict[str, Any]:
    d = _api(f"{SCENE_PATH}/GetSceneInfo", {"scene_id": str(scene_id)})
    return d.get("result") or {}


# 场景不存在时云端返回的错误特征。
# 实测（2026-11-29）：
#   CloudError: 云端返回错误 code=-8: get scene info fail, usId=...,
#               resp=code:-600001 message:"[GetSceneAll] sceneDesc is nil"
_MISSING_SCENE_MARKERS = (
    "scenedesc is nil",
    "scene not exist",
    "scene不存在",
    "get scene info fail",
)


def _is_scene_missing(exc: Exception) -> bool:
    """这个异常是不是「场景本来就不存在」。

    删除时要把这种情况当成成功：目标状态（它不在了）已经达成。
    """
    msg = str(exc).lower()
    return any(m in msg for m in _MISSING_SCENE_MARKERS)


# ---------------------------------------------------------------- 写接口与安全护栏
def _throttle_write() -> None:
    cfg = config.load()
    min_interval = float((cfg.get("cloud") or {}).get("write_min_interval_sec", 1.0))
    if min_interval <= 0:
        return
    with _WRITE_LOCK:
        global _LAST_WRITE_AT
        now = time.monotonic()
        wait = min_interval - (now - _LAST_WRITE_AT)
        if wait > 0:
            time.sleep(wait)
        _LAST_WRITE_AT = time.monotonic()


def _check_managed_scene(scene_id: str, existing: dict[str, Any], *, managed_prefix: str, allow_unmanaged: bool) -> None:
    if allow_unmanaged:
        return
    name = str(existing.get("name") or "")
    tracked = store.find_managed_by_scene_id(str(scene_id))
    if tracked is not None:
        return
    if managed_prefix and name.startswith(managed_prefix):
        return
    raise CloudGuardError(
        f"安全护栏拦截：米家场景「{name or scene_id}」不是本项目托管场景（前缀非 {managed_prefix}），"
        "禁止自动修改或删除用户原有自动化。"
    )


# 米家云端 sceneName 的字符集。
#
# 实测（2026-11-29，真机）：
#   传 `[AP] TEST 米家模式验证` → code=-8 invalid params
#   "scene name include space letter,sceneName=[AP] TEST 米家模式验证"
# 结论：**字母和空格都不接受**。中文、数字是安全的。
#
# 这里不追求「猜出完整白名单」，只把已知会炸的字符去掉 ——
# 保中文和数字，其余一律换成「·」。名字只用于展示和托管识别，
# 精确还原没有意义，能建成功才重要。
_SCENE_NAME_BAD = re.compile(r"[A-Za-z\s\[\]()（）\-_/\\|,.:;'\"!?@#$%^&*+=~`<>{}]+")


def _safe_scene_name(name: str) -> str:
    """把场景名清洗成米家云端能接受的形式（保中文和数字）。"""
    cleaned = _SCENE_NAME_BAD.sub("·", str(name or ""))
    cleaned = re.sub(r"·{2,}", "·", cleaned).strip("·")
    return cleaned or "自动化"


def scene_edit(
    home_id: str,
    scene_payload: dict[str, Any],
    *,
    managed_prefix: str | None = None,
    allow_unmanaged: bool | None = None,
    managed_id: str = "",
) -> dict[str, Any]:
    """创建或更新米家云端自动化场景（带托管前缀校验与改前备份）。"""
    cfg = config.load()
    # ⚠️ 米家侧用**纯中文**前缀，不能用 managed_prefix（"[AP]"）。
    # 实测：[AP] 里的字母和空格会被云端拒绝（code=-8）。
    if managed_prefix is None:
        prefix = str(cfg.get("cloud_scene_prefix") or "自动托管")
    else:
        prefix = managed_prefix
    allow_unmanaged = bool((cfg.get("cloud") or {}).get("allow_unmanaged_write")) if allow_unmanaged is None else allow_unmanaged

    payload = dict(scene_payload)
    payload["home_id"] = str(home_id or payload.get("home_id") or "")
    if not payload["home_id"]:
        raise CloudError("scene_edit 缺少 home_id")

    name = str(payload.get("name") or "").strip()
    if not name:
        raise CloudError("scene_edit 缺少场景名称 name")
    if prefix and not name.startswith(prefix) and not allow_unmanaged:
        payload["name"] = f"{prefix} {name}"
    # ⚠️ 米家云端对 sceneName 的字符集限制比网关严得多。
    # 实测报错：「scene name include space letter, sceneName=[AP] TEST ...」
    # —— 字母和空格都会被拒（code=-8 invalid params）。
    # 所以提交前统一清洗，否则用户看到的是纯英文技术栈报错。
    payload["name"] = _safe_scene_name(str(payload.get("name") or ""))

    sid = str(payload.get("scene_id") or "").strip()
    if sid:
        old = scene_info(sid)
        _check_managed_scene(sid, old, managed_prefix=prefix, allow_unmanaged=allow_unmanaged)
        store.create_backup("mihome_scene", sid, old, managed_id=managed_id, reason="before_scene_edit")

    _throttle_write()
    res = _api(f"{SCENE_PATH}/Edit", payload)
    invalidate_scene_cache()   # 场景变了，列表缓存必须失效
    result = res.get("result") or {}
    new_sid = str(result.get("scene_id") or sid or "")
    store.add_audit_log("system", "mihome_scene_edit", "mihome_scene", new_sid, {"name": payload["name"]})
    return {"scene_id": new_sid, "name": payload["name"], "raw": result}


def scene_set_status(
    scene_id: str,
    enable: bool,
    *,
    managed_prefix: str | None = None,
    allow_unmanaged: bool | None = None,
    managed_id: str = "",
) -> dict[str, Any]:
    cfg = config.load()
    # 同 scene_edit：米家侧必须用纯中文前缀
    if managed_prefix is None:
        prefix = str(cfg.get("cloud_scene_prefix") or "自动托管")
    else:
        prefix = managed_prefix
    allow_unmanaged = bool((cfg.get("cloud") or {}).get("allow_unmanaged_write")) if allow_unmanaged is None else allow_unmanaged

    old = scene_info(scene_id)
    _check_managed_scene(scene_id, old, managed_prefix=prefix, allow_unmanaged=allow_unmanaged)
    store.create_backup("mihome_scene", scene_id, old, managed_id=managed_id, reason="before_scene_toggle")

    _throttle_write()
    res = _api(f"{SCENE_PATH}/SetSceneStatus", {"scene_id": str(scene_id), "enable": bool(enable)})
    invalidate_scene_cache()   # enable 状态在列表里，缓存要跟着失效
    store.add_audit_log("system", "mihome_scene_toggle", "mihome_scene", str(scene_id), {"enable": bool(enable)})
    return {"scene_id": str(scene_id), "enable": bool(enable), "raw": res.get("result")}


def scene_delete(
    scene_id: str,
    *,
    managed_prefix: str | None = None,
    allow_unmanaged: bool | None = None,
    managed_id: str = "",
) -> dict[str, Any]:
    cfg = config.load()
    # 同 scene_edit：米家侧必须用纯中文前缀
    if managed_prefix is None:
        prefix = str(cfg.get("cloud_scene_prefix") or "自动托管")
    else:
        prefix = managed_prefix
    allow_unmanaged = bool((cfg.get("cloud") or {}).get("allow_unmanaged_write")) if allow_unmanaged is None else allow_unmanaged

    # ⚠️ 先查一次（为了备份 + 校验前缀），但**查不到不能算失败**。
    #
    # 删一个已经不存在的场景时，云端报：
    #   code=-8  [GetSceneAll] sceneDesc is nil
    # 而删除接口只关心「删完之后它不在了」，本来就不在 = 目标已达成。
    #
    # 以前这里直接抛异常 → planner 把它当成「部分面没删成功」→ 标 need_cleanup
    # → 用户再点删除 → 还是查不到 → 还是抛 → **这条记录永远删不掉**。
    # （实测踩过：DB 里 ap_75293edaae 卡在 need_cleanup，云端其实早就删干净了。）
    try:
        old = scene_info(scene_id)
    except Exception as exc:  # noqa: BLE001
        if _is_scene_missing(exc):
            invalidate_scene_cache()
            store.add_audit_log("system", "mihome_scene_delete", "mihome_scene", str(scene_id),
                                {"already_gone": True})
            return {"scene_id": str(scene_id), "deleted": True, "already_gone": True}
        raise

    _check_managed_scene(scene_id, old, managed_prefix=prefix, allow_unmanaged=allow_unmanaged)
    store.create_backup("mihome_scene", scene_id, old, managed_id=managed_id, reason="before_scene_delete")

    _throttle_write()
    res = _api(f"{SCENE_PATH}/Delete", {"scene_id": str(scene_id)})
    invalidate_scene_cache()   # 删了就必须让列表重拉，否则还会显示它
    store.add_audit_log("system", "mihome_scene_delete", "mihome_scene", str(scene_id), {"name": old.get("name", "")})
    return {"scene_id": str(scene_id), "deleted": True, "raw": res.get("result")}


def scene_run(
    scene_id: str,
    *,
    managed_prefix: str | None = None,
    allow_unmanaged: bool | None = None,
) -> dict[str, Any]:
    cfg = config.load()
    if managed_prefix is None:
        prefix = str(cfg.get("cloud_scene_prefix") or "自动托管")
    else:
        prefix = managed_prefix
    allow_unmanaged = bool((cfg.get("cloud") or {}).get("allow_unmanaged_write")) if allow_unmanaged is None else allow_unmanaged
    old = scene_info(scene_id)
    _check_managed_scene(scene_id, old, managed_prefix=prefix, allow_unmanaged=allow_unmanaged)
    _throttle_write()
    res = _api(f"{SCENE_PATH}/RunScene", {"scene_id": str(scene_id)})
    return {"scene_id": str(scene_id), "raw": res.get("result")}
