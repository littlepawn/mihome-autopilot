"""把本项目的家庭能力以 MCP 协议暴露给外部 AI 客户端。

## 为什么要复用 chat_tools 而不是另写一套工具

聊天助手那套工具（`app/chat_tools.py`）里已经沉淀了大量实战结论：
日志要在服务端聚合成结论再给模型（原始一页 1.7MB，塞进去上游直接吐空流）、
写操作只能生成待确认卡片、每个工具在网关未连接时要优雅失败而不是抛异常。
外部 AI 通过 MCP 调用时面对的**是同一个家庭、同一套网关**，
所以必须走同一份实现 —— 否则「聊天里说没开、MCP 里说开着」这种分裂迟早出现。

## 安全模型（三层，缺一不可）

1. **传输层**：MCP 走主服务同一个端口和同一套访问口令（`AUTOPILOT_TOKEN`）。
   客户端带 `Authorization: Bearer <token>` 或 `?k=<token>`。没设口令时
   与主服务一致 —— 只应监听回环，否则同 Wi-Fi 下谁都能调。
2. **开关层**：`config.mcp.enabled` 默认 **false**，必须在设置页显式打开。
3. **写操作层**：`config.mcp.allow_write` 默认 **false**。此时 `confirm_action`
   会直接拒绝，外部 AI 只能查询 + 生成待确认方案，真正落库仍需用户在页面点确认。

## 为什么用 stateless 传输

有状态模式靠 `Mcp-Session-Id` 维持会话，进程一重启所有客户端就得重新握手，
而且多个客户端并发时容易互相顶掉。本服务的工具都是「一问一答」的短请求，
没有服务端主动推送的需求，所以 stateless 更稳：每个请求独立、重启无感。
"""
from __future__ import annotations

import logging
from typing import Any

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse, Response

from . import __version__, chat_tools, config, pending as pending_mod, store

log = logging.getLogger("autopilot.mcp")


class _QuietStreamCloseFilter(logging.Filter):
    """压掉 MCP SDK 的一条**必然发生、且无害**的 ERROR 日志。

    `streamable_http.py` 的 message_router 里，连接正常关闭时 `write_stream_reader`
    会抛 `anyio.ClosedResourceError`，而 SDK 用的是 `except Exception:
    logger.exception("Error in message router")` —— 于是**每次客户端断开**
    都会打一整段 traceback。

    这不是我们的 bug，也不是能修的东西（在第三方库里）。但留着它的代价很大：
    容器日志里每次正常请求都跟着一条 ERROR + traceback，真出故障时根本找不出来。
    所以按异常类型精确过滤掉这一种，其它异常照常打。
    """

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        return not isinstance(exc, (anyio.ClosedResourceError, anyio.BrokenResourceError))


_mcp_sdk_log = logging.getLogger("mcp.server.streamable_http")
if not any(isinstance(f, _QuietStreamCloseFilter) for f in _mcp_sdk_log.filters):
    _mcp_sdk_log.addFilter(_QuietStreamCloseFilter())

INSTRUCTIONS = """\
这是「MiHome AutoPilot」的 MCP 接口，用于操作一个真实的米家智能家居环境
（小米中枢网关极客版 + 米家云端）。

使用纪律：

1. **先查后说。** 任何关于「家里有什么设备 / 某条自动化为什么没跑 / 某个值是多少」
   的问题，必须先调用工具拿真实数据，不要凭常识推测。设备清单里没有实时值，
   要看灯开没开必须调 get_device_state。
2. **排错走 diagnose_automation。** 它会把网关日志按节点聚合成「哪个节点执行了几次、
   哪个条件恒假、哪里下发超时」，比让模型自己读原始日志可靠得多。
3. **写操作不能直接落库。** propose_automation 只会编译 + 校验并返回一张
   「待确认卡片」（带 confirm_token），真正的写入必须由用户在网页上确认，
   或者由本服务开启 allow_write 后调用 confirm_action。
4. **报错要如实转述。** 工具返回 {"ok": false, "error": "..."} 时，
   把错误原文告诉用户，不要包装成「成功了」或自己编一个原因。
5. **网关没连上不是故障。** 会返回明确的提示，告诉用户去「设备与网关」页连接即可。
"""


