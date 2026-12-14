"""MiHome AutoPilot FastAPI 主入口。"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.routing import Route

from . import (
    __version__,
    ai as ai_mod,
    autopilot_link,
    capabilities,
    chat,
    chat_tools,
    compiler,
    config,
    evolution,
    home_profile as hp_mod,
    inspector,
    learning,
    mcp_server,
    mihome_scene_ids,
    pending as pending_mod,
    planner,
    scenelog,
    store,
    xiaomi_cloud,
)
from .blueprint import SPEC_SCHEMA_DOC
from .central_link import LinkError
from .central_link.client import validate_host
from .gateway import manager as gw_manager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s | %(message)s",
)
log = logging.getLogger("autopilot.main")


def _strict_bool(v: Any, *, default: bool = False) -> bool:
    """严格解析布尔值。

    为什么不能用 `bool(v)`：`bool("false")` 是 **True**。
    前端/外部 AI 传字符串 "false" 时，`bool()` 会把它当成「开」，
    于是「关闭自动化」的请求实际执行成「打开」—— 这个错会直接作用在真实设备上。

    规则：真布尔直接用；数字 0/1；字符串按白名单识别；
    其它一律回退 default 并记一条日志（不静默猜测）。
    """
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("true", "1", "yes", "on", "y"):
            return True
        if s in ("false", "0", "no", "off", "n", ""):
            return False
        log.warning("无法识别的布尔值 %r，按默认 %s 处理", v, default)
        return default
    if v is None:
        return default
    log.warning("无法识别的布尔类型 %r，按默认 %s 处理", type(v).__name__, default)
    return default

STATIC_DIR = Path(__file__).resolve().parent / "static"


async def _retention_loop() -> None:
    """定期清数据：备份/聊天/审计。启动后先跑一次，再每天一次。

    为什么要在启动时先跑：容器 bind mount 场景下，如果只在「运行 24 小时后」跑，
    一个频繁重启的容器可能永远轮不到清理，库会一直涨。
    """
    await asyncio.sleep(20)  # 让服务先站稳
    while True:
        try:
            cfg = config.load()
            ret = cfg.get("retention") or {}
            if bool(ret.get("auto_prune", True)):
                # ⚠️ 这些都是同步 SQLite 操作，prune_backups 里还有 VACUUM（整库重写）。
                # 在事件循环里直接跑会把所有 HTTP 请求、WS 保活、聊天 SSE 一起冻住 ——
                # 数据量大的时候能卡十几秒，用户会以为服务挂了。必须丢线程池。
                await asyncio.to_thread(
                    store.prune_backups,
                    keep_per_target=int(ret.get("backup_keep_per_target", 20)),
                    keep_days=int(ret.get("backup_keep_days", 90)),
                )
                await asyncio.to_thread(
                    store.clear_chat_history, keep_days=int(ret.get("chat_keep_days", 30))
                )
                await asyncio.to_thread(
                    store.clear_audit_logs, keep_days=int(ret.get("audit_keep_days", 90))
                )
                await asyncio.to_thread(
                    scenelog.prune, keep_days=int(ret.get("scene_log_keep_days", 30))
                )
                # 从用户的实际操作里学（删了/停了哪些 AI 建的规则）
                try:
                    res = await asyncio.to_thread(learning.scan_user_feedback)
                    if res.get("learned"):
                        log.info("自动学到 %d 条新规则", len(res["learned"]))
                except Exception as exc:  # noqa: BLE001
                    log.warning("学习扫描失败：%s", exc)
                # 顺手把 WAL 收进主库（bind mount 上减少 I/O 错误概率）
                ck = await asyncio.to_thread(store.checkpoint)
                log.info("数据保留清理已完成（checkpoint: %s）", ck.get("result") or ck.get("error"))
        except asyncio.CancelledError:
            break
        except Exception as exc:  # noqa: BLE001
            log.warning("保留清理失败：%s", exc)
        await asyncio.sleep(24 * 3600)


async def _evolution_loop() -> None:
    while True:
        try:
            cfg = config.load()
            interval = max(60, int((cfg.get("evolution") or {}).get("scan_interval_sec", 300)))
            await asyncio.sleep(interval)
            gw = gw_manager()
            if not gw.status()["connected"]:
                continue
            profile = await asyncio.to_thread(store.get_home_profile)
            if not profile:
                continue
            logs = await gw.get_logs(pages=4)
            await asyncio.to_thread(evolution.analyze_device_facts, logs, profile)
            await asyncio.to_thread(evolution.run_verifications, logs, profile)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            log.warning("Evolution loop tick error: %s", exc)


# 启动后等多久再连网关。让 lifespan 先 yield（应用就绪），测试里置 0。
_BOOT_CONNECT_DELAY = 1.0


async def _boot_connect_gateway() -> None:
    """进程启动后补一次网关连接。

    为什么不能只靠 `gateway._schedule_reconnect()`：那个只在「连过再断」时触发。
    服务重启后是「从未连过」，重连循环不会启动 → 页面永远显示「还没连上」。

    不阻塞启动：连不上就安静退出，用户在界面上点「去连接」仍然可以手动连。
    """
    await asyncio.sleep(_BOOT_CONNECT_DELAY)   # 让 lifespan 先 yield，别挡住应用就绪
    try:
        if gw_manager().status().get("connected"):
            return
        if not xiaomi_cloud.logged_in():
            log.info("启动自动连网关：米家未登录，跳过")
            return
        res = await autopilot_link.auto_connect(reason="boot")
        if res.get("connected"):
            log.info("启动自动连网关成功：%s", res.get("message"))
        else:
            log.info("启动自动连网关未成功（%s），用户可手动连接", res.get("message"))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        # 连不上不是致命错误：应用照常可用，用户能手动连
        log.warning("启动自动连网关异常：%s", exc)


# MCP 桥接：每次 lifespan 重建，见 mcp_server.MCPBridge 的说明
mcp_bridge = mcp_server.MCPBridge()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    config.ensure_dirs()
    task = asyncio.create_task(_evolution_loop())
    retention_task = asyncio.create_task(_retention_loop())
    # ⚠️ 启动后要主动连一次网关。
    #
    # 踩过的坑：`gateway._schedule_reconnect()` 只在「连过、然后断了」时触发。
    # 服务重启后状态是「从未连过」，重连循环根本没启动 ——
    # 页面就一直卡在「还没连上」，用户以为坏了，其实手动点一下就通（实测 0.8s）。
    # 所以进程启动时主动补一次。
    boot_gw_task = asyncio.create_task(_boot_connect_gateway())
    # MCP 的会话管理器每份实例只能进一次 run()，而测试里 TestClient 会反复
    # 跑 lifespan，所以每次启动都重建一份，旧的随上下文退出销毁。
    mcp_bridge.build()
    try:
        async with mcp_bridge.manager.run():
            yield
    finally:
        for t in (task, retention_task, boot_gw_task):
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await t
        await chat.shutdown()
        await ai_mod.close_shared_client()
        await gw_manager().disconnect()


app = FastAPI(title="MiHome AutoPilot", version=__version__, lifespan=lifespan)


# ---------------------------------------------------------------- 访问口令（可选但强烈建议）
# 这个服务能直接控制全屋设备。默认无口令时**只监听回环**才安全；
# 一旦用 docker 映射到局域网，家里任何人（或连上你家 WiFi 的人）都能改你的自动化。
# 设了 AUTOPILOT_TOKEN 就要求所有请求带口令：?k=xxx 或 Authorization: Bearer xxx。
_ACCESS_TOKEN = os.environ.get("AUTOPILOT_TOKEN", "").strip()


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    """基础安全响应头。

    单独一个中间件而不是塞进鉴权里：鉴权可能被关掉（没设口令），
    但安全头任何时候都该有。
    """
    resp = await call_next(request)
    # 防 MIME 嗅探：浏览器不许把 .txt 当 .js 执行
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    # 防被别的站点 iframe 套住（点击劫持：骗你点「删除」其实是别人的按钮）
    resp.headers.setdefault("X-Frame-Options", "DENY")
    # 别把带口令的 URL 通过 Referer 泄给外部站点
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    return resp


@app.middleware("http")
async def _auth_guard(request: Request, call_next):
    if not _ACCESS_TOKEN:
        return await call_next(request)
    path = request.url.path
    # 静态资源与首页不拦（首页本身不含敏感数据；JS/CSS 无凭证）
    if path.startswith("/static/") or path in ("/", "/healthz", "/api/healthz"):
        return await call_next(request)
    supplied = (
        request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        or request.query_params.get("k", "").strip()
    )
    if not secrets.compare_digest(supplied, _ACCESS_TOKEN):
        return JSONResponse({"detail": "缺少或错误的访问口令"}, status_code=401)
    return await call_next(request)


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# MCP 挂载点。**必须在访问口令中间件之内**，否则外部客户端能绕过鉴权直接调工具。
# 中间件包住整个 router，所以这里注册的路由同样受保护。
#
# 为什么用 Route 而不是 Mount：Mount("/mcp") 收到正好 /mcp 的请求时会 307 到 /mcp/，
# 而 MCP 客户端（官方 SDK 也是）对重定向的处理不统一，有的直接报错。
# Route 是精确匹配，两种写法各注册一条，谁来都直接命中，不发重定向。
#
# 路径在进程启动时定下来（Starlette 路由表是启动期构建的），
# 所以设置页改路径后需要重启服务才生效 —— `/api/mcp/status` 会把这件事说清楚。
_MCP_MOUNT_PATH = str((config.load().get("mcp") or {}).get("path") or "/mcp")
for _p in {_MCP_MOUNT_PATH, _MCP_MOUNT_PATH + "/"}:
    app.router.routes.append(Route(_p, endpoint=mcp_bridge, include_in_schema=False))


def _asset_version() -> str:
    """静态资源版本号 = 三个文件的 mtime 之和。

    没有版本号时浏览器会一直用旧缓存，改完 CSS/JS 刷新也看不到效果，
    每次都以为「改失败了」。带上 ?v= 就自动失效。
    """
    total = 0
    for f in ("app.js", "style.css", "index.html"):
        try:
            total += int((STATIC_DIR / f).stat().st_mtime)
        except OSError:
            pass
    return str(total or 1)


@app.get("/")
def index():
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    v = _asset_version()
    # 给 js/css 打上版本号，并在响应头禁用缓存，避免改了看不到效果
    html = html.replace('/static/app.js"', f'/static/app.js?v={v}"')
    html = html.replace('/static/style.css"', f'/static/style.css?v={v}"')
    return HTMLResponse(html, headers={"Cache-Control": "no-store, must-revalidate"})


@app.get("/healthz")
@app.get("/api/healthz")
def healthz():
    return {"ok": True, "version": __version__, "gateway": gw_manager().status()["state"]}


# ---------------------------------------------------------------- MCP 服务状态
@app.get("/api/mcp/status")
def mcp_status():
    """给设置页用的 MCP 状态。

    `restart_required` 的意思是：配置里的路径和当前进程实际挂载的路径不一致，
    改了要重启服务才生效（Starlette 路由表是启动期建的）。
    """
    st = mcp_server.public_status()
    st["mount_path"] = _MCP_MOUNT_PATH
    st["restart_required"] = bool(st["path"] != _MCP_MOUNT_PATH)
    st["has_access_token"] = bool(_ACCESS_TOKEN)
    # 把完整地址拼好给用户直接复制，省得自己拼 Host/端口
    st["endpoint"] = _MCP_MOUNT_PATH
    st["auth_hint"] = (
        "请求头带 Authorization: Bearer <你的访问口令>"
        if _ACCESS_TOKEN
        else "⚠️ 当前没设访问口令（AUTOPILOT_TOKEN），同网络内任何人都能调用这些工具"
    )
    return st


@app.post("/api/mcp/test")
async def mcp_test():
    """自检：本进程里 MCP 工具是否真的注册上了、能不能列出来。

    为什么需要这个：用户打开开关后最怕的是「显示已开启，但外部客户端连上一看没工具」。
    这里直接跑一遍 list_tools，把工具名和数量返回给前端，一眼就能确认。
    """
    try:
        tools = await mcp_server.list_tools()
    except Exception as exc:  # noqa: BLE001
        log.exception("MCP 自检失败")
        raise HTTPException(500, f"MCP 自检失败：{type(exc).__name__}: {exc}") from exc
    return {
        "ok": True,
        "tool_count": len(tools),
        "tools": [{"name": t.name, "description": (t.description or "")[:120]} for t in tools],
    }


# ---------------------------------------------------------------- 米家登录与网关连接
@app.get("/api/xiaomi/status")
def xiaomi_status():
    cred = xiaomi_cloud.load_cred()
    return {
        "logged_in": xiaomi_cloud.logged_in(),
        "user_id": cred.get("userId", ""),
        "gateway": gw_manager().status(),
    }


@app.get("/api/consumables")
async def api_consumables(home_id: str = ""):
    """查询全屋电池电量与耗材状态（只读）。"""
    if not xiaomi_cloud.logged_in():
        raise HTTPException(400, "尚未登录米家账号")
    try:
        items = await asyncio.to_thread(xiaomi_cloud.consumables, home_id)
    except xiaomi_cloud.CloudError as exc:
        raise HTTPException(502, str(exc)) from exc
    low = [x for x in items if x.get("percent") is not None and x["percent"] <= 20]
    return {"ok": True, "count": len(items), "low_count": len(low), "items": items}


@app.post("/api/xiaomi/qr")
def xiaomi_qr():
    try:
        return xiaomi_cloud.qr_start()
    except xiaomi_cloud.CloudError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/xiaomi/qr/wait")
async def xiaomi_qr_wait(payload: dict = Body(...)):
    """等扫码完成，成功后**顺带自动接管中枢网关**。

    为什么把接管放在这里而不是让前端再发一个请求：
    扫码成功那一刻是用户注意力最集中的时候，此时如果还要他去找按钮、
    填 IP、等握手，体验就是「登录成功了但什么都用不了」。
    这里在同一次响应里把能自动做的都做完，前端只需要展示结果。

    注意：`qr_wait` 是同步 httpx（最长 120s 阻塞），必须丢线程池，
    否则整个事件循环（含网关保活心跳）会被冻住。
    """
    lp = str(payload.get("lp") or "").strip()
    if not lp:
        raise HTTPException(400, "缺少 lp 参数")
    try:
        res = await asyncio.to_thread(
            xiaomi_cloud.qr_wait, lp, timeout=float(payload.get("timeout") or 120)
        )
    except xiaomi_cloud.CloudError as exc:
        raise HTTPException(400, str(exc)) from exc

    # 登录成功 → 尝试自动接中枢。失败**不影响登录结果**（登录本身已经成功了）。
    link = await autopilot_link.auto_connect(reason="qr_login")
    return {**res, "auto_link": link}


@app.post("/api/xiaomi/logout")
def xiaomi_logout():
    xiaomi_cloud.clear_cred()
    return {"ok": True}


@app.get("/api/xiaomi/homes")
def xiaomi_homes():
    try:
        return {"items": xiaomi_cloud.homes()}
    except xiaomi_cloud.CloudError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/xiaomi/hubs")
def xiaomi_hubs():
    try:
        return {"items": xiaomi_cloud.find_hubs()}
    except xiaomi_cloud.CloudError as exc:
        raise HTTPException(400, str(exc)) from exc


# ---------------------------------------------------------------- 中枢自动接管
@app.get("/api/gateway/auto-status")
def gateway_auto_status():
    """自动接管的状态：正在跑吗、失败几次、节流还剩多久。

    前端用它显示「正在自动连接…」而不是一个转不完的圈；
    节流剩余时间也告诉用户「为什么现在不重试」。
    """
    return {
        "gateway": gw_manager().status(),
        "auto": autopilot_link.status(),
        "auto_connect_enabled": bool(
            (config.load().get("gateway") or {}).get("auto_connect", True)
        ),
    }


@app.post("/api/gateway/auto-connect")
async def gateway_auto_connect(payload: dict = Body(default={})):
    """手动触发一次自动接管。

    `force=true` 表示「用户明确点了按钮」—— 允许打破取码节流窗口，
    因为用户意图优先于自动节流。默认 false，走正常节流。
    """
    return await autopilot_link.auto_connect(
        reason="manual", force=bool(payload.get("force"))
    )


@app.post("/api/gateway/connect")
async def gateway_connect(payload: dict = Body(default={})):
    try:
        try:
            port = int(payload.get("port") or 80)
        except (TypeError, ValueError):
            raise HTTPException(400, "端口必须是一个数字（如 80）") from None
        if not (1 <= port <= 65535):
            raise HTTPException(400, "端口超出范围（1-65535）")
        raw_host = str(payload.get("host") or "").strip()
        if raw_host:
            try:
                raw_host = validate_host(raw_host)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
        res = await gw_manager().connect(
            hub_did=str(payload.get("hub_did") or ""),
            host=raw_host,
            port=port,
            passcode=str(payload.get("passcode") or ""),
        )
        return res
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/gateway/disconnect")
async def gateway_disconnect():
    await gw_manager().disconnect()
    return gw_manager().status()


# ---------------------------------------------------------------- 家庭画像与校准
@app.post("/api/home/scan")
async def home_scan(payload: dict = Body(default={})):
    cfg = config.load()
    home_id = str(payload.get("home_id") or (cfg.get("gateway") or {}).get("home_id") or "")
    home_name = str(payload.get("home_name") or (cfg.get("gateway") or {}).get("home_name") or "我的家")

    gw_devs: dict[str, dict[str, Any]] = {}
    cloud_devs: list[dict[str, Any]] = []
    if gw_manager().status()["connected"]:
        gw_devs = await gw_manager().get_devices()
    if xiaomi_cloud.logged_in():
        try:
            # 云端读接口是同步 httpx，丢线程池，别卡住事件循环
            cloud_devs = await asyncio.to_thread(xiaomi_cloud.device_list)
            if not home_id:
                hs = await asyncio.to_thread(xiaomi_cloud.homes)
                if hs:
                    home_id = hs[0]["id"]
                    home_name = hs[0]["name"] or home_name
        except xiaomi_cloud.CloudError as exc:
            log.warning("Cloud device scan fallback: %s", exc)

    if not gw_devs and not cloud_devs and isinstance(payload.get("devices"), list):
        cloud_devs = payload["devices"]

    if not home_id:
        home_id = "default_home"
    config.save({"gateway": {"home_id": home_id, "home_name": home_name}})
    profile = hp_mod.build_home_profile(
        home_id=home_id,
        home_name=home_name,
        gateway_devices=gw_devs,
        cloud_devices=cloud_devs,
    )
    return profile


@app.get("/api/home/profile")
def home_profile_get(home_id: str = ""):
    profile = store.get_home_profile(home_id)
    if not profile:
        return {"scanned": False, "devices": [], "calibration_questions": []}
    return {"scanned": True, **profile}


@app.post("/api/home/calibrate")
def home_calibrate(payload: dict = Body(...)):
    did = str(payload.get("did") or "").strip()
    if not did:
        raise HTTPException(400, "缺少设备 did")
    cal = store.get_calibrations().get(did) or {}
    for k in ("switch_mode", "mount_scene", "role", "spec_hints"):
        if k in payload:
            cal[k] = payload[k]
    store.save_calibration(did, cal)

    # ⚠️ 这里**不能**重新 build_home_profile。
    # build_home_profile 吃的是「原始网关/云端设备」（字段是 roomName / isOnline），
    # 而 profile 里存的已经是归一化后的（room / online）。
    # 早期实现把画像设备当原始设备回灌，结果每点一次校准就把画像写坏一次：
    #   中枢设备房间全变「未分配房间」，仅云端设备全部变离线，而且被持久化覆盖。
    # 校准只是给某台设备补 role/spec_hints，直接改画像里那一台就行。
    profile = store.get_home_profile()
    if profile:
        for dev in profile.get("devices") or []:
            if str(dev.get("did")) == did:
                if "role" in cal:
                    dev["role"] = cal["role"]
                if "spec_hints" in cal:
                    dev["spec_hints"] = cal["spec_hints"]
                dev["calibration"] = cal
                dev["calibrated"] = True
                break
        if isinstance(profile.get("calibration_questions"), list):
            profile["calibration_questions"] = [
                q for q in profile["calibration_questions"]
                if not (str(q.get("did")) == did and str(q.get("field")) in cal)
            ]
        store.save_home_profile(
            profile.get("home_id") or "", profile.get("home_name") or "我的家", profile
        )
    return {"ok": True, "did": did, "calibration": cal, "profile": profile}


# ---------------------------------------------------------------- 蓝图模板、AI 规划与双边部署
@app.get("/api/spec/schema")
@app.get("/api/templates")
def spec_schema():
    return {"schema": SPEC_SCHEMA_DOC}


@app.post("/api/plan/generate")
async def plan_generate(payload: dict = Body(...)):
    text = str(payload.get("prompt") or "").strip()
    if not text:
        raise HTTPException(400, "请输入你想要的自动化描述")
    profile = store.get_home_profile()
    if not profile:
        raise HTTPException(400, "请先完成家庭设备扫描")
    preferred_placement = str(payload.get("preferred_placement") or "auto").strip()
    use_variables = bool(payload.get("use_variables", True))
    gw_vars: list[dict[str, Any]] = []
    if use_variables and gw_manager().status()["connected"]:
        try:
            gw_vars = await gw_manager().get_vars()
        except Exception:
            gw_vars = []
    try:
        return await planner.plan_from_text(
            text,
            profile,
            preferred_placement=preferred_placement,
            use_variables=use_variables,
            gateway_vars=gw_vars,
        )
    except ai_mod.AIError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/plan/compile")
def plan_compile(payload: dict = Body(...)):
    profile = store.get_home_profile()
    if not profile:
        raise HTTPException(400, "请先完成家庭设备扫描")
    # 只把「用户输入问题」转 400；编程错误必须留成 500 进日志，
    # 否则 AttributeError / KeyError 会被伪装成用户填错，永远查不出来。
    try:
        return planner.compile_and_validate(payload, profile)
    except (
        compiler.CompileError,
        # 米家模式下选的设备/属性在账号里还没有 sc_id/sa_id。
        # 这是**用户可解决**的问题（去 App 建一条或点刷新重学），
        # 不是程序 bug，所以报 400 并把「怎么补」讲清楚，别留成 500。
        mihome_scene_ids.SceneIdUnknown,
        ValueError,
        KeyError,
    ) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/plan/deploy")
async def plan_deploy(payload: dict = Body(...)):
    plan = payload.get("plan")
    if not isinstance(plan, dict):
        raise HTTPException(400, "缺少 plan 对象")
    profile = store.get_home_profile()
    if not profile:
        raise HTTPException(400, "缺少家庭画像")
    enable = _strict_bool(payload.get("enable"), default=False)
    try:
        return await planner.deploy_plan(plan, profile, enable=enable)
    except (
        ValueError,
        compiler.CompileError,
        xiaomi_cloud.CloudError,
        mihome_scene_ids.SceneIdUnknown,
    ) as exc:
        # 参数类问题（含算子不合法、网关业务错误 -100xx）→ 400，把原话透给用户
        raise HTTPException(400, str(exc)) from exc
    except LinkError as exc:
        # 连接类问题：没连上 / 超时 / 连接断了 → 503，别报 400 让用户以为是自己填错
        raise HTTPException(503, f"中枢网关连接异常：{exc}") from exc


# ---------------------------------------------------------------- 托管自动化管理
@app.get("/api/automations")
async def automations_list(verify: bool = True):
    """托管自动化列表。

    ⚠️ 必须跟米家云端对一次账。踩过的坑：
    用户在米家 App 里手动删掉某条自动化后，本地数据库仍然是 `status=active`，
    列表页照样显示「已启用」——用户点进去还以为是好的，实际云端早没了。

    本地数据库只知道「我建过」，不知道「现在还活着」。
    所以列表时要回云端核一遍，把已经不存在的标出来（`gone=True`）。

    `verify=false` 可跳过核对（离线、或只想快速拿列表时用）。
    """
    items = store.list_managed_automations()
    if not verify:
        return {"items": items}

    profile = store.get_home_profile() or {}
    home_id = str(profile.get("home_id") or "")
    cloud_ok = False
    alive: set[str] = set()
    if home_id:
        try:
            scenes = await asyncio.to_thread(xiaomi_cloud.scene_list, home_id)
            alive = {str(s.get("scene_id")) for s in scenes if s.get("scene_id")}
            cloud_ok = True
        except Exception as exc:  # noqa: BLE001
            # 云端不可用时不谎报「已删除」——保持原状，只标记没核对上
            log.warning("自动化列表：云端核对失败（%s），本次不判断存活性", exc)

    for m in items:
        sid = str(m.get("mihome_scene_id") or "")
        if not cloud_ok:
            m["verify_state"] = "unknown"
            continue
        if not sid:
            # 中枢侧规则，云端没有对应场景，不适用这条判断
            m["verify_state"] = "gateway" if m.get("gateway_gid") else "unknown"
            continue
        if sid in alive:
            m["verify_state"] = "alive"
        else:
            # 云端没了 = 用户在米家删了（或改了）。本地记录要跟着失效，
            # 否则它会一直显示「已启用」，而且还能被「停用/回滚」误操作。
            m["verify_state"] = "gone"
            m["gone"] = True
            if m.get("status") == "active":
                store.mark_managed_gone(m.get("id"))

    return {"items": items, "cloud_verified": cloud_ok}


@app.post("/api/automations/{managed_id}/toggle")
async def automations_toggle(managed_id: str, payload: dict = Body(...)):
    if "enable" in payload:
        raw_en = payload.get("enable")
    elif "enabled" in payload:
        raw_en = payload.get("enabled")
    else:
        raise HTTPException(400, "缺少 enable 参数（true/false）")
    try:
        return await planner.toggle_managed(managed_id, _strict_bool(raw_en, default=False))
    except (ValueError, xiaomi_cloud.CloudError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/automations/{managed_id}/rollback")
async def automations_rollback(managed_id: str):
    try:
        return await planner.rollback_managed(managed_id)
    except (ValueError, xiaomi_cloud.CloudError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.delete("/api/automations/{managed_id}")
async def automations_delete(managed_id: str):
    try:
        return await planner.delete_managed(managed_id)
    except (ValueError, xiaomi_cloud.CloudError) as exc:
        raise HTTPException(400, str(exc)) from exc


# ---------------------------------------------------------------- 桥接与进化闭环
@app.get("/api/bridges")
def bridges_list():
    return {"items": store.list_bridge_allocations()}


@app.post("/api/evolution/scan")
async def evolution_scan(payload: dict = Body(default={})):
    profile = store.get_home_profile()
    if not profile:
        raise HTTPException(400, "缺少家庭画像")
    logs = payload.get("logs")
    if not isinstance(logs, list):
        if gw_manager().status()["connected"]:
            logs = await gw_manager().get_logs(pages=4)
        else:
            logs = []
    facts = evolution.analyze_device_facts([str(x) for x in logs], profile)
    ver = evolution.run_verifications([str(x) for x in logs], profile)
    return {"facts_updated": len(facts), **ver}


@app.get("/api/evolution/insights")
def evolution_insights():
    return {
        "device_facts": store.list_device_facts(),
        "verifications": store.list_verifications(),
        "proposals": store.list_proposals(),
        "rules": store.list_learned_rules(only_enabled=False),
    }


@app.post("/api/evolution/proposals/{proposal_id}/apply")
async def evolution_apply_proposal(proposal_id: int):
    profile = store.get_home_profile()
    if not profile:
        raise HTTPException(400, "缺少家庭画像")
    try:
        return await evolution.apply_proposal(proposal_id, profile)
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/evolution/proposals/{proposal_id}/dismiss")
def evolution_dismiss_proposal(proposal_id: int):
    store.set_proposal_status(proposal_id, "dismissed")
    return {"ok": True, "proposal_id": proposal_id}


@app.get("/api/evolution/rules")
def evolution_rules_list():
    return {"items": store.list_learned_rules(only_enabled=False)}


@app.post("/api/evolution/rules")
def evolution_rules_add(payload: dict = Body(...)):
    title = str(payload.get("title") or "").strip()
    content = str(payload.get("content") or "").strip()
    if not title or not content:
        raise HTTPException(400, "规则标题和内容不能为空")
    rid = store.add_learned_rule(
        title,
        content,
        scope_type=str(payload.get("scope_type") or "global"),
        scope_key=str(payload.get("scope_key") or ""),
        rule_kind=str(payload.get("rule_kind") or "preference"),
        guard=payload.get("guard") if isinstance(payload.get("guard"), dict) else {},
        source="user",
    )
    return {"ok": True, "id": rid}


@app.delete("/api/evolution/rules/{rule_id}")
def evolution_rules_del(rule_id: int):
    return {"ok": store.delete_learned_rule(rule_id)}


# ---------------------------------------------------------------- 设置与备份
@app.get("/api/config")
def config_get():
    return config.public_view()


@app.post("/api/config")
def config_save(payload: dict = Body(...)):
    try:
        saved = config.save(payload, from_api=True)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return config.public_view(saved)


@app.post("/api/ai/models")
async def ai_models(payload: dict = Body(default={})):
    try:
        models = await ai_mod.AIClient(override=payload).list_models()
        return {"ok": True, "models": models}
    except ai_mod.AIError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/ai/test")
async def ai_test(payload: dict = Body(default={})):
    try:
        return await ai_mod.AIClient(override=payload).test_connection()
    except ai_mod.AIError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/knowledge/mandatory")
def knowledge_mandatory():
    return {"content": planner.load_mandatory_rules()}


@app.get("/api/backups")
def backups_list(limit: int = 50):
    return {"items": store.list_backups(limit=limit)}


# ---------------------------------------------------------------- 全景自动化详情与中枢变量
@app.get("/api/variables")
async def variables_list(with_usage: bool = True):
    if not gw_manager().status()["connected"]:
        return {"connected": False, "items": []}
    vars_list = await gw_manager().get_vars()
    if with_usage:
        try:
            glist = await gw_manager().get_graph_list()
            targets = [
                (str(item.get("id") or ""), str((item.get("userData") or {}).get("name") or item.get("id") or ""))
                for item in glist[:80]
                if item.get("id")
            ]
            # 串行拉 80 张图在真机上要几十秒，变量页首开会一直转圈。
            # 并发但限流，避免把网关打爆（网关对并发请求也有限制）。
            sem = asyncio.Semaphore(8)

            async def _fetch(gid: str, gname: str) -> dict[str, Any]:
                async with sem:
                    try:
                        g = await gw_manager().get_graph(gid)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("拉取自动化 %s 失败：%s", gid, exc)
                        return {"id": gid, "name": gname, "nodes": []}
                    return {"id": gid, "name": gname, "nodes": g.get("nodes") or []}

            graphs = await asyncio.gather(*(_fetch(gid, gname) for gid, gname in targets))
            vars_list = inspector.analyze_variable_usage(vars_list, list(graphs))
        except Exception as exc:
            log.warning("Variable usage analysis skipped: %s", exc)
    return {"connected": True, "items": vars_list}


@app.get("/api/overview/automations")
async def overview_automations():
    cfg_all = config.load()
    prefix = str(cfg_all.get("managed_prefix") or "[AP]")
    cloud_prefix = str(cfg_all.get("cloud_scene_prefix") or "自动托管")
    managed = store.list_managed_automations()
    managed_sids = {str(m.get("mihome_scene_id") or "") for m in managed if m.get("mihome_scene_id")}
    gw_items: list[dict[str, Any]] = []
    mh_items: list[dict[str, Any]] = []

    if gw_manager().status()["connected"]:
        try:
            for g in await gw_manager().get_graph_list():
                gid = str(g.get("id") or "")
                name = str((g.get("userData") or {}).get("name") or gid)
                gw_items.append({
                    "id": gid,
                    "source": "gateway",
                    "name": name,
                    "enable": bool(g.get("enable", False)),
                    "is_managed": bool(prefix and name.startswith(prefix)),
                })
        except Exception as exc:
            log.warning("Overview gateway list failed: %s", exc)

    if xiaomi_cloud.logged_in():
        try:
            cfg = config.load()
            home_id = str((cfg.get("gateway") or {}).get("home_id") or "")
            if not home_id:
                hs = await asyncio.to_thread(xiaomi_cloud.homes)
                home_id = hs[0]["id"] if hs else ""
            if home_id:
                for sc in await asyncio.to_thread(xiaomi_cloud.scene_list, home_id):
                    sid = str(sc.get("scene_id") or "")
                    name = str(sc.get("name") or sid)
                    kinds = xiaomi_cloud.scene_trigger_kinds(sc)
                    category = xiaomi_cloud.scene_category(sc)
                    mh_items.append({
                        "id": sid,
                        "source": "mihome",
                        "name": name,
                        "enable": bool(sc.get("enable", True)),
                        "is_managed": bool(
                            sid in managed_sids
                            or (cloud_prefix and name.startswith(cloud_prefix))
                            or (prefix and name.startswith(prefix))
                        ),
                        # 场景不等于是自动化：碰碰贴(NFC)/手动/定时 要能分辨出来
                        "category": category,
                        "trigger_kinds": kinds,
                    })
        except Exception as exc:
            log.warning("Overview mihome list failed: %s", exc)

    return {"managed": managed, "gateway": gw_items, "mihome": mh_items}


@app.get("/api/overview/automations/gateway/{gid}")
async def overview_gateway_detail(gid: str):
    if not gw_manager().status()["connected"]:
        raise HTTPException(400, "中枢网关未连接")
    try:
        graph = await gw_manager().get_graph(gid)
    except Exception as exc:  # noqa: BLE001
        # 图不存在时网关返回业务错误 -10004（Load file ... error: 2）。
        # 这不是连接问题，冒成 500 会让前端以为服务挂了；给个明确的 404 更好读。
        msg = str(exc)
        if "-10004" in msg or "Load file" in msg:
            raise HTTPException(404, f"网关上没有这张自动化（gid={gid}）") from exc
        raise HTTPException(400, msg) from exc
    glist = await gw_manager().get_graph_list()
    cfg_item = next((x for x in glist if str(x.get("id")) == str(gid)), None)
    profile = store.get_home_profile() or {}
    dev_map = {str(d["did"]): d for d in (profile.get("devices") or [])}
    try:
        var_list = await gw_manager().get_vars()
    except Exception:
        var_list = []
    prefix = str(config.load().get("managed_prefix") or "[AP]")
    return inspector.parse_gateway_graph(graph, cfg_item, dev_map, var_list, managed_prefix=prefix)


@app.get("/api/overview/automations/mihome/{scene_id}")
def overview_mihome_detail(scene_id: str):
    if not xiaomi_cloud.logged_in():
        raise HTTPException(400, "尚未登录米家账号")
    scene = xiaomi_cloud.scene_info(scene_id)
    cfg_all = config.load()
    cloud_prefix = str(cfg_all.get("cloud_scene_prefix") or "自动托管")
    parsed = inspector.parse_mihome_scene(scene, managed_prefix=cloud_prefix)
    if not parsed.get("is_managed") and store.find_managed_by_scene_id(scene_id):
        parsed["is_managed"] = True
    return parsed


@app.get("/api/gateway/logs")
async def gateway_logs(q: str = "", limit: int = 80):
    if not gw_manager().status()["connected"]:
        return {"connected": False, "items": []}
    rows = await gw_manager().get_logs(pages=2)
    if q:
        rows = [r for r in rows if q in r]
    return {"connected": True, "items": rows[:limit]}


@app.get("/api/gateway/logs/view")
async def gateway_logs_view(
    hours: float = 2.0,
    only_error: bool = False,
    pages: int = 4,
    q: str = "",
):
    """中枢网关侧结构化执行日志（与米家智能日志并列展示）。"""
    if not gw_manager().status()["connected"]:
        return {"ok": True, "connected": False, "hours": hours, "count": 0, "items": []}
    pages_clamped = max(1, min(int(pages), 8))
    rows = await gw_manager().get_logs(pages=pages_clamped)
    gid_names: dict[str, str] = {}
    try:
        graphs = await gw_manager().get_graph_list()
        for g in graphs or []:
            gid = str(g.get("id") or "")
            if gid:
                gname = str((g.get("userData") or {}).get("name") or g.get("name") or gid)
                gid_names[gid] = gname
    except Exception:  # noqa: BLE001
        pass
    items = scenelog.parse_gateway_logs(
        rows,
        gid_names,
        hours=max(0.1, min(float(hours), 72.0)),
        only_error=only_error,
        q=q,
    )
    return {
        "ok": True,
        "connected": True,
        "hours": hours,
        "count": len(items),
        "items": items,
    }


@app.get("/api/scene-logs")
async def scene_logs(
    limit: int = 200,
    only_fail: bool = False,
    min_level: int = 0,
    hours: float = 0,
    q: str = "",
    refresh: bool = False,
):
    """米家 App 侧「智能日志」（真实接口 /app/scene/history）。

    默认读本地库（refresh=false），仅用户点刷新时才拉云端，避免高频请求触发风控。
    """
    fetched = None
    if refresh:
        fetched = await scenelog.fetch(limit=200)
    since = (time.time() - hours * 3600) if hours and hours > 0 else 0
    items = await asyncio.to_thread(
        scenelog.query,
        limit=max(1, min(int(limit), 1000)),
        only_fail=only_fail,
        since=since,
        min_level=max(0, min(int(min_level), 2)),
        q=q,
    )
    st = await asyncio.to_thread(scenelog.stats, hours=hours or 24)
    return {
        "ok": True,
        "items": items,
        "stats": st,
        "fetched": fetched,
    }


@app.post("/api/scene-logs/sync")
async def scene_logs_sync(payload: dict = Body(default={})):
    """补齐最近一段时间的米家智能日志历史（默认 72 小时）。"""
    hours = max(1.0, min(float(payload.get("hours") or 72), 24 * 30))
    return await scenelog.sync(hours=hours)


# ---------------------------------------------------------------- 聊天助手
# 设计要点：生成跑在独立 asyncio 任务里，SSE 只是订阅者。
# 客户端断开只退订、不打断生成；重连凭 job id 先拿回已生成部分再续。
def _sse(obj: dict[str, Any]) -> str:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"


def _job_sse(job: chat.ChatJob, replay: bool = False) -> StreamingResponse:
    async def gen():
        yield _sse({"type": "job", "id": job.id})
        if replay:
            # 先补发已生成正文（整段覆盖，不是追加，否则内容会重复）
            if job.text:
                yield _sse({"type": "replay", "text": job.text})
            for item in job.tools:
                yield _sse({"type": "tool", "data": item})
            for pa in job.pending:
                yield _sse({"type": "pending", "data": pa})
        if job.status != "running":
            if job.status == "done":
                yield _sse({
                    "type": "done", "job": job.id, "tools": len(job.tools),
                    "final": job.text or None, "pending": job.pending,
                })
            else:
                yield _sse({"type": "error", "job": job.id, "error": job.error or job.status})
            return
        # 先订阅再拍快照，反过来会丢掉「拍快照到订阅之间」的 token。
        # 代价是那段 token 在快照和队列里各有一份，所以按长度差把队列里那份剪掉
        # （token 是严格顺序追加的，长度差就是重复的字符数）。
        q = job.subscribe()
        # ⚠️ 基准必须在 yield 完 replay **之后**取。
        # 原来写成 `base = len(job.text)` 紧跟在 subscribe 后面，
        # 而 replay 的正文是在这之后才 yield 出去的 → `dup = len(job.text) - base` 结构上恒为 0，
        # 注释说的「按长度差剪掉重复 token」从来没生效过，续接时正文会重复一小段。
        snap = len(job.text)
        dup = 0
        try:
            if replay:
                dup = len(job.text) - snap
            while True:
                if job.status != "running" and q.empty():
                    if job.status == "done":
                        yield _sse({"type": "done", "job": job.id, "tools": len(job.tools), "final": job.text})
                    else:
                        yield _sse({"type": "error", "job": job.id, "error": job.error or job.status})
                    break
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=20)
                except asyncio.TimeoutError:
                    if job.status != "running":
                        if job.status == "done":
                            yield _sse({"type": "done", "job": job.id, "tools": len(job.tools), "final": job.text})
                        else:
                            yield _sse({"type": "error", "job": job.id, "error": job.error or job.status})
                        break
                    # 心跳：防止中间代理因长时间无数据掐连接
                    yield ": ping\n\n"
                    continue
                if ev.get("type") == "token":
                    piece = ev.get("text") or ""
                    if dup > 0:
                        cut = min(dup, len(piece))
                        dup -= cut
                        piece = piece[cut:]
                        if not piece:
                            continue
                    yield _sse({"type": "token", "text": piece})
                else:
                    yield _sse(ev)
                    if ev.get("type") in ("done", "error"):
                        break
        finally:
            job.unsubscribe(q)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


# 图片上限：太大既拖慢上传，也容易超模型上下文
_MAX_IMAGE_BYTES = 4 * 1024 * 1024
_MAX_IMAGES = 4
_ALLOWED_IMAGE_MIME = ("image/png", "image/jpeg", "image/webp", "image/gif")


@app.post("/api/chat")
async def chat_send(payload: dict = Body(...)):
    question = str(payload.get("message") or "").strip()
    images = payload.get("images") or []
    if not question and not images:
        raise HTTPException(400, "请先输入你想问的内容")
    if len(question) > 4000:
        raise HTTPException(400, "这条消息太长了，请精简后再发")
    if not isinstance(images, list):
        raise HTTPException(400, "图片格式不对")
    if len(images) > _MAX_IMAGES:
        raise HTTPException(400, f"一次最多带 {_MAX_IMAGES} 张图")
    cleaned: list[str] = []
    for i, img in enumerate(images):
        s_img = str(img or "")
        if not s_img.startswith("data:"):
            raise HTTPException(400, f"第 {i+1} 张图的格式不对（应是 data:image/...;base64,...）")
        head, _, b64 = s_img.partition(",")
        mime = head[5:].split(";")[0].strip().lower()
        if mime not in _ALLOWED_IMAGE_MIME:
            raise HTTPException(400, f"第 {i+1} 张图类型不支持（只收 PNG / JPG / WebP / GIF）")
        # base64 长度 ≈ 原始字节 * 4/3
        if len(b64) * 3 // 4 > _MAX_IMAGE_BYTES:
            raise HTTPException(400, f"第 {i+1} 张图太大了（上限 4MB）")
        cleaned.append(s_img)
    try:
        chat.ChatAI().require_key()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, str(exc)) from exc
    store.chat_add("user", question)
    job = chat.start_job(question, images=cleaned)
    return _job_sse(job)


@app.get("/api/chat/jobs/{jid}/stream")
async def chat_job_stream(jid: int):
    job = chat.get_job(jid)
    if job is None:
        # 不在内存里：可能是服务重启前的旧任务，按库里的终态回放
        row = store.chat_job_get(jid)
        if not row:
            raise HTTPException(404, "找不到这次对话")
        async def replay_stale():
            yield _sse({"type": "job", "id": jid})
            if row.get("final"):
                yield _sse({"type": "replay", "text": row["final"]})
            if row["status"] == "done":
                yield _sse({"type": "done", "job": jid, "final": row.get("final"), "tools": len(row.get("tools") or [])})
            else:
                yield _sse({"type": "error", "job": jid, "error": row.get("error") or f"任务状态：{row['status']}"})
        return StreamingResponse(replay_stale(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    return _job_sse(job, replay=True)


@app.get("/api/chat/jobs/latest")
def chat_job_latest(running: int = 0):
    """页面重开时：看看有没有还在跑（或刚跑完没看到）的任务，好自动接上。"""
    for job in reversed(list(chat._JOBS.values())):
        if not running or job.status == "running":
            return {"job": {"id": job.id, "status": job.status, "question": job.question}}
    return {"job": None}


@app.get("/api/chat/history")
def chat_history(limit: int = 40):
    return {"items": store.chat_history(limit=limit)}


@app.post("/api/chat/clear")
def chat_clear():
    store.chat_clear()
    return {"ok": True}


@app.post("/api/chat/jobs/{jid}/cancel")
async def chat_cancel(jid: int):
    ok = await chat.cancel_job(jid)
    return {"ok": ok}


@app.post("/api/chat/pending/confirm")
async def chat_pending_confirm(payload: dict = Body(...)):
    """用户点了「待确认卡片」上的按钮 → 这里才真正落库。

    聊天里的 AI 永远只能提议，不能直接改网关。这样即使模型理解错了，
    用户也总是在「真正发生之前」看到并确认。
    """
    # ⚠️ 绝不采信前端回传的整包 action：任何人都能构造一份自己编的 plan 直接落库。
    # 必须凭服务端签发的 confirm_token 取回当时生成的那份，且一次性、30 分钟过期。
    claimed = payload.get("action")
    token = str(payload.get("confirm_token") or (claimed or {}).get("confirm_token") or "")
    try:
        act = chat_tools.take_pending(token, claimed if isinstance(claimed, dict) else None)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    # 执行体与 MCP 的 confirm_action 共用一份，避免两边行为分叉
    try:
        return await pending_mod.execute(
            act, enable=_strict_bool(payload.get("enable"), default=False), actor="chat"
        )
    except pending_mod.PendingError as exc:
        raise HTTPException(400, str(exc)) from exc


# ---------------------------------------------------------------- 可视化编排的能力目录
@app.get("/api/builder/catalog")
def builder_catalog(placement: str = "gateway_only"):
    """给「免 AI 可视化编排」用的设备能力清单。

    前端拿这个渲染「选设备 → 选动作」的可视化界面，
    不需要让用户看到 siid/piid（普通人看不懂，也填不对）。

    `placement` 决定能看见哪些设备：
    - `gateway_only`（默认）：只列中枢网关探测得到的
    - `mihome_only`：只列米家云端能控的
    - `auto`：并集

    默认用 `gateway_only` 是因为可视化编排的默认运行方式就是它 ——
    列出一堆选了却部署不了的设备，比不列更糟。
    """
    want = str(placement or "gateway_only").strip()
    if want not in ("gateway_only", "mihome_only", "auto"):
        raise HTTPException(400, f"不支持的运行方式「{want}」，只能是 gateway_only / mihome_only / auto")

    profile = store.get_home_profile()
    if not profile:
        return {"ready": False, "message": "还没扫描设备，请先到「设备与网关」页扫描全屋设备。",
                "placement": want,
                "trigger_devices": [], "action_devices": [], "virtual_triggers": []}
    try:
        cat = capabilities.build_catalog(profile, placement=want)
    except Exception as exc:  # noqa: BLE001
        log.exception("构建设备能力目录失败")
        raise HTTPException(500, f"构建设备目录失败：{exc}") from exc
    return {"ready": True, "home_name": profile.get("home_name"), **cat}


# ---------------------------------------------------------------- 数据维护（备份保留 / 清理）
@app.get("/api/maintenance/backups")
def maintenance_backups():
    """备份库现状 + 当前保留策略。让用户能确认「我要回滚的那份还在不在」。"""
    cfg = config.load()
    ret = (cfg.get("retention") or {})
    return {
        "stats": store.backup_stats(),
        "policy": {
            "keep_newest_per_target": int(ret.get("backup_keep_per_target", 20)),
            "older_than_days": int(ret.get("backup_keep_days", 90)),
        },
        "note": "清理时**每个自动化都会保留最新若干份**，只删「又老又超量」的，保证永远有得回滚。",
    }


@app.post("/api/maintenance/prune")
def maintenance_prune(payload: dict = Body(default={})):
    """手动触发清理。默认按配置里的保留策略。"""
    cfg = config.load()
    ret = (cfg.get("retention") or {})
    keep_n = int(payload.get("keep_per_target") or ret.get("backup_keep_per_target", 20))
    keep_d = int(payload.get("keep_days") or ret.get("backup_keep_days", 90))
    out: dict[str, Any] = {"backups": store.prune_backups(keep_per_target=keep_n, keep_days=keep_d)}
    if payload.get("chat", True):
        out["chat"] = store.clear_chat_history(keep_days=int(payload.get("chat_days") or ret.get("chat_keep_days", 30)))
    if payload.get("audit", True):
        out["audit"] = store.clear_audit_logs(keep_days=int(payload.get("audit_days") or ret.get("audit_keep_days", 90)))
    store.add_audit_log("user", "prune", "maintenance", "", out)
    return {"ok": True, **out}


# ---------------------------------------------------------------- 健康检查（人话版）
@app.get("/api/health/overview")
async def health_overview():
    """把「L1/L2/L3」翻译成普通人能看懂的健康报告。

    设计原则：**先给结论，再给证据，最后给下一步**。
    不要甩一堆 trigger_count / error_count 让用户自己判断。
    """
    profile = store.get_home_profile() or {}
    devs = profile.get("devices") or []
    dev_map = {str(d.get("did")): d for d in devs}

    offline = [
        {"name": d.get("name"), "room": d.get("room_name"), "did": d.get("did")}
        for d in devs
        if not d.get("online") and not _is_battery_like(d)
    ]

    # 自动化运行情况（来自 verification_tasks）
    managed = {m["id"]: m for m in store.list_managed_automations()}
    runtime = []
    for v in store.list_verifications():
        m = managed.get(v["managed_id"])
        if not m:
            continue
        status_map = {
            "healthy": ("正常", "ok"),
            "watching": ("还在观察", "muted"),
            "attention": ("有点问题", "warn"),
            "cloud_active": ("云端运行", "muted"),
        }
        label, cls = status_map.get(v["status"], (v["status"], "muted"))
        runtime.append({
            "id": m["id"],
            "name": m["name"],
            "status": v["status"],
            "status_label": label,
            "status_class": cls,
            "trigger_count": v["trigger_count"],
            "error_count": v["error_count"],
            "summary": v["summary"],
            "enabled": m["enabled"],
        })

    # 设备实测事实（下发超时等）
    facts = [f for f in store.list_device_facts() if f.get("timeout_count") or f.get("offline_count")]
    facts_out = []
    for f in facts:
        d = dev_map.get(str(f["did"])) or {}
        facts_out.append({
            "did": f["did"],
            "name": d.get("name") or f.get("name") or f["did"],
            "room": d.get("room_name") or "",
            "timeout_count": f["timeout_count"],
            "offline_count": f["offline_count"],
            "needs_retry": bool(f.get("needs_retry_verify")),
            "advice": (
                "这台设备经常收不到指令，建议检查信号或换个位置"
                if f.get("timeout_count") else "这台设备偶尔离线"
            ),
        })

    proposals = [p for p in store.list_proposals("open")]

    # ---- 没连上网关时，先别急着下结论 ----
    #
    # ⚠️ 踩过的坑：首页同时显示「还没连上」和「一切正常，所有自动化都在正常运转」。
    # 因为这段逻辑只统计「有没有自动化在报错」，没连网关时一条数据都读不到，
    # 于是 problems 为空 → 判成 ok。用户看到的是自相矛盾的两句话。
    #
    # 没连上就没有可检查的对象，**必须说「还查不了」，不能说「一切正常」**。
    gw_state = gw_manager().status().get("state")
    if gw_state != "connected":
        has_scanned = bool(devs)
        return {
            "verdict": "还查不了" if has_scanned else "还没开始",
            "detail": (
                "还没连上中枢网关，读不到自动化的运行情况。先连上网关才能检查。"
                if has_scanned
                else "先扫码登录米家、连上中枢网关，然后扫描一次设备。"
            ),
            "level": "warn",
            "gateway_state": gw_state,
            "counts": {
                "managed": len(managed),
                "runtime_checked": 0,
                "problems": 0,
                "open_proposals": len(proposals),
                "offline_devices": len(offline),
                "device_issues": len(facts_out),
            },
            "log_window": "",
            "runtime": [],
            "offline_devices": offline[:20],
            "device_facts": facts_out[:20],
            "proposals": proposals,
        }

    # ---- 汇总结论（这一段是给用户看的第一句话）----
    problems: list[str] = []
    if proposals:
        problems.append(f"{len(proposals)} 条优化建议待你决定")
    bad_runtime = [r for r in runtime if r["status"] == "attention"]
    if bad_runtime:
        problems.append(f"{len(bad_runtime)} 条自动化在报错或可能误关")
    if facts_out:
        problems.append(f"{len(facts_out)} 台设备下发不稳定")
    # ⚠️ 「设备离线」不直接算问题。
    # 实测这家 38 台市电设备离线，但绝大多数是「平时不用就断电」的灯泡/加湿器/足浴盆，
    # 把它们当首页头号告警会天天报、报到用户麻木。
    # 只有当「离线设备被某条启用的自动化当作触发源」时才是真问题 —— 那条自动化永远不会触发。
    orphan_triggers = _offline_devices_in_use(offline, managed)
    if orphan_triggers:
        problems.append(f"{len(orphan_triggers)} 条自动化的触发设备现在离线，它们不会触发")

    if not problems:
        verdict = "一切正常"
        detail = "所有自动化都在正常跑，没有发现需要你处理的问题。"
        level = "ok"
    elif len(problems) <= 2:
        verdict = "有几点需要看一下"
        detail = "；".join(problems) + "。详情见下面。"
        level = "warn"
    else:
        verdict = "有几个问题建议尽快处理"
        detail = "；".join(problems) + "。"
        level = "danger"

    return {
        "verdict": verdict,
        "detail": detail,
        "level": level,
        "gateway_state": gw_state,
        "counts": {
            "managed": len(managed),
            "runtime_checked": len(runtime),
            "problems": len(problems),
            "offline_devices": len(offline),
            "device_issues": len(facts_out),
            "open_proposals": len(proposals),
        },
        "offline_devices": offline[:20],
        "runtime": runtime,
        "device_facts": facts_out[:20],
        "proposals": proposals,
        "log_window": "基于网关最近一页日志（约数小时～一天，取决于设备活跃度）",
    }


def _offline_devices_in_use(offline: list[dict[str, Any]], managed: dict[str, Any]) -> list[dict[str, Any]]:
    """找出「离线但仍被启用中的自动化当触发源」的设备 —— 这才是真问题。"""
    off_dids = {str(d.get("did")) for d in offline}
    if not off_dids:
        return []
    hits: list[dict[str, Any]] = []
    for m in managed.values():
        if not m.get("enabled"):
            continue
        bp = m.get("blueprint") or {}
        for t in bp.get("triggers") or []:
            did = str(t.get("did") or "")
            if did in off_dids:
                hits.append({"automation": m.get("name"), "did": did})
                break
    return hits


def _is_battery_like(d: dict[str, Any]) -> bool:
    """电池类设备（无线开关/门窗磁/温湿度计）长期离线是常态，不该报故障。"""
    try:
        from . import device_facts as df
        return df.is_battery(str(d.get("model") or ""))
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------- 学习（从用户实际操作里学）
@app.post("/api/learning/scan")
def learning_scan(payload: dict = Body(default={})):
    """扫描用户对 AI 产出的反应，提炼成规则。

    只学「系统真能观测到」的信号：用户删掉/停用了 AI 建的规则。
    不碰用户手建的自动化，也不假装能读心。
    """
    try:
        res = learning.scan_user_feedback(min_evidence=int(payload.get("min_evidence") or 1))
    except Exception as exc:  # noqa: BLE001
        log.exception("学习扫描失败")
        raise HTTPException(500, f"学习扫描失败：{exc}") from exc
    return {"ok": True, **res}


@app.get("/api/learning/rules")
def learning_rules():
    """看系统学到了什么（区分「自动学到」和「你自己写的」）。"""
    items = store.list_learned_rules(only_enabled=False)
    for r in items:
        r["auto"] = r.get("source") == "auto_learn"
    return {"items": items, "auto_count": sum(1 for r in items if r["auto"])}
