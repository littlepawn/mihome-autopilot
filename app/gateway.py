"""中枢网关管理器：通用自动发现、连接保活、备份与读回复核写闭环。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from contextlib import suppress
from typing import Any

from .central_link import CentralLink, LinkError, PasscodeRejected
from . import config, store, xiaomi_cloud

log = logging.getLogger("autopilot.gateway")


class GatewayBusinessError(Exception):
    """网关**接受连接但拒绝了这次请求**（参数不合法之类）。

    与 `LinkError` 的关键区别：连接是好的，不需要重连、不需要新登录码。
    上层应该把 message 原样展示给用户（它是网关给的，含具体哪个参数错了），
    而不是触发重连。
    """

    def __init__(self, message: str, *, method: str = "") -> None:
        super().__init__(message)
        self.method = method


# 网关「请求参数不合法」的错误码。实测 -10002 覆盖：
# Invalid node parameter / Invalid dtype / Invalid operator / Invalid cfg.version 等。
_BUSINESS_ERROR_CODES = {-10002, -10003, -10004, -10005, -10006}


def _is_business_error(exc: BaseException) -> bool:
    """判断一个 LinkError 到底是「网关拒了这次请求」还是「连接坏了」。

    网关的业务错误是**一段 JSON 文本**（`{"code": -10002, "message": "..."}`），
    连接层的错误则是中文描述（「中枢网关未连接」「调用超时」）。
    所以按「能不能解析出 code 字段」来判定，比匹配字符串更稳。
    """
    text = str(exc).strip()
    if not text.startswith("{"):
        return False
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        return False
    if not isinstance(obj, dict):
        return False
    code = obj.get("code")
    try:
        return int(code) in _BUSINESS_ERROR_CODES
    except (TypeError, ValueError):
        return False


def _sha(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


class GatewayManager:
    def __init__(self) -> None:
        self._link: CentralLink | None = None
        self._lock = asyncio.Lock()
        self._state = "disconnected"
        self._detail = "尚未连接中枢网关"
        self._hub_did = ""
        self._host = ""
        self._port = 80
        # 自动重连
        self._reconnect_task: asyncio.Task | None = None
        self._manual_close = False
        self._reconnect_attempt = 0

    def status(self) -> dict[str, Any]:
        is_conn = self._state == "connected" and self._link is not None and self._link.connected
        state = "connected" if is_conn else ("disconnected" if self._state == "connected" else self._state)
        return {
            "state": state,
            "connected": is_conn,
            "detail": self._detail,
            "hub_did": self._hub_did,
            "host": self._host,
            "port": self._port,
        }

    async def connect(self, *, hub_did: str = "", host: str = "", port: int = 80, passcode: str = "",
                      fresh_passcode: bool = False) -> dict[str, Any]:
        self._manual_close = False
        async with self._lock:
            cfg = config.load()
            gw_cfg = cfg.get("gateway") or {}
            hub_did = str(hub_did or gw_cfg.get("hub_did") or "").strip()
            host = str(host or gw_cfg.get("host") or "").strip()
            port = int(port or gw_cfg.get("port") or 80)

            if not host and hub_did and xiaomi_cloud.logged_in():
                # 优先用 miIO.get_autowebconfig_url（可自动带出路由器/中控屏中枢的非 80 端口），
                # 失败时回退到 find_hubs() 的 localip。均放线程池避免阻塞事件循环。
                try:
                    gw_url = await asyncio.to_thread(xiaomi_cloud.fetch_gateway_url, hub_did)
                    from urllib.parse import urlparse
                    parsed = urlparse(gw_url)
                    if parsed.hostname:
                        host = parsed.hostname
                        if not gw_cfg.get("port") and parsed.port:
                            port = int(parsed.port)
                except Exception as exc:  # noqa: BLE001
                    log.debug("fetch_gateway_url fallback to find_hubs: %s", exc)
                if not host:
                    _hubs = await asyncio.to_thread(xiaomi_cloud.find_hubs)
                    for h in _hubs:
                        if str(h.get("did")) == hub_did:
                            host = str(h.get("localip") or "").strip()
                            break

            if not host:
                raise LinkError("缺少中枢网关局域网 IP（host）")
            if not passcode:
                if not hub_did:
                    raise LinkError("自动获取登录码需要指定中枢网关 hub_did")
                # fetch_passcode 是同步 httpx（云端 25s 超时）。直接在事件循环里调
                # 会把 WS 保活、聊天 SSE、进化循环一起冻住，必须丢线程池。
                # 自动重连必须强制取新码：断线后旧码必然已失效，
                # 若被限流挡住会形成「退避越来越长但永远连不上」的死循环。
                passcode = await asyncio.to_thread(
                    xiaomi_cloud.fetch_passcode, hub_did, force=fresh_passcode
                )

            await self.disconnect_locked()
            self._state = "connecting"
            self._detail = f"正在握手 {host}:{port}"
            link: CentralLink | None = None
            last_exc: Exception | None = None
            for attempt in range(3):
                cand = CentralLink(host=host, port=port)

                def _on_disc(_reason: str = "", _cand: CentralLink = cand) -> None:
                    if self._link is _cand:
                        self._state = "disconnected"
                        self._detail = f"中枢连接已断开：{_reason}" if _reason else "中枢连接已断开"
                        # 断线自动重连：网关对空闲 TCP 约 60 秒就发 FIN，
                        # 不自动重连的话进化循环、聊天、诊断全部静默停摆，
                        # 用户得自己发现「哦，掉了」再手动点。
                        if not self._manual_close:
                            self._schedule_reconnect()

                cand.on_disconnect = _on_disc
                try:
                    await cand.connect(passcode)
                    link = cand
                    break
                except ValueError as exc:
                    await cand.close()
                    last_exc = exc
                    # 网关偶发返回短 1 字节的 round one 包（329 != 330），自动重试即可恢复
                    if "round one" in str(exc) or "长度" in str(exc):
                        log.warning("Gateway handshake short packet (attempt %d/3), retrying: %s", attempt + 1, exc)
                        continue
                    self._state = "error"
                    self._detail = str(exc)
                    raise
                except PasscodeRejected as exc:
                    # 网关**明确拒绝**了这个码 —— 这是唯一能确认「码废了」的信号。
                    # 必须立刻作废缓存，否则下一轮自动重连会拿到同一个死码，
                    # 形成「一直重连、一直失败」的死循环（用户看到的永远是
                    # 「登录码错误或已过期」，但系统其实没去取新码）。
                    await cand.close()
                    xiaomi_cloud.invalidate_passcode(hub_did)
                    self._state = "error"
                    self._detail = str(exc)
                    raise
                except asyncio.CancelledError:
                    await cand.close()
                    raise
                except Exception as exc:
                    await cand.close()
                    self._state = "error"
                    self._detail = str(exc)
                    raise
            if link is None:
                self._state = "error"
                self._detail = str(last_exc or "中枢握手失败")
                raise last_exc or LinkError("中枢握手失败")

            self._link = link
            self._hub_did = hub_did
            self._host = host
            self._port = port
            self._reconnect_attempt = 0
            self._state = "connected"
            self._detail = f"已连接中枢网关 {host}:{port}"
            config.save({"gateway": {"hub_did": hub_did, "host": host, "port": port}})
            return self.status()

    def _schedule_reconnect(self) -> None:
        """排一个后台重连任务（指数退避）。"""
        if self._reconnect_task and not self._reconnect_task.done():
            return
        cfg = config.load()
        if not bool((cfg.get("gateway") or {}).get("auto_reconnect", True)):
            return
        self._reconnect_task = asyncio.create_task(self._reconnect_loop(), name="gw-reconnect")

    async def _reconnect_loop(self) -> None:
        """断线后按指数退避自动重连。

        ⚠️ 关键约束：网关的 6 位登录码是**一次性**的，断了必须重新向云端要。
        所以自动重连的前提是「米家已登录」——没登录时只能提示用户手动扫码，
        盲目重试只会把云端接口打爆（还会让新码把旧码顶掉）。
        """
        while not self._manual_close and self._state != "connected":
            self._reconnect_attempt += 1
            delay = min(60.0, 3.0 * (2 ** min(self._reconnect_attempt - 1, 4)))
            self._detail = f"连接已断开，{int(delay)} 秒后自动重连（第 {self._reconnect_attempt} 次）"
            log.info("网关断线，%ss 后尝试第 %d 次重连", int(delay), self._reconnect_attempt)
            await asyncio.sleep(delay)
            if self._manual_close or self._state == "connected":
                return
            cfg = config.load()
            gw_cfg = cfg.get("gateway") or {}
            if not bool(gw_cfg.get("auto_reconnect", True)):
                log.info("自动重连已关闭，停止重试")
                return
            if not xiaomi_cloud.logged_in():
                self._detail = "连接已断开，且米家未登录，无法自动重连。请到「设备与网关」重新扫码连接。"
                log.warning("自动重连中止：米家未登录")
                return
            if self._reconnect_attempt > 8:
                self._detail = "多次自动重连都失败，请到「设备与网关」手动点「重新连接」。"
                log.warning("自动重连放弃（已试 %d 次）", self._reconnect_attempt)
                return
            try:
                await self.connect(
                    hub_did=str(gw_cfg.get("hub_did") or self._hub_did or ""),
                    host=str(gw_cfg.get("host") or self._host or ""),
                    port=int(gw_cfg.get("port") or self._port or 80),
                    fresh_passcode=True,
                )
                if self._state == "connected":
                    self._reconnect_attempt = 0
                    log.info("网关自动重连成功")
                    return
            except Exception as exc:  # noqa: BLE001
                log.warning("自动重连失败：%s", exc)

    async def disconnect_locked(self) -> None:
        if self._link is not None:
            try:
                await self._link.close()
            except Exception:
                pass
            self._link = None
        self._state = "disconnected"
        self._detail = "已断开"

    async def disconnect(self) -> None:
        """手动断开：要显式关掉自动重连，否则用户点「断开」后它又自己连回来。"""
        self._manual_close = True
        task, self._reconnect_task = self._reconnect_task, None
        if task and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
        async with self._lock:
            await self.disconnect_locked()

    async def call(self, method: str, params: Any = None, timeout: float = 10.0) -> Any:
        if self._link is None or not self._link.connected:
            raise LinkError("中枢网关未连接")
        return await self._link.call(method, params or {}, timeout=timeout)

    async def try_call(self, method: str, params: Any = None, timeout: float = 10.0) -> Any:
        """`call` 的「业务错误不杀连接」版本。

        网关返回 `{"code": -10002, "message": "Invalid node parameter:..."}` 时，
        意思是**这次请求的参数不对**，连接本身是好的 —— 用户改一下参数重试即可。
        但 `call` 会把它当 `LinkError` 抛出去，上层看到 `LinkError` 就以为「连接断了」，
        于是触发重连、重新要登录码，把一次「参数写错了」放大成「整个网关掉线」。

        实测踩过：部署一张图时节点参数非法（-10002），结果连接被判定为异常，
        重连需要新的 6 位码，用户看到的是「登录码错误或已过期」——
        完全误导，真实原因是编译器生成错了参数。

        所以写操作（建/改/删图）一律走这里：业务错误包成 `GatewayBusinessError`
        （调用方可以原样展示给用户），只有真正的传输层问题才继续是 `LinkError`。
        """
        if self._link is None or not self._link.connected:
            raise LinkError("中枢网关未连接")
        try:
            return await self._link.call(method, params or {}, timeout=timeout)
        except LinkError as exc:
            if _is_business_error(exc):
                raise GatewayBusinessError(str(exc), method=method) from exc
            raise

    # ------------------------------------------------------------ 读接口
    async def get_devices(self) -> dict[str, dict[str, Any]]:
        res = await self.call("getDevList", {})
        return (res or {}).get("devList") or {}

    async def get_graph_list(self) -> list[dict[str, Any]]:
        res = await self.call("getGraphList", {})
        if isinstance(res, list):
            return res
        return (res or {}).get("list") or (res or {}).get("graphs") or []

    async def get_graph(self, gid: str) -> dict[str, Any]:
        return await self.call("getGraph", {"id": str(gid)})

    async def get_logs(self, pages: int = 1) -> list[str]:
        """抓取网关运行日志。

        实测（真机网关）：
          * 参数是 {"num": <页码>}，不是 offset/count。传 offset/count 直接
            `{"code":-32602,"message":"Invalid num"}` —— 旧实现在这里静默失败，
            整个 L1/L2 进化引擎因此从未真正读到日志。
          * 返回是**一个巨大的字符串**（单页约 1.7MB / 2.5 万行），按 "\\n" 切行，
            不是 {"logs": [...]} 也不是 list。
          * num=0 是最新一页，越大越旧。一页体量很大，默认只抓 1 页。
        行格式：`level|ts_ms|l|gid|src|dst|value`，其中 src/dst 形如 `<节点id>.<端口名>`。
        """
        pages_buf: list[list[str]] = []
        last_chunk: str | None = None
        for page in range(max(1, pages)):
            try:
                res = await self.call("getLog", {"num": page}, timeout=25.0)
            except Exception as exc:
                log.warning("getLog num=%d failed: %s", page, exc)
                break
            if isinstance(res, str):
                chunk = res
            elif isinstance(res, dict):
                chunk = res.get("data") or res.get("logs") or ""
                if not isinstance(chunk, str):
                    items = res.get("logs") or res.get("list") or []
                    lines = [str(x) for x in items if str(x).strip()]
                    if lines:
                        pages_buf.append(lines)
                    continue
            else:
                chunk = str(res or "")
            if not chunk or chunk == last_chunk:
                break
            last_chunk = chunk
            lines = [line for line in chunk.split("\n") if line.strip()]
            if lines:
                pages_buf.append(lines)
        # num=0 是最新页，越大越旧；按时间正序（旧页 → 新页）拼接
        rows: list[str] = []
        for page_lines in reversed(pages_buf):
            rows.extend(page_lines)
        return rows

    @staticmethod
    def _normalize_scopes(raw: Any) -> list[str]:
        if isinstance(raw, list):
            return [str(x) for x in raw if x]
        if isinstance(raw, dict):
            arr = raw.get("scopes") or raw.get("list") or raw.get("scopeList") or []
            return [str(x) for x in arr if x]
        return ["global"]

    async def get_vars(self) -> list[dict[str, Any]]:
        scopes_raw = await self.call("getVarScopeList", {})
        scopes = self._normalize_scopes(scopes_raw)
        out: list[dict[str, Any]] = []
        for sc in scopes:
            try:
                lst = await self.call("getVarList", {"scope": sc})
            except Exception as exc:
                log.warning("Read vars for scope %s failed: %s", sc, exc)
                continue
            if not isinstance(lst, dict):
                continue
            for vid, meta in lst.items():
                meta = meta or {}
                vname = str((meta.get("userData") or {}).get("name") or "")
                out.append({
                    "key": f"{sc}::{vid}",
                    "scope": str(sc),
                    "id": str(vid),
                    "name": vname or str(vid),
                    "type": str(meta.get("type") or ""),
                    "value": meta.get("value"),
                    "is_global": str(sc) == "global",
                })
        out.sort(key=lambda x: (not x["is_global"], x["scope"], x["name"]))
        return out

    # ------------------------------------------------------------ 写接口（带备份与复核）
    async def create_graph(
        self,
        name: str,
        nodes: list[dict[str, Any]],
        *,
        enable: bool = False,
        managed_id: str = "",
        reason: str = "create",
    ) -> dict[str, Any]:
        gid = str(int(time.time() * 1000))
        cfg = {
            "id": gid,
            "enable": bool(enable),
            "uiType": "test",
            "userData": {"name": name},
        }
        body = {"id": gid, "nodes": nodes, "cfg": cfg}
        await self.try_call("setGraph", body, timeout=20.0)
        # 读回复核
        live = await self.get_graph(gid)
        ok = len(live.get("nodes") or []) == len(nodes)
        store.create_backup("gateway_graph", gid, {"id": gid, "nodes": nodes, "cfg": cfg}, managed_id=managed_id, reason=reason)
        store.add_audit_log("system", "gateway_create_graph", "gateway_graph", gid, {"name": name, "ok": ok})
        return {"gid": gid, "ok": ok, "node_count": len(nodes)}

    def _check_managed_graph(self, gid: str, name: str = "", *, allow_unmanaged: bool = False) -> None:
        """确认这张图是本项目托管的，才允许改/删。

        ⚠️ 信任锚是**台账**（`store.find_managed_by_gid`），不是名字前缀。
        以前这里还有一条 `name.startswith("[AP]")` 的兜底 —— 已删除，原因：

        前缀是**名字里的一段文本**，而名字来自客户端输入。任何能调
        `create_graph`/`update_graph` 的路径都能起一个叫 `[AP] xxx` 的图，
        于是前缀检查形同虚设，等于「谁写对了前缀谁就能改」。

        代价是：如果台账丢了（比如 data/ 被删）但网关上还有本工具建的图，
        这些图会被判成「非托管」而拒绝修改。这是**有意的取舍** ——
        宁可让用户手工确认一次，也不要留一个只看名字就放行的口子。
        """
        if allow_unmanaged:
            return
        if store.find_managed_by_gid(str(gid)) is not None:
            return
        raise LinkError(
            f"安全护栏拦截：中枢自动化 {gid}（{name or '未命名'}）不在本项目的托管台账里，"
            "拒绝修改。如果它确实是本工具建的，可能台账丢了 —— "
            "请到「自动化」页面确认，或手工在极客版后台操作。"
        )

    async def update_graph(
        self,
        gid: str,
        name: str,
        nodes: list[dict[str, Any]],
        *,
        enable: bool = True,
        managed_id: str = "",
        reason: str = "update",
        allow_unmanaged: bool = False,
        base_hash: str = "",
        allow_diverged: bool = False,
    ) -> dict[str, Any]:
        """更新一条已存在的自动化。

        `base_hash` 是「我取材时网关那张图长什么样」。写入前会重取一次现状比对：
        不一致说明**取材之后用户自己在极客版后台改过**，此时直接覆盖会静默抹掉
        用户的改动 —— 这是绝不能接受的（用户手建的规则优先）。
        默认抛错拒绝，调用方确认要覆盖时传 `allow_diverged=True`。
        """
        old_graph = await self.get_graph(gid)
        old_cfg = next((x for x in await self.get_graph_list() if str(x.get("id")) == str(gid)), None)
        old_name = str(((old_cfg or {}).get("userData") or {}).get("name") or name)
        self._check_managed_graph(gid, old_name, allow_unmanaged=allow_unmanaged)

        # ---- 版本基线比对：防止覆盖用户在这期间的手工改动 ----
        cur_hash = _sha(old_graph.get("nodes") or [])
        if base_hash and not allow_diverged and base_hash != cur_hash:
            raise LinkError(
                f"拒绝写入：自动化「{old_name}」在你打开它之后已被修改过"
                f"（网关现状 {cur_hash} ≠ 取材时 {base_hash}）。"
                f"为免覆盖你的手工改动，本次不执行。请刷新页面重新编辑。"
            )

        backup_id = store.create_backup(
            "gateway_graph",
            gid,
            {"id": gid, "nodes": old_graph.get("nodes") or [], "cfg": old_cfg or {"id": gid, "enable": bool(enable), "uiType": "test", "userData": {"name": name}}},
            managed_id=managed_id,
            reason=reason,
        )
        cfg = dict(old_cfg or {"id": gid, "uiType": "test"})
        cfg["id"] = str(gid)
        cfg["enable"] = bool(enable)
        cfg["userData"] = {**(cfg.get("userData") or {}), "name": name}
        body = {"id": str(gid), "nodes": nodes, "cfg": cfg}
        await self.try_call("setGraph", body, timeout=20.0)
        live = await self.get_graph(gid)
        ok = _sha(live.get("nodes") or []) == _sha(nodes)
        store.add_audit_log("system", "gateway_update_graph", "gateway_graph", str(gid), {"name": name, "ok": ok, "backup_id": backup_id})
        return {"gid": str(gid), "ok": ok, "backup_id": backup_id}

    async def set_graph_enabled(self, gid: str, enable: bool, *, managed_id: str = "", allow_unmanaged: bool = False) -> dict[str, Any]:
        graphs = await self.get_graph_list()
        cfg = next((x for x in graphs if str(x.get("id")) == str(gid)), None)
        if not cfg:
            raise LinkError(f"中枢网关找不到自动化 {gid}")
        old_name = str((cfg.get("userData") or {}).get("name") or "")
        self._check_managed_graph(gid, old_name, allow_unmanaged=allow_unmanaged)
        store.create_backup("gateway_cfg", gid, cfg, managed_id=managed_id, reason="before_toggle")
        new_cfg = dict(cfg)
        new_cfg["enable"] = bool(enable)
        await self.try_call("changeGraphConfig", new_cfg, timeout=15.0)
        return {"gid": str(gid), "enable": bool(enable)}

    async def delete_graph(self, gid: str, *, managed_id: str = "", allow_unmanaged: bool = False) -> dict[str, Any]:
        old_graph = await self.get_graph(gid)
        old_cfg = next((x for x in await self.get_graph_list() if str(x.get("id")) == str(gid)), None)
        old_name = str(((old_cfg or {}).get("userData") or {}).get("name") or "")
        self._check_managed_graph(gid, old_name, allow_unmanaged=allow_unmanaged)
        backup_id = store.create_backup(
            "gateway_graph",
            gid,
            {"id": gid, "nodes": old_graph.get("nodes") or [], "cfg": old_cfg or {}},
            managed_id=managed_id,
            reason="before_delete",
        )
        await self.try_call("deleteGraph", {"id": str(gid)}, timeout=15.0)
        store.add_audit_log("system", "gateway_delete_graph", "gateway_graph", str(gid), {"backup_id": backup_id})
        return {"gid": str(gid), "deleted": True, "backup_id": backup_id}


_MANAGER = GatewayManager()


def manager() -> GatewayManager:
    return _MANAGER