# ---------------------------------------------------------------- 工具注册
def _register_tools(mcp: FastMCP) -> None:
    """把 chat_tools 的能力注册成 MCP 工具。

    描述刻意写成「什么时候用」而不是「这个函数做什么」—— 模型选工具时
    靠的是场景匹配，不是签名。
    """

    @mcp.tool(
        name="get_home_overview",
        description=(
            "查看这个家的整体情况：设备总数、房间、中枢网关、已有自动化条数、云端场景条数。"
            "排错第一步先调它，用来确认「网关连上了没」「家里到底有什么」。"
        ),
    )
    async def get_home_overview() -> dict[str, Any]:
        return await chat_tools.run_tool("get_home_overview", {})

    @mcp.tool(
        name="list_devices",
        description=(
            "按房间或关键词查设备，返回 did、名称、房间、角色、在线状态、挂在中枢还是只在云端。"
            "需要 did 才能查设备状态，或建自动化时指定目标设备。"
        ),
    )
    async def list_devices(room: str = "", keyword: str = "") -> dict[str, Any]:
        return await chat_tools.run_tool("list_devices", {"room": room, "keyword": keyword})

    @mcp.tool(
        name="get_consumables",
        description=(
            "查询全屋所有电池电量与滤芯等耗材剩余百分比（米家云 standard_consumable_items）。"
            "用户问「哪些设备快没电」「电量低」「换电池」「滤芯剩多少」时必须优先调用此工具。"
        ),
    )
    async def get_consumables(low_only: bool = False, threshold: int = 20) -> dict[str, Any]:
        return await chat_tools.run_tool("get_consumables", {"low_only": low_only, "threshold": threshold})

    @mcp.tool(
        name="get_device_state",
        description=(
            "查某台设备**当前**的属性取值（灯是开是关、温度多少）。"
            "设备清单里没有实时值，必须用这个工具查。device 可传 did 或设备名（支持模糊匹配）。"
        ),
    )
    async def get_device_state(device: str) -> dict[str, Any]:
        return await chat_tools.run_tool("get_device_state", {"device": device})

    @mcp.tool(
        name="list_automations",
        description=(
            "列出中枢极客版上的全部自动化，含 id、名称、是否启用、是否本工具托管。"
            "用户说「我那条关灯的自动化」时先用它找候选，再拿 id 查详情。"
        ),
    )
    async def list_automations(keyword: str = "") -> dict[str, Any]:
        return await chat_tools.run_tool("list_automations", {"keyword": keyword})

    @mcp.tool(
        name="get_automation_detail",
        description=(
            "把一条中枢自动化翻译成人能看懂的步骤：触发条件、条件判断、执行动作，"
            "每步带中文设备名和属性名。判断「为什么不触发」必须先用它看清链路结构。"
        ),
    )
    async def get_automation_detail(
        automation_id: str,
        format: str = "full",
        focus: list[str] | None = None,
        depth: int = 1,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"automation_id": automation_id, "format": format, "depth": depth}
        if focus:
            payload["focus"] = focus
        return await chat_tools.run_tool("get_automation_detail", payload)

    @mcp.tool(
        name="diagnose_automation",
        description=(
            "诊断一条自动化「到底有没有跑、跑到哪一步断了」。服务端把网关日志按节点聚合成"
            "「哪个节点执行过几次、哪个条件恒假、哪里下发超时(-205006)、哪里有报错」。"
            "这是回答「我的自动化没反应」最有力的工具，优先于直接看原始日志。"
        ),
    )
    async def diagnose_automation(automation_id: str = "", hours: float = 24) -> dict[str, Any]:
        return await chat_tools.run_tool(
            "diagnose_automation", {"automation_id": automation_id, "hours": hours}
        )

    @mcp.tool(
        name="list_variables",
        description="列出中枢变量（全局和局部），含中文名、类型、当前值、被哪些自动化读写。",
    )
    async def list_variables() -> dict[str, Any]:
        return await chat_tools.run_tool("list_variables", {})

    @mcp.tool(
        name="search_knowledge",
        description=(
            "在项目的极客版知识库里检索（协议细节、节点暗坑、错误码含义、排错流程）。"
            "遇到「为什么不能用某个写法」「这个错误码是什么意思」先查它，不要凭印象回答。"
        ),
    )
    async def search_knowledge(query: str) -> dict[str, Any]:
        return await chat_tools.run_tool("search_knowledge", {"query": query})

    @mcp.tool(
        name="get_device_capabilities",
        description=(
            "查某台设备在米家云端 TCA（真实可用触发条件与动作，含 key/sc_id/value/sub_props）"
            "与 MIoT 规格摘要。创建米家云端自动化或使用无线开关/遥控器/传感器前先查它，不要猜。"
        ),
    )
    async def get_device_capabilities(did: str) -> dict[str, Any]:
        return await chat_tools.run_tool("get_device_capabilities", {"did": did})

    @mcp.tool(
        name="get_scene_logs",
        description=(
            "查米家 App 云端智能日志（手机上「智能 → 日志」的真实执行记录），"
            "可用于排查云端自动化有没有触发、有没有报错。"
        ),
    )
    async def get_scene_logs(
        only_fail: bool = False,
        hours: float = 24,
        query: str = "",
        refresh: bool = False,
        limit: int = 30,
    ) -> dict[str, Any]:
        return await chat_tools.run_tool(
            "get_scene_logs",
            {
                "only_fail": only_fail,
                "hours": hours,
                "query": query,
                "refresh": refresh,
                "limit": limit,
            },
        )

    @mcp.tool(
        name="propose_automation",
        description=(
            "把想要的自动化编译成方案并做完整静态校验（MIoT 属性、米家云端 TCA、节点格式、暗坑）。"
            "支持 gateway_only / mihome_only / dual_bridged / auto。"
            "**只生成方案，不会直接写入。** 返回中文步骤预览 + 校验结果 + confirm_token，"
            "用户需在网页上确认，或（若服务端允许写）调用 confirm_action 落库。"
        ),
    )
    async def propose_automation(
        name: str,
        triggers: list[dict[str, Any]],
        actions: list[dict[str, Any]],
        conditions: list[dict[str, Any]] | None = None,
        trigger_logic: str = "any",
        condition_logic: str = "all",
        preferred_placement: str = "auto",
    ) -> dict[str, Any]:
        return await chat_tools.run_tool(
            "propose_automation",
            {
                "name": name,
                "triggers": triggers,
                "actions": actions,
                "conditions": conditions or [],
                "trigger_logic": trigger_logic,
                "condition_logic": condition_logic,
                "preferred_placement": preferred_placement,
            },
        )

    @mcp.tool(
        name="request_automation_toggle",
        description=(
            "请求启用或停用一条**本工具托管**的自动化（名称带托管前缀的）。"
            "不会立即执行，只生成待确认卡片。非托管自动化会被拒绝 —— 那是用户手建的。"
        ),
    )
    async def request_automation_toggle(
        automation_id: str, enable: bool, reason: str
    ) -> dict[str, Any]:
        return await chat_tools.run_tool(
            "request_automation_toggle",
            {"automation_id": automation_id, "enable": enable, "reason": reason},
        )

    # ------------------------------------------------------------ 确认（写操作）
    @mcp.tool(
        name="confirm_action",
        description=(
            "执行一张待确认卡片（凭 propose_automation / request_automation_toggle 返回的 "
            "confirm_token）。**这是写操作**，只有服务端在设置里开启「允许外部 AI 写入」后可用。"
            "默认 enable=false，即创建后先停用，等用户验证无误再启用 —— 除非用户明确要求直接启用。"
        ),
    )
    async def confirm_action(
        confirm_token: str, enable: bool = False
    ) -> dict[str, Any]:
        if not _allow_write():
            return {
                "ok": False,
                "error": (
                    "服务端未开启「允许外部 AI 写入」。请用户到「系统设置 → MCP 服务」里"
                    "勾选允许写入，或让用户自己在网页上点确认按钮。"
                ),
            }
        try:
            act = chat_tools.take_pending(confirm_token)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        try:
            res = await pending_mod.execute(act, enable=bool(enable), actor="mcp")
        except pending_mod.PendingError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            log.exception("MCP confirm_action 执行失败")
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return res

    @mcp.tool(
        name="list_managed_automations",
        description=(
            "列出本工具台账里托管的自动化（含网关 gid、云端 scene_id、启用状态、"
            "最近验证结果）。想批量了解「这个工具都替我建了什么」时用它，"
            "比 list_automations 更聚焦。"
        ),
    )
    async def list_managed_automations() -> dict[str, Any]:
        items = store.list_managed_automations()
        return {
            "ok": True,
            "count": len(items),
            "items": [
                {
                    "id": it.get("id"),
                    "name": it.get("name"),
                    "enabled": it.get("enabled"),
                    "status": it.get("status"),
                    "gateway_gid": it.get("gateway_gid"),
                    "mihome_scene_id": it.get("mihome_scene_id"),
                }
                for it in items
            ],
        }


