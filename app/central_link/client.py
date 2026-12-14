"""小米中枢网关 / 极客版 CentralLink 客户端（passcode 方式）。

逐字节对齐前端 bundle `class Rr`（传输层）的握手状态机：

  open  ──▶ [1]  PROTOCOL_LIST  + JSON(["passcode"])
        ◀── [2]  SELECTED_PROTOCOL + {"protocol":"passcode"}
  （此时前端弹窗让用户输入 6 位码 → 对应我们的 /api/session/login）
        ──▶ [32] ECJPAKE_ROUND_ONE   = ECJPAKE.writeRoundOne()
        ◀── [32] ECJPAKE_ROUND_ONE(peer) → readRoundOne + writeRoundTwo
        ──▶ [33] ECJPAKE_ROUND_TWO
        ◀── [33] ECJPAKE_ROUND_TWO(peer) → readRoundTwo → key32
  #ye(key32)：
        J  = FrameCipher(key32[0:16], key32[16:24])          # 仅用于换钥阶段
        c24 = 随机 24B；TX = FrameCipher(c24[0:16], c24[16:24])
        ──▶ [3] SESSION_KEY_EXCHANGE = J.encrypt(c24)
        ◀── [3] SESSION_KEY_EXCHANGE → s24 = J.decrypt(...)
            RX = FrameCipher(s24[0:16], s24[16:24])
        session_established = True

  DATA：[5] + (TX|RX).crypt(deflateRaw + 4B LE 原文长度)
  RPC ：{"jsonrpc":"2.0","id":N,"method":"/api/<name>","params":...}，id 自增取模 2^32-1
  推送：method 以 "/push/" 开头

超时表（与 CIPHER_STEPS 一致）：protocol 5s / ecjpake r1 5s / r2 5s / key exchange 5s。
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import secrets
import socket
import ssl
import time
from typing import Any, Callable
from urllib.parse import urlparse

import websockets
from contextlib import suppress

from . import codec
from .cipher import FrameCipher
from .ecjpake import ECJPAKE

log = logging.getLogger("xgg.link")

DT_PROTOCOL_LIST = 1
DT_SELECTED_PROTOCOL = 2
DT_SESSION_KEY_EXCHANGE = 3
DT_ERROR = 4
DT_DATA = 5
DT_SERVER_PUB_KEY = 16
DT_ECJPAKE_R1 = 32
DT_ECJPAKE_R2 = 33

T_PROTOCOL = 6.0
T_ECJPAKE = 6.0
T_KEYEX = 6.0

# 实测：网关对空闲 TCP 约 60s 就发 FIN（直连、经代理都一样，是网关行为）。
# 所以必须持续有帧：WebSocket 层 ping 20s 一次，应用层 getDevList 25s 一次，
# 双保险留足余量。
PING_INTERVAL = 20.0
PING_TIMEOUT = 10.0


class LinkError(Exception):
    """连接/握手/RPC 层面的错误。"""


class PasscodeRejected(LinkError):
    """登录码错误或已过期（网关在密钥交换阶段拒绝）。"""


def _proxy_connect(host: str, port: int, proxy_url: str, timeout: float = 8.0) -> socket.socket:
    """用 HTTP CONNECT 在代理上开一条到 host:port 的隧道（阻塞版，放线程里跑）。

    存在的理由：容器（OrbStack/Docker Desktop）所在的虚拟网段碰不到家庭局域网，
    但能连宿主。所以让宿主上的代理（如 FlClash）代连，代理对 192.168.x 通常直连。
    """
    u = urlparse(proxy_url)
    ph = u.hostname or ""
    pp = u.port or (443 if u.scheme == "https" else 80)
    if not ph:
        raise LinkError(f"代理地址不合法：{proxy_url!r}")
    sock = socket.create_connection((ph, pp), timeout=timeout)
    try:
        if u.scheme == "https":
            # https 代理：必须先 TLS 到代理，再在 TLS 内发 CONNECT。
            # 反过来做（先明文 CONNECT）会把 Proxy-Authorization 明文撒出去，
            # 而且只接受 TLS 的代理会直接拒。
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=ph)
        req = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n"
        if u.username:
            cred = base64.b64encode(f"{u.username}:{u.password or ''}".encode()).decode()
            req += f"Proxy-Authorization: Basic {cred}\r\n"
        req += "\r\n"
        sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(2048)
            if not chunk:
                raise LinkError("代理在 CONNECT 阶段关闭了连接")
            buf += chunk
            if len(buf) > 8192:
                raise LinkError("代理响应头过长")
        status = buf.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        if " 200" not in status:
            raise LinkError(f"代理拒绝 CONNECT：{status[:120]}")
        sock.setblocking(False)
        return sock
    except Exception:
        sock.close()
        raise


def validate_host(host: str) -> str:
    """校验网关主机名/IP，防止代理 CONNECT CRLF 注入或非法 WS URL。"""
    h = str(host or "").strip()
    if not h:
        raise ValueError("网关地址不能为空")
    if any(ch.isspace() or ord(ch) < 32 or ch in "/\\@?#\"'<>" for ch in h):
        raise ValueError(f"网关地址包含非法字符：{h!r}")
    return h


class CentralLink:
    def __init__(self, host: str, port: int = 80, proxy: str = ""):
        self.host = validate_host(host)
        self.port = port
        self.proxy = (proxy or "").strip()
        self.ws: Any = None
        self.tx: FrameCipher | None = None      # 我方 → 网关
        self.rx: FrameCipher | None = None      # 网关 → 我方
        self.session_established = False
        self._rpc_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._send_lock = asyncio.Lock()
        self._sock: Any = None          # 代理 socket，websockets 接管前归我们管
        self._reader: asyncio.Task | None = None
        self._closed_by_us = False
        self.connected_at: float | None = None
        self.last_rx_at: float | None = None
        self.on_push: Callable[[str, Any], None] | None = None
        self.on_disconnect: Callable[[str], None] | None = None
        self.proto_info: dict[str, Any] = {}

    @property
    def url(self) -> str:
        return f"ws://{self.host}:{self.port}/centrallinkws/"

    @property
    def connected(self) -> bool:
        return bool(self.session_established and self.ws is not None)

    # ------------------------------------------------------------------ 握手
    async def connect(self, passcode: str) -> None:
        self._closed_by_us = False
        try:
            if self.proxy:
                # 代理 socket 是在线程里建的。connect 若在这两步之间被取消，
                # 线程仍在跑、它返回的 socket 没人接管，也永远不会关。
                # 所以拿到 socket 后先记到 self._sock，任何后续失败都在 except 关掉。
                sock = await asyncio.get_running_loop().run_in_executor(
                    None, _proxy_connect, self.host, self.port, self.proxy
                )
                self._sock = sock
                try:
                    self.ws = await websockets.connect(
                        self.url, sock=sock, max_size=None,
                        ping_interval=PING_INTERVAL, ping_timeout=PING_TIMEOUT,
                        open_timeout=8, close_timeout=3,
                    )
                except BaseException:
                    self._sock = None
                    with suppress(Exception):
                        sock.close()
                    raise
            else:
                self.ws = await websockets.connect(
                    self.url, max_size=None,
                    ping_interval=PING_INTERVAL, ping_timeout=PING_TIMEOUT,
                    open_timeout=8, close_timeout=3,
                )
        except LinkError:
            raise
        except Exception as exc:  # noqa: BLE001
            # 走到这里说明 ws 没建起来，若有未接管的代理 socket 必须关掉
            if self._sock is not None:
                with suppress(Exception):
                    self._sock.close()
                self._sock = None
            raise LinkError(f"连不上网关 WebSocket {self.url}: {exc}") from exc
        self._sock = None       # websockets 已接管，关它不归我们管
        try:
            await self._handshake(passcode)
        except BaseException:
            await self._hard_close()
            raise
        self.session_established = True
        self.connected_at = time.time()
        self.last_rx_at = time.time()
        self._reader = asyncio.create_task(self._reader_loop(), name="centrallink-reader")
        log.info("secure session established with %s", self.host)

    async def _recv(self, timeout: float) -> tuple[int, bytes]:
        try:
            raw = await asyncio.wait_for(self.ws.recv(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise LinkError(f"等待网关帧超时（{timeout}s）") from exc
        if isinstance(raw, str):
            raise LinkError("网关发来文本帧（协议要求二进制）")
        if not raw:
            raise LinkError("网关发来空帧")
        return raw[0], bytes(raw[1:])

    async def _send(self, dt: int, body: bytes) -> None:
        await self.ws.send(bytes([dt]) + body)

    async def _handshake(self, passcode: str) -> None:
        await self._send(DT_PROTOCOL_LIST, json.dumps(["passcode"]).encode())
        dt, body = await self._recv(T_PROTOCOL)
        if dt == DT_ERROR:
            raise LinkError("网关拒绝协议协商（ERROR 帧）")
        if dt != DT_SELECTED_PROTOCOL:
            raise LinkError(f"期望 SELECTED_PROTOCOL(2)，实收 {dt}")
        try:
            _pi = json.loads(body.decode() or "{}")
        except Exception:  # noqa: BLE001
            _pi = {}
        # json.loads 可以合法返回 list / str / null；不校验的话下面 .get 直接崩
        self.proto_info = _pi if isinstance(_pi, dict) else {}
        if self.proto_info.get("protocol") != "passcode":
            raise LinkError(
                f"网关要求的方式是 {self.proto_info.get('protocol')!r}，本工具只走 passcode"
            )

        ctx = ECJPAKE("client", passcode)
        await self._send(DT_ECJPAKE_R1, ctx.write_round_one())
        dt, body = await self._recv(T_ECJPAKE)
        if dt == DT_ERROR:
            # 实测：6 位码不正确/已过期时，网关在读到我方 R1 后立刻回一个空 body 的
            # ERROR(4)。同样的行为在官方极客版页面上表现为「登录码错误，请重新获取登录码」。
            raise PasscodeRejected("登录码错误或已过期。请到米家 App → 中枢网关 → 设置 → 局域网控制 里查看 6 位登录码，重新填写")
        if dt != DT_ECJPAKE_R1:
            raise LinkError(f"期望 ECJPAKE_ROUND_ONE(32)，实收 {dt}")
        ctx.read_round_one(body)
        await self._send(DT_ECJPAKE_R2, ctx.write_round_two())
        dt, body = await self._recv(T_ECJPAKE)
        if dt == DT_ERROR:
            raise PasscodeRejected("登录码错误或已过期。请到米家 App → 中枢网关 → 设置 → 局域网控制 里查看 6 位登录码，重新填写")
        if dt != DT_ECJPAKE_R2:
            raise LinkError(f"期望 ECJPAKE_ROUND_TWO(33)，实收 {dt}")
        try:
            key = ctx.read_round_two(body)
        except ValueError as exc:
            raise PasscodeRejected(f"登录码校验失败：{exc}") from exc

        stage = FrameCipher(key[0:16], key[16:24])
        mine = secrets.token_bytes(24)
        self.tx = FrameCipher(mine[0:16], mine[16:24])
        await self._send(DT_SESSION_KEY_EXCHANGE, stage.encrypt(mine))
        dt, body = await self._recv(T_KEYEX)
        if dt == DT_ERROR:
            raise PasscodeRejected("网关在换钥阶段拒绝（登录码错误或已过期）")
        if dt != DT_SESSION_KEY_EXCHANGE:
            raise LinkError(f"期望 SESSION_KEY_EXCHANGE(3)，实收 {dt}")
        try:
            peer = stage.decrypt(body)
        except Exception as exc:  # noqa: BLE001
            raise PasscodeRejected(f"换钥帧解密失败，通常意味着登录码不匹配：{exc}") from exc
        if len(peer) != 24:
            raise LinkError(f"换钥帧长度异常：{len(peer)}")
        self.rx = FrameCipher(peer[0:16], peer[16:24])

    # ------------------------------------------------------------- 收发循环
    def _down_reason(self) -> str:
        """断线原因分类：把 websockets 的裸状态换成能直接判断下一步的话。"""
        code = getattr(self.ws, "close_code", None)
        rsn = (getattr(self.ws, "close_reason", "") or "").strip()
        if code == 1006:
            return "TCP 被对端/中间链路直接掐断（1006，没有 close 帧）"
        if code == 1000:
            return f"网关正常关闭（1000 {rsn}）"
        if code == 1001:
            return f"网关侧离开（1001 {rsn}）"
        if code in (1002, 1003, 1007, 1009, 1011):
            return f"协议层被拒（{code} {rsn}）"
        if code == 1012 or code == 1013 or code == 1014:
            return f"服务端重启/过载（{code} {rsn}）"
        if code:
            return f"WebSocket 关闭（{code} {rsn}）"
        return rsn or "连接关闭（无 close 帧）"

    async def _reader_loop(self) -> None:
        me = asyncio.current_task()
        reason = "reader-exit"
        try:
            async for raw in self.ws:
                if isinstance(raw, str) or not raw:
                    continue
                self.last_rx_at = time.time()
                dt, body = raw[0], bytes(raw[1:])
                if dt == DT_DATA:
                    self._on_data(body)
                elif dt == DT_ERROR:
                    log.warning("网关 ERROR 帧：%r", body[:120])
        except asyncio.CancelledError:
            reason = "cancelled"
            raise
        except Exception as exc:  # noqa: BLE001
            reason = f"{type(exc).__name__}: {exc}"
        finally:
            # 重连时旧 reader 可能在新会话建好之后才跑到 finally。若不认领自己，
            # 它会把新会话的 session_established 置 False、清掉新会话的 _pending、
            # 还会触发一次假的 on_disconnect（表现为「刚连上就掉」）。
            if self._reader is not me:
                log.info("旧的 reader 退出（已被新会话取代），不触碰当前状态")
                return
            self.session_established = False
            if self.ws is not None:
                reason = f"{reason}；{self._down_reason()}"
            log.warning("连接断开：%s", reason)
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(LinkError(f"连接断开（{reason}）"))
            self._pending.clear()
            if not self._closed_by_us and self.on_disconnect:
                try:
                    self.on_disconnect(reason)
                except Exception:  # noqa: BLE001
                    log.exception("on_disconnect 回调异常")

    def _on_data(self, body: bytes) -> None:
        if not self.rx:
            return
        try:
            msg = codec.decode(self.rx.decrypt(body))
        except Exception as exc:  # noqa: BLE001
            log.warning("DATA 帧解密/解压失败：%s", exc)
            return
        # json.loads 可以合法返回 list/数字/字符串；不校验的话 msg.get 直接抛
        # AttributeError，被 reader 外层 except 捕获 → 整条连接被误判断开重连。
        if not isinstance(msg, dict):
            log.warning("DATA 帧载荷不是 JSON 对象：%r", msg)
            return
        mid = msg.get("id")
        if isinstance(mid, int) and ("result" in msg or "error" in msg):
            fut = self._pending.pop(mid, None)
            if fut and not fut.done():
                if "error" in msg:
                    fut.set_exception(LinkError(json.dumps(msg["error"], ensure_ascii=False)))
                else:
                    fut.set_result(msg.get("result"))
            return
        method = msg.get("method")
        if isinstance(method, str) and method.startswith("/push/") and self.on_push:
            try:
                self.on_push(method[len("/push/"):], msg.get("params"))
            except Exception:  # noqa: BLE001
                log.exception("push handler 异常")

    # ------------------------------------------------------------------ RPC
    async def call(self, name: str, params: Any = None, timeout: float = 6.0) -> Any:
        if not self.session_established or not self.tx:
            raise LinkError("安全会话尚未建立")
        self._rpc_id = (self._rpc_id + 1) % 0xFFFFFFFF
        rid = self._rpc_id
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        payload = {
            "jsonrpc": "2.0",
            "id": rid,
            "method": f"/api/{name}",
            "params": params if params is not None else {},
        }
        try:
            async with self._send_lock:
                frame = self.tx.encrypt(codec.encode(payload))
                await self._send(DT_DATA, frame)
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise LinkError(f"{name} 调用超时（{timeout}s）") from exc
        except BaseException:
            # 发送失败 / 调用方取消 / 连接断开都要把 rid 摘掉。
            # 只在 TimeoutError 分支 pop 的话，其余路径会永远留下一个
            # 没有结果可写的 future（等待方永久挂住，且 _pending 只增不减）。
            self._pending.pop(rid, None)
            raise
        finally:
            self._pending.pop(rid, None)

    async def ping(self) -> bool:
        try:
            await self.call("getDevList", {}, timeout=8)
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("保活探测失败：%s", exc)
            return False

    def _fail_pending(self, exc: BaseException) -> None:
        """把所有在等的 RPC 以 exc 结束并清空，避免调用方永久挂住。"""
        pending, self._pending = self._pending, {}
        for fut in pending.values():
            if not fut.done():
                fut.set_exception(exc)

    async def _hard_close(self) -> None:
        self.session_established = False
        # 先把挂着的 RPC 全部失败掉：否则调用方会一直等一个永远不会来的结果，
        # 而 reader 的 finally 里「旧 reader 认领自己」的检查会跳过清理
        # （因为 self._reader 已经被置 None）。
        self._fail_pending(RuntimeError("连接已关闭"))
        task, self._reader = self._reader, None
        if task and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task          # 必须等它退完，否则 finally 会和下个会话竞争
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:  # noqa: BLE001
                pass
        self.ws = None
        # websockets 接管前的代理 socket 仍归我们管（取消/超时路径会留下它）
        if self._sock is not None:
            with suppress(Exception):
                self._sock.close()
            self._sock = None
        self.tx = self.rx = None

    async def close(self) -> None:
        self._closed_by_us = True
        await self._hard_close()
        log.info("CentralLink 已主动关闭")
