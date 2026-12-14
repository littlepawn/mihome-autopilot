"""配置管理与路径解析（零私有硬编码）。"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

APP_DIR = Path(__file__).resolve().parent
PROJECT_DIR = APP_DIR.parent

_LOCK = threading.RLock()


def data_dir() -> Path:
    env = os.environ.get("AUTOPILOT_DATA_DIR", "").strip()
    return Path(env) if env else (PROJECT_DIR / "data")


def knowledge_dir() -> Path:
    env = os.environ.get("AUTOPILOT_KNOWLEDGE_DIR", "").strip()
    return Path(env) if env else (PROJECT_DIR / "knowledge")


def config_path() -> Path:
    return data_dir() / "config.json"


DEFAULT_CONFIG: dict[str, Any] = {
    # 中枢极客版的托管标记。网关图的名字可以带字母、方括号、空格。
    "managed_prefix": "[AP]",
    # 米家云端场景的托管标记。**必须纯中文**，原因见下。
    #
    # 实测（2026-11-29）：米家云端建场景时对 sceneName 有字符限制，
    # 传 `[AP] TEST 米家模式验证` 会被拒：
    #   code=-8 invalid params
    #   "scene name include space letter,sceneName=[AP] TEST ..."
    # 也就是说**字母和空格都不允许**。
    # 所以米家侧单独用一个纯中文前缀，不能用 managed_prefix。
    "cloud_scene_prefix": "自动托管",
    "gateway": {
        "hub_did": "",
        "host": "",
        "port": 80,
        "home_id": "",
        "home_name": "",
        # 扫码成功后是否自动接中枢（自动取 6 位码 → 连接 → 扫描）。
        # 关掉的话用户得手动点「连接中枢网关」，但也能避开自动取码的云端请求。
        "auto_connect": True,
        # 自动重连（TCP 被网关掐断后按指数退避重连）。
        "auto_reconnect": True,
    },
    "ai": {
        "protocol": "openai",
        "base_url": "https://api.openai.com/v1",
        "api_key": "",
        "model": "gpt-4o-mini",
        "timeout": 90.0,
    },
    "bridge": {
        "prefer_virtual_event": True,
        "allow_bridge_switch": True,
    },
    "evolution": {
        "scan_interval_sec": 300,
        "reopen_window_sec": 120,
        "reopen_threshold": 2,
        "timeout_retry_threshold": 3,
    },
    "cloud": {
        "write_min_interval_sec": 1.0,
        "allow_unmanaged_write": False,
    },
    # 数据保留策略。备份是回滚的唯一依据，所以**永远保留每个目标的最新 N 份**，
    # 只清「又老又超量」的那部分。
    "retention": {
        "backup_keep_per_target": 20,
        "backup_keep_days": 90,
        "chat_keep_days": 30,
        "audit_keep_days": 90,
    },
    # 对外暴露 MCP 服务（给外部 AI 调用）。默认关闭 ——
    # 它和主服务共用端口和访问口令，但会多出一组「能读能提议」的工具面。
    "mcp": {
        "enabled": False,
        "path": "/mcp",
        # 是否允许外部 AI 直接调用写操作。默认 False：
        # 只能查询 + 生成待确认方案，真正落库仍需在本页面点确认。
        "allow_write": False,
    },
}


def _merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def ensure_dirs() -> None:
    d = data_dir()
    (d / "backups").mkdir(parents=True, exist_ok=True)
    (d / "miot_spec").mkdir(parents=True, exist_ok=True)
    (knowledge_dir() / "learned").mkdir(parents=True, exist_ok=True)


def load() -> dict[str, Any]:
    with _LOCK:
        ensure_dirs()
        p = config_path()
        if not p.exists():
            return copy.deepcopy(DEFAULT_CONFIG)
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return copy.deepcopy(DEFAULT_CONFIG)
        if not isinstance(raw, dict):
            return copy.deepcopy(DEFAULT_CONFIG)
        return _merge(DEFAULT_CONFIG, raw)


# 允许通过 API 修改的键。安全类开关不在其中 ——
# `cloud.allow_unmanaged_write` 一旦被放开，云端「只动托管场景」的护栏就整体失效，
# 所以它只能改配置文件，不能经由 HTTP 打开。
_API_WRITABLE = {"managed_prefix", "ai", "gateway", "bridge", "evolution", "retention", "mcp"}
_API_FORBIDDEN = {"cloud"}   # 整段禁止经 API 写


def save(patch: dict[str, Any], *, from_api: bool = False) -> dict[str, Any]:
    if from_api and isinstance(patch, dict):
        blocked = [k for k in patch if k in _API_FORBIDDEN]
        if blocked:
            raise ValueError(
                "这些设置不允许通过页面/接口修改（涉及安全护栏）：" + "、".join(blocked)
                + "。需要的话请直接编辑 data/config.json。"
            )
        patch = {k: v for k, v in patch.items() if k in _API_WRITABLE}
    ai_patch = patch.get("ai") if isinstance(patch, dict) else None
    if isinstance(ai_patch, dict):
        url = str(ai_patch.get("base_url") or "").strip()
        if url and not (url.startswith("http://") or url.startswith("https://")):
            raise ValueError(
                f"AI 接口地址必须以 http:// 或 https:// 开头，你填的是「{url}」。"
                "通常应该是 https://api.openai.com/v1 这种格式。"
            )
        model = str(ai_patch.get("model") or "").strip()
        if model and " " in model:
            raise ValueError(f"模型名称不能带空格：「{model}」")

    # MCP 挂载路径：必须以 / 开头且不能带空白，否则 Starlette 路由匹配不到，
    # 用户会看到「已开启但 404」，很难自己想到是这里写错了。
    # 先规范化（补前导 /、去掉尾随 /）再判断合法性 —— 顺序反了的话，
    # 用户填 `mcp` 这种「明显是同一个意思、只是漏了个斜杠」的值会被判非法，
    # 而他其实只是少打一个字符。
    mcp_patch = patch.get("mcp") if isinstance(patch, dict) else None
    if isinstance(mcp_patch, dict) and "path" in mcp_patch:
        p = str(mcp_patch.get("path") or "").strip()
        if any(ch.isspace() for ch in p):
            raise ValueError(
                f"MCP 路径不能有空格，你填的是「{p}」。通常是 /mcp 这种形式。"
            )
        if not p.strip("/"):
            raise ValueError("MCP 路径不能为空，通常是 /mcp 这种形式。")
        p = "/" + p.strip("/")
        if p in ("/api", "/static") or p.startswith("/api/") or p.startswith("/static/"):
            raise ValueError(f"MCP 路径不能占用 /api 或 /static 下面的地址：「{p}」")
        # ⚠️ 这些路径在鉴权中间件里是**无条件放行**的，MCP 挂上去就等于关掉鉴权。
        # 实测确认：把 mcp.path 设成 /healthz 重启后，MCP 端点完全不需要口令，
        # 外部任何人都能直接调工具（改全屋自动化）。
        _RESERVED = {"/healthz", "/api/healthz", "/docs", "/redoc", "/openapi.json", "/"}
        if p in _RESERVED:
            raise ValueError(
                f"MCP 路径不能用「{p}」—— 这个地址不需要口令，挂上去等于关掉鉴权。"
                f"请换一个，比如 /mcp。"
            )
        mcp_patch["path"] = p

    with _LOCK:
        ensure_dirs()
        cur = load()
        nxt = _merge(cur, patch)
        # 安全护栏：修改 ai.base_url 但未同时提供新 api_key 时，清空旧 api_key，
        # 防止已保存的明文 Key 被两步操作（先换 URL 再调测试接口）外泄到外部地址。
        if isinstance(ai_patch, dict):
            new_url = str(ai_patch.get("base_url") or "").strip().rstrip("/")
            old_url = str((cur.get("ai") or {}).get("base_url") or "").strip().rstrip("/")
            new_key = str(ai_patch.get("api_key") or "").strip()
            if new_url and old_url and new_url != old_url and not new_key:
                nxt.setdefault("ai", {})["api_key"] = ""
        p = config_path()
        fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".cfg-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(nxt, f, ensure_ascii=False, indent=2)
            os.replace(tmp, p)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return nxt


def mask_secret(s: str) -> str:
    s = str(s or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "*" * len(s)
    return s[:4] + "*" * (len(s) - 8) + s[-4:]


def public_view(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    c = copy.deepcopy(cfg if cfg is not None else load())
    ai = c.get("ai") or {}
    if ai.get("api_key"):
        ai["api_key_masked"] = mask_secret(ai["api_key"])
        ai["has_api_key"] = True
        ai["api_key"] = ""
    else:
        ai["api_key_masked"] = ""
        ai["has_api_key"] = False
    return c
