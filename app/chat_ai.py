"""聊天用流式 AI 客户端：OpenAI 兼容 + 原生 tool_calls。

为什么单开一个模块而不是扩展 ai.py：
ai.py 的 `complete()` 是一次性调用，够 planner 用，但聊天要「边生成边显示」。
而流式一旦做错就会出现 xgg 项目里那类「聊着聊着没反馈」的故障，
所以这里的每个超时参数都是**按实测踩坑反推出来的**，不是拍脑袋：

1. `_IDLE_TIMEOUT`（相邻两个事件的最大静默）
   上游卡住时表现为「一个 token 都不来」。httpx 的 read timeout 对上游持续发
   SSE 心跳行（`: ping` / 空 choice）的情况**永不触发**，`aiter_lines()` 会一直挂着。
   实测 xgg 有会话挂着 315 秒、前端永远转圈。所以必须在循环里自己记墙钟。

2. `_WALL_TIMEOUT`（整段响应的上限）
   上游可能持续吐心跳却永不发 `[DONE]`。只有 idle 超时不够。

3. 空流重试
   实测同一条输入重复请求，上游返回不稳定：有时 text、有时 tool_calls、有时
   **两条都没有**（空流）。空流必须重试，否则前端收到一条空白气泡。

4. 长上下文吐空流
   实测上下文总字符超 ~90K 时上游大概率直接空流。所以上层要做上下文裁剪，
   光重试同一份超长上下文等于空转。
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, AsyncIterator

import httpx

from . import config

log = logging.getLogger("autopilot.chat_ai")

# 相邻事件最大静默（秒）。上游卡住时尽早中止，让上层拿已有数据收尾。
_IDLE_TIMEOUT = 25.0
# 整段流式响应墙钟上限（秒）。
_WALL_TIMEOUT = 150.0


class ChatAIError(Exception):
    """聊天模型调用层的错误（消息直接给用户看，要说人话）。"""


def _detail(exc: BaseException) -> str:
    """httpx 有些异常 str() 是空串，必须把类型名带上，否则日志里只剩「AI 请求失败：」。"""
    s = str(exc).strip()
    return s or repr(exc)


class ChatAI:
    def __init__(self, override: dict[str, Any] | None = None) -> None:
        saved = config.load().get("ai") or {}
        merged = dict(saved)
        if override:
            for k, v in override.items():
                if v is not None and str(v).strip() != "":
                    merged[k] = v
        self._cfg = merged

    # ---------------------------------------------------------------- 基础属性
    @property
    def base_url(self) -> str:
        raw = str(self._cfg.get("base_url") or "https://api.openai.com/v1").strip().rstrip("/")
        return raw or "https://api.openai.com/v1"

    @property
    def api_key(self) -> str:
        return str(self._cfg.get("api_key") or "").strip()

    @property
    def model(self) -> str:
        return str(self._cfg.get("model") or "gpt-4o-mini").strip()

    @property
    def timeout(self) -> float:
        return float(self._cfg.get("timeout") or 180.0)

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def _url(self, path: str) -> str:
        base = self.base_url
        return f"{base}{path}" if base.endswith("/v1") else f"{base}/v1{path}"

    def require_key(self) -> None:
        proto = str(self._cfg.get("protocol") or "openai").strip().lower()
        if proto and proto != "openai":
            raise ChatAIError(
                f"「问 AI」当前仅支持 OpenAI 兼容协议（当前配置为 {proto}）。"
                "请在「系统设置」把协议切回 OpenAI 兼容接口后再试。"
            )
        if self.api_key:
            return
        # 本地代理（如 localhost / 127.0.0.1 / host.docker.internal / Ollama）允许免 Key
        from urllib.parse import urlparse
        host = (urlparse(self.base_url).hostname or "").lower()
        if host in ("127.0.0.1", "localhost", "::1", "host.docker.internal"):
            return
        raise ChatAIError("还没配置 AI API Key。请到「系统设置」里填好 Base URL、Key 和模型名后再来聊天。")

    # ---------------------------------------------------------------- 流式 + 工具
    async def stream_events(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        temperature: float = 0.3,
        max_tokens: int = 4096,
    ) -> AsyncIterator[dict[str, Any]]:
        """流式产出结构化事件。

        事件形状：
          {"type": "text", "text": str}
          {"type": "tool_calls", "calls": [{"id","name","arguments"}]}
          {"type": "empty"}            —— 这一轮上游啥也没给（上层据此重试）
        """
        self.require_key()
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        # tool_calls 是按下标分片下发的：id/name 只在首片给全，arguments 一片片拼。
        buf: dict[int, dict[str, Any]] = {}
        got_any = False

        try:
            # ⚠️ read timeout 必须跟 _IDLE_TIMEOUT 对齐，不能沿用 self.timeout（90s）。
            #
            # 否则上游静默时 `aiter_lines()` 会一直阻塞到 90 秒才抛，
            # 而下面那个 25 秒的空闲判断**根本没机会执行** —— 它只在收到新行时才检查。
            # 用户感受就是「卡住两分钟才报错」，而不是「25 秒就告诉我上游卡了」。
            _tmo = httpx.Timeout(
                connect=15.0, read=_IDLE_TIMEOUT, write=15.0, pool=15.0
            )
            async with httpx.AsyncClient(timeout=_tmo) as cli:
                async with cli.stream(
                    "POST", self._url("/chat/completions"), headers=self._headers(), json=payload
                ) as r:
                    if r.status_code >= 400:
                        body = (await r.aread()).decode("utf-8", "replace")
                        raise ChatAIError(self._explain_http(r.status_code, body))
                    t0 = time.monotonic()
                    last_ev = t0
                    n_ev = 0
                    async for line in r.aiter_lines():
                        now = time.monotonic()
                        if now - t0 > _WALL_TIMEOUT:
                            raise ChatAIError(
                                f"模型响应超过 {_WALL_TIMEOUT:.0f} 秒还没结束，已中止"
                                f"（收到 {n_ev} 个事件）。可以换个更快的模型再试。"
                            )
                        if now - last_ev > _IDLE_TIMEOUT:
                            raise ChatAIError(
                                f"模型 {_IDLE_TIMEOUT:.0f} 秒没有任何输出，疑似上游卡住，已中止。"
                                "请重发一次，或在设置里换个模型。"
                            )
                        # ⚠️ 只在收到**有效数据**时才算「活着」。
                        #
                        # 原来无条件 `last_ev = now`，连空行、`: ping` 心跳都算一次，
                        # 于是上游只发心跳不发内容时，25 秒空闲检测永远不会触发 ——
                        # 用户看到的是「一直在转圈，什么都不出来」。
                        if not line or not line.startswith("data:"):
                            continue
                        chunk = line[5:].strip()
                        if not chunk:
                            continue
                        n_ev += 1
                        last_ev = now
                        if chunk == "[DONE]":
                            break
                        try:
                            obj = json.loads(chunk)
                        except json.JSONDecodeError:
                            continue
                        try:
                            delta = obj["choices"][0]["delta"] or {}
                        except (KeyError, IndexError, TypeError):
                            continue
                        text = delta.get("content")
                        if text:
                            got_any = True
                            yield {"type": "text", "text": text}
                        for tc in delta.get("tool_calls") or []:
                            if not isinstance(tc, dict):
                                continue
                            got_any = True
                            idx = int(tc.get("index") or 0)
                            slot = buf.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                            if tc.get("id"):
                                slot["id"] = tc["id"]
                            fn = tc.get("function") or {}
                            if fn.get("name"):
                                slot["name"] += fn["name"]
                            if fn.get("arguments"):
                                slot["arguments"] += fn["arguments"]
        except ChatAIError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ChatAIError(f"调用模型失败（{type(exc).__name__}）：{_detail(exc)}") from exc

        calls = [buf[k] for k in sorted(buf) if buf[k].get("name")]
        if calls:
            yield {"type": "tool_calls", "calls": calls}
        elif not got_any:
            yield {"type": "empty"}

    @staticmethod
    def _explain_http(status: int, body: str) -> str:
        """把上游的英文错误翻成能让用户照着做的话。"""
        snippet = (body or "").strip()[:300]
        low = snippet.lower()
        if status == 401:
            return "AI Key 无效或已过期（401）。请到「系统设置」重新填写 API Key。"
        if status == 403:
            return f"AI 服务拒绝访问（403）：{snippet}"
        if status == 404:
            return f"模型不存在或接口地址不对（404）：{snippet}。请检查「模型名称」和「API Base URL」。"
        if status == 429:
            return "AI 额度用完或被限流（429）。请稍后再试，或在设置里换一个模型。"
        if status >= 500:
            return f"AI 服务端错误（{status}）：{snippet}"
        if "context" in low or "too long" in low or "maximum" in low:
            return f"上下文太长，超出模型上限：{snippet}"
        return f"AI 接口返回 HTTP {status}：{snippet}"

    # ---------------------------------------------------------------- 非流式（收尾用）
    async def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float = 0.1,
        max_tokens: int = 2048,
    ) -> str:
        """一次性取完整回复。只在「强制收尾」这种不需要流式的场景用。"""
        self.require_key()
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as cli:
                r = await cli.post(
                    self._url("/chat/completions"), headers=self._headers(), json=payload
                )
                if r.status_code >= 400:
                    raise ChatAIError(self._explain_http(r.status_code, r.text[:400]))
                data = r.json()
        except ChatAIError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ChatAIError(f"调用模型失败（{type(exc).__name__}）：{_detail(exc)}") from exc
        try:
            return str(data["choices"][0]["message"]["content"] or "").strip()
        except (KeyError, IndexError, TypeError) as exc:
            raise ChatAIError(f"模型返回结构异常：{json.dumps(data)[:300]}") from exc