def _allow_write() -> bool:
    """每次调用都读配置，这样用户在设置页一改就立刻生效，不用重启。"""
    return bool((config.load().get("mcp") or {}).get("allow_write"))


# ---------------------------------------------------------------- 应用构建
def _build_fastmcp() -> FastMCP:
    mcp = FastMCP(
        name="mihome-autopilot",
        instructions=INSTRUCTIONS,
        # stateless：见模块 docstring 的说明
        stateless_http=True,
        json_response=False,
        # DNS rebinding 保护在这个场景下会把局域网 IP 访问全挡掉
        # （客户端 Host 头是 192.168.x.x，不在白名单里）。这里关掉，
        # 改用访问口令做鉴权 —— 那是真正有效的边界。
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    _register_tools(mcp)
    return mcp


def _enabled() -> bool:
    """每次请求都读配置，这样用户在设置页一关就立刻断掉，不用重启。

    这个检查**必须在请求路径上做**，不能只在启动时读一次 ——
    Starlette 的路由是启动期注册的，关掉开关时没法把路由摘掉，
    所以「关」这个语义只能靠请求进来时判一次来实现。
    """
    return bool((config.load().get("mcp") or {}).get("enabled"))


def _json_error(status: int, message: str) -> Response:
    return JSONResponse(
        {"error": message, "hint": "到「系统设置 → MCP 服务」里打开开关即可。"},
        status_code=status,
    )


class MCPBridge:
    """持有 MCP 的会话管理器，供 FastAPI 以 ASGI 应用的形式挂载。

    三个坑，都踩过：

    1. **不能直接挂 `mcp.streamable_http_app()`。** 它返回的 Starlette 应用里
       路由是 `settings.streamable_http_path`（默认 `/mcp`），而我们又把它挂在
       `/mcp` 上 —— Mount 会剥掉前缀，子应用收到的路径变成 `/`，匹配不上就 404。
       所以这里直接拿 session manager 当 ASGI 应用用：`handle_request()`
       本身不校验路径，挂在哪就响应在哪，最省事。

    2. **manager 的 `run()` 每个实例只能进一次。** 而测试里 `TestClient(app)`
       会被反复创建（每次都跑 lifespan），模块级单例第二次就抛 RuntimeError。
       所以每次 lifespan 都重建一份，旧的随上下文退出销毁。

    3. **`enabled=false` 必须真的挡住请求。** 路由是启动期注册的，关掉开关
       摘不掉它，所以在这里做请求级拦截 —— 否则界面上写着「未启用」，
       外部客户端却照样能连，那是实打实的安全漏洞。
    """

    def __init__(self) -> None:
        self._manager: Any = None

    def build(self) -> None:
        mcp = _build_fastmcp()
        # 调用 streamable_http_app() 的唯一目的是让它把 session manager 建出来
        mcp.streamable_http_app()
        self._manager = mcp.session_manager
        log.info("MCP 服务已构建（%d 个工具）", len(_registered_tool_names()))

    @property
    def manager(self) -> Any:
        if self._manager is None:
            raise RuntimeError("MCP 会话管理器还没构建（lifespan 未启动？）")
        return self._manager

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if not _enabled():
            await _json_error(403, "MCP 服务未启用")(scope, receive, send)
            return
        await self.manager.handle_request(scope, receive, send)


async def list_tools() -> list[Any]:
    """给 `/api/mcp/test` 用的自检：工具是否真的注册上了。

    单独新建一份 FastMCP 来列，不复用 bridge —— bridge 的实例跟进程生命周期绑定，
    而这里只是要一份清单，不该因此去碰运行中的会话管理器。
    """
    return await _build_fastmcp().list_tools()


def _registered_tool_names() -> list[str]:
    """给日志与设置页用的工具名清单。构建期拿不到 mcp 实例，故单独维护一份。"""
    return [
        "get_home_overview", "list_devices", "get_device_state",
        "get_consumables", "get_device_capabilities", "get_scene_logs",
        "list_automations", "get_automation_detail", "diagnose_automation",
        "list_variables", "search_knowledge", "propose_automation",
        "request_automation_toggle", "confirm_action",
        "list_managed_automations",
    ]


# ---------------------------------------------------------------- 配置快照
def public_status() -> dict[str, Any]:
    """给设置页看的 MCP 状态（不暴露任何密钥）。"""
    cfg = config.load().get("mcp") or {}
    return {
        "enabled": bool(cfg.get("enabled")),
        "path": str(cfg.get("path") or "/mcp"),
        "allow_write": bool(cfg.get("allow_write")),
        "tool_count": len(_registered_tool_names()),
        "tools": _registered_tool_names(),
        "version": __version__,
        "transport": "streamable-http (stateless)",
    }
