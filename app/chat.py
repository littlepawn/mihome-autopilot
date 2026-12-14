"""聊天编排：生成跑在独立任务里，SSE 只是「看的人」。

# 为什么这么设计（xgg 项目用血换来的结论，别再重犯）

## 坑 1：生成绑在 HTTP 连接上 → 用户看不到结果
早期把整个生成过程写在 StreamingResponse 的生成器里。客户端一断
（网络抖动、关页面、手机切后台、代理超时），Starlette 就会取消生成器：
assistant 那条永远不落库，白烧一次完整模型调用。
xgg 用 `curl --max-time 6` 复现过——断开 10 秒后库里只剩 user 行。

**本模块的做法**：生成跑在 `asyncio.create_task` 里，token 持续累积到
`ChatJob.text`（节流落库）。SSE 只是订阅者：断开 = 退订，不打断生成。
前端凭 job_id 重连，先拿回已生成部分，再接着收剩下的 token。

## 坑 2：模型只调工具、不说话 → 用户看到空气泡
模型会连着调 4 轮工具却始终不给结论，落库的 assistant 内容就是空字符串。
或者反过来的更隐蔽版本：正文非空，但全是「我先查一下 / 接下来我要确认」
这种过程叙述，一句结论都没有 —— 用户体感就是「聊着聊着没下文了」。

**本模块的做法**（三层，缺一不可）：
  ① 轮数上限 + 最后一轮**强制不给工具**，并明确要求收口
  ② 检测「停在过程叙述」→ 额外要一次纯结论（不带工具、强格式）
  ③ 连强制收尾都失败 → 用工具结果拼一份**有内容**的答复（绝不回「只调了工具」）

## 坑 3：长上下文让上游吐空流
实测总字符超 ~90K 时上游大概率返回空流（既无 text 也无 tool_calls）。
重试同一份超长上下文等于空转。

**本模块的做法**：工具结果按**本轮工具个数**动态分配裁剪额度，
总量封顶 12K 字符；空流时先裁上下文再重试。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any

from . import chat_tools, config, device_facts, learning, store
from .chat_ai import ChatAI, ChatAIError
from .gateway import manager as gw_manager

log = logging.getLogger("autopilot.chat")

# 最多几轮工具调用。留最后一轮强制收口。
MAX_ROUNDS = 10
# 工具结果总字符预算：超了上游容易吐空流
_TOOL_BUDGET_TOTAL = 12000
# job 文本落库节流（秒）
_FLUSH_INTERVAL = 1.0
# 空流重试次数（同一轮内）
_EMPTY_RETRY = 2

_JOBS: dict[int, "ChatJob"] = {}


# ---------------------------------------------------------------- 过程叙述检测
# 模型「只写过程不给结论」的具体措辞。命中结尾就是在说「我准备去查」而不是「查到了什么」。
_PROC_TAIL = (
    "我先查", "我先去", "我先看", "我来查", "我查一下", "我看一下", "我准备",
    "接下来", "现在把", "现在看", "现在我要", "现在需要", "再确认", "让我先",
    "先定位", "拉出来", "我去查", "马上查", "先看", "下一步", "下面我", "接着我",
    "然后我", "我会确认", "我会去", "再去确认", "还需要确认", "需要确认", "待确认",
    "稍后我", "继续查", "我再确认", "看看有没有", "查一下", "我确认一下",
)
# 出现这些词说明「真的说了点什么」
_CONCL_MARK = (
    "结论", "根因", "原因是", "原因在", "所以", "建议", "改成", "改法", "修法",
    "结果是", "查不到", "改不了", "确切", "推断", "定论", "证据是", "导致",
    "属于", "判断为", "实际是", "没有生效", "未生效", "已经生效", "不会触发",
    "会触发", "应当", "因为", "不成立", "成立", "冲突", "离线", "正常",
)
_SENT_SPLIT = re.compile(r"[。！？!?\n]+")


def needs_conclusion(final: str) -> bool:
    """判断这次正文是不是「停在过程叙述、没给结论」。

    判据看**最后一句**，不看整段；而且**先判过程句、再判结论词**。
    顺序反了会误伤：xgg 的实例是结尾「…所以开灯来自米家侧。下一步我会确认
    是哪个传感器触发的」——「所以」出现在句中因果里，先过结论词就直接放行了。
    """
    t = (final or "").strip()
    if not t:
        return False  # 空正文有独立兜底
    if len(t) < 60:
        # 短文本也可能是纯过程叙述（「我来查一下主卧相关的自动化。」）
        return any(x in t for x in _PROC_TAIL)
    head = t[:40].lstrip("*# >")
    if head.startswith("结论"):
        return False  # 已经是收尾格式
    tail = t[-220:]
    sents = [s.strip() for s in _SENT_SPLIT.split(tail) if s.strip()]
    last = sents[-1] if sents else tail
    if any(x in last for x in _PROC_TAIL):
        return True
    if any(m in last for m in _CONCL_MARK):
        return False
    # 兜底用白名单：最后 220 字里一个结论表述都没有，就判成没给结论。
    # 宁可多要一次收尾，也不能让用户看到「没下文」。
    return not any(m in tail for m in _CONCL_MARK)


_CONCL_ASK = (
    "【系统提示，不是用户发言】你上面的回复只写了过程，没有回答用户的问题。"
    "现在不要再调用任何工具，也不要写「我先/现在把/接下来/准备/需要确认」这类句子。"
    "只按下面三行输出，不要标题、不要寒暄：\n"
    "结论：<一句话直接回答用户的问题>\n"
    "证据：<用已经拿到的数据，最多 3 条，带上具体名称或数值>\n"
    "下一步：<要么「无需处理」，要么说具体改什么、影响谁；确实查不到就写查不到的原因>"
)


# ---------------------------------------------------------------- Job
class ChatJob:
    """一次生成的运行时状态。subs 是当前在看这条的 SSE 连接（可能 0 个）。"""

    def __init__(self, jid: int, question: str) -> None:
        self.id = jid
        self.question = question
        self.text = ""
        self.tools: list[dict[str, Any]] = []
        self.pending: list[dict[str, Any]] = []
        self.status = "running"
        self.error: str | None = None
        self.subs: set[asyncio.Queue] = set()
        self.task: asyncio.Task | None = None
        self._last_flush = 0.0

    def publish(self, ev: dict[str, Any]) -> None:
        terminal = ev.get("type") in ("done", "error")
        for q in list(self.subs):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                if terminal:
                    # 终态事件绝不能丢，否则慢客户端 SSE 会永远挂死在 while True
                    try:
                        q.get_nowait()
                        q.put_nowait(ev)
                    except Exception:  # noqa: BLE001
                        pass
            except Exception:  # noqa: BLE001  队列已关不该影响生成
                pass

    def subscribe(self) -> asyncio.Queue:
        # ⚠️ 必须有上限。上面 publish 用的是 put_nowait 并 catch 了 QueueFull，
        # 但队列无上限时那个保护永远不会触发 —— 浏览器卡住/网速慢时
        # 事件会无限堆积在内存里，一个慢连接就能把进程撑大。
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        self.subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.subs.discard(q)

    def append(self, piece: str) -> None:
        if not piece:
            return
        self.text += piece
        now = time.time()
        if now - self._last_flush >= _FLUSH_INTERVAL:
            self._last_flush = now
            try:
                store.chat_job_partial(self.id, self.text)
            except Exception as exc:  # noqa: BLE001
                log.warning("job partial 落库失败：%s", exc)

    def finish(self, status: str, final: str | None = None, error: str | None = None) -> None:
        self.status = status
        self.error = error
        if final is not None:
            self.text = final
        try:
            store.chat_job_finish(self.id, status, final, self.tools, error)
        except Exception as exc:  # noqa: BLE001
            log.warning("job finish 落库失败：%s", exc)
        _JOBS.pop(self.id, None)


# ---------------------------------------------------------------- 系统提示词
def _system_prompt() -> str:
    prof = store.get_home_profile() or {}
    prefix = str(config.load().get("managed_prefix") or "[AP]")
    gw = gw_manager().status()

    dev_brief = []
    for d in (prof.get("devices") or [])[:60]:
        dev_brief.append(
            f"- {d.get('name')}｜{d.get('room_name')}｜{d.get('role')}｜"
            f"{'在线' if d.get('online') else '离线'}｜did={d.get('did')}"
        )
    dev_txt = "\n".join(dev_brief) if dev_brief else "（还没扫描设备）"
    # 型号级实情：只列这家人真实拥有的型号，避免无关噪音挤占上下文
    device_notes = device_facts.glossary_for_ai(prof) or "（暂无该家庭型号的专门注意事项）"
    learned_ctx = learning.learned_context_for_ai(limit=10)
    pitfalls = device_facts.pitfalls_for_ai(limit=6)

    return f"""你是 MiHome AutoPilot 的家庭自动化助手。用户在用一个自建的小米智能家居管理台，
你可以查他的真实家庭数据来回答问题和排错。

## 你面对的人
普通家庭用户，不是程序员。他不懂 siid/piid、不懂协议、不懂「节点」。
所以：**结论要通俗，专业细节放证据里**。不要甩一串 did 或属性号当答案。

## 排查纪律（必须遵守）
1. **先查再说**。用户说「某条自动化没反应」时，顺序是：
   `get_home_overview`（网关连没连）→ `list_automations`（找到那条）
   → `get_automation_detail`（看清链路）→ `diagnose_automation`（看日志断在哪）。
   跳过任何一步就开始猜，答案基本是错的。
2. **区分「没触发」和「触发了但没执行」**。前者看触发条件是否满足，
   后者看日志里链路走到哪个节点断了。这两类问题的修法完全不同。
3. **宁可不关，不可误关**。涉及「无人关灯/关空调」这类自动化时，
   如果有人可能在但被误判为无人，代价是黑灯。所以放宽判定条件一律不建议，
   要调就只往「更保守」的方向调（延长无人时间）。
4. **不确定就说不确定**。查不到数据就说查不到，不要用「应该是……吧」糊过去。

## 改动的边界（硬规则）
- 查询类工具随便用。排查米家 App 侧自动化是否执行/失败时，调用 `get_scene_logs` 查真实智能日志。
- **任何写操作都必须走 `propose_automation` / `request_automation_toggle`**，
  它们只生成待确认卡片，不会真的写入。用户点了确认才算数。
- `propose_automation` **同时支持中枢网关极客版（`preferred_placement="gateway_only"`）、米家 App 云端（`preferred_placement="mihome_only"`）与跨端桥接（`preferred_placement="dual_bridged"`）**。
  创建米家 App 自动化或使用无线开关/遥控器/温湿度触发前，先调 `get_device_capabilities` 获取真实的 TCA `key` / `value`（含 `sub_props`），直接照抄即可，不要猜。
- 用户手建的自动化（名称不带 `{prefix}` 前缀）**你不能改也不能删**。
  用户要求改的话，告诉他去「自动化」页手动操作，或者建议他新建一条托管的。

## 回答格式
- 用户问「为什么」→ 先给**结论**，再给**证据**（具体到设备名/时间/次数），最后给**下一步**。
- 用户要建自动化 → 先确认关键参数（哪个房间、什么条件、持续多久），
  参数齐了再调 `propose_automation`。不要一次问八个问题，一次最多问两个。
- 不要以「我先去查…」「接下来我要确认…」结尾。要说就说已经查到了什么。

## 当前环境
- 中枢网关：{'已连接 ' + gw['host'] if gw['connected'] else '未连接（查询类工具会失败，请提醒用户先连接）'}
- 家庭：{prof.get('home_name', '未扫描')}，设备 {prof.get('device_count', 0)} 台，房间 {prof.get('room_count', 0)} 个
- 托管前缀：{prefix}

{learned_ctx}

## 设备清单（did 已给出，可直接用于工具参数）
{dev_txt}

{device_notes}

{pitfalls}
"""


# ---------------------------------------------------------------- 生成主循环
def _clip(obj: Any, limit: int) -> str:
    s = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, default=str)
    if len(s) <= limit:
        return s
    return s[:limit] + f"…（截断，原 {len(s)} 字符）"


def _trim_messages(messages: list[dict[str, Any]], keep_tail: int = 6) -> list[dict[str, Any]]:
    """把上下文裁到 system + 末尾若干条。

    实测长上下文会让上游稳定吐空流，所以空流时必须裁上下文重试，
    光原样重试等于空转。注意不能把配对的 assistant(tool_calls) 裁掉而留下孤立的
    role="tool" 开头，否则 OpenAI 兼容接口会直接 400 拒收。
    """
    sys_msgs = [m for m in messages if m.get("role") == "system"]
    rest = [m for m in messages if m.get("role") != "system"]
    tail = rest[-keep_tail:] if keep_tail > 0 else []
    while tail and tail[0].get("role") == "tool":
        tail = tail[1:]
    return sys_msgs + tail


async def _force_conclusion(job: ChatJob, ai: ChatAI, messages: list[dict[str, Any]]) -> str:
    """轮次用尽但没给结论时，再要一次纯结论（不带工具）。

    四级降级：原样 → 原样重试 → 裁上下文 → 极限裁剪。
    全空则返回空串，由调用方走「用工具结果拼答复」兜底。
    """
    ask = {
        "role": "user",
        "content": _CONCL_ASK.replace("<一句话直接回答用户的问题>", f"<针对「{job.question}」的回答>"),
    }
    plans = [messages, messages, _trim_messages(messages, 6), _trim_messages(messages, 3)]
    for i, msgs in enumerate(plans):
        try:
            txt = await ai.complete(msgs + [ask], temperature=0.1, max_tokens=1200)
        except Exception as exc:  # noqa: BLE001
            log.warning("强制收尾第 %d 次失败：%s", i + 1, exc)
            continue
        if txt and txt.strip():
            if i:
                log.info("强制收尾第 %d 次成功", i + 1)
            return txt.strip()
    log.warning("强制收尾全部为空，改走工具结果摘要兜底")
    return ""


def _concl_from_tools(job: ChatJob) -> str:
    """最后兜底：用工具结果拼一份**有内容**的答复。

    绝对不能回「模型这一轮只调了工具没给结论（已调用 N 次）」——
    那句话对用户零信息量，正是 xgg 用户抱怨「聊着没反馈」的现场。
    """
    lines = ["结论：这一轮没能拿到模型完整答复（上游连续返回空），但下面这些查询是真的执行成功了，数据有效。", "证据："]
    for c in job.tools[-8:]:
        name = c.get("method") or "?"
        if not c.get("ok"):
            lines.append(f"- {name}：失败（{c.get('error')}）")
            continue
        res = c.get("result")
        snippet = ""
        if isinstance(res, dict):
            for k in ("count", "summary", "total", "name", "verdict", "device_count"):
                if k in res:
                    snippet = f"{k}={res[k]}"
                    break
            if not snippet and res:
                snippet = "字段 " + ", ".join(str(x) for x in list(res)[:4])
        elif isinstance(res, list):
            snippet = f"{len(res)} 条"
        elif res is not None:
            snippet = str(res)[:80]
        lines.append(f"- {name}：成功" + (f"，{snippet}" if snippet else ""))
    lines.append("下一步：把你的问题再发一次（这一轮没给结论是我的问题）。")
    return "\n".join(lines)


async def _chat_worker(job: ChatJob, messages: list[dict[str, Any]], ai: ChatAI) -> None:
    """真正干活的地方。**不 yield**，所有输出走 job.publish。"""
    said: list[str] = []
    try:
        for round_i in range(MAX_ROUNDS):
            last_round = round_i == MAX_ROUNDS - 1
            acc = ""
            calls: list[dict[str, Any]] = []

            if last_round and job.tools:
                # 最后一轮不给工具，并明确要求收口。
                # 实测：给满轮次后模型会一路「我准备去查 X」说到最后，一句结论都没有。
                messages.append({
                    "role": "user",
                    "content": (
                        "【系统提示，不是用户发言】现在不能再调工具了（这一轮的查询额度到了）。"
                        "请直接用上面已经拿到的数据回答用户的问题：给结论和证据，"
                        "或者给出具体改法（改什么、影响谁、怎么回滚），"
                        "或者明确说明你查不到/改不了以及原因。"
                        "**绝对不要对用户说「工具轮次用完」「额度到了」这种内部黑话** —— "
                        "用户不知道也不关心这些。直接给结论就好。"
                    ),
                })

            # 空流重试
            for attempt in range(_EMPTY_RETRY + 1):
                msgs = messages if attempt == 0 else _trim_messages(messages, 6)
                got_empty = False
                acc = ""
                calls = []
                try:
                    async for ev in ai.stream_events(
                        msgs, tools=None if last_round else chat_tools.TOOL_SPECS
                    ):
                        if ev.get("type") == "text":
                            piece = ev.get("text") or ""
                            acc += piece
                            job.append(piece)
                            job.publish({"type": "token", "text": piece})
                        elif ev.get("type") == "tool_calls":
                            calls.extend(ev.get("calls") or [])
                        elif ev.get("type") == "empty":
                            got_empty = True
                except ChatAIError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    log.warning("第 %d 轮流式异常（尝试 %d）：%s", round_i + 1, attempt + 1, exc)
                    got_empty = True
                if acc.strip() or calls:
                    break
                if got_empty and attempt < _EMPTY_RETRY:
                    log.warning("第 %d 轮收到空流，第 %d 次重试（裁剪上下文）", round_i + 1, attempt + 1)
                    await asyncio.sleep(0.4)

            if acc.strip():
                said.append(acc)

            if not calls:
                break

            # 原生协议：assistant 消息必须带 tool_calls，随后逐条补 tool 消息。
            # 用 user 消息伪造工具结果会被模型误读成「用户说的」。
            messages.append({
                "role": "assistant",
                "content": acc.strip() or None,
                "tool_calls": [
                    {
                        "id": c["id"] or f"call_{round_i}_{i}",
                        "type": "function",
                        "function": {"name": c["name"], "arguments": c["arguments"] or "{}"},
                    }
                    for i, c in enumerate(calls)
                ],
            })

            # 同一轮里模型常把同一个工具重复调（实测 `list_devices` 一轮调 3 次，
            # 参数还一样）。重复执行既浪费时间又把上下文顶大，直接复用上次结果。
            _seen: dict[str, dict[str, Any]] = {}

            # 工具结果裁剪额度按**本轮工具个数**动态分配。
            # 实测一次调 16 个工具时每个 clip 6000 能灌进 96K，直接把上游逼到空流。
            per_tool = max(800, min(4000, _TOOL_BUDGET_TOTAL // max(1, len(calls))))
            for i, c in enumerate(calls):
                try:
                    args = json.loads(c["arguments"]) if c["arguments"] else {}
                    if not isinstance(args, dict):
                        args = {}
                except Exception:  # noqa: BLE001
                    args = {}
                _sig = c["name"] + "|" + json.dumps(args, sort_keys=True, ensure_ascii=False)
                if _sig in _seen:
                    res = _seen[_sig]
                else:
                    res = await chat_tools.run_tool(c["name"], args)
                    _seen[_sig] = res
                item = {
                    "method": c["name"],
                    "params": args,
                    "ok": bool(res.get("ok")),
                    "result": res,
                    "error": res.get("error"),
                }
                job.tools.append(item)
                job.publish({"type": "tool", "data": item})
                # 待确认动作单独收集，前端渲染成按钮
                pa = res.get("pending_action")
                if isinstance(pa, dict):
                    job.pending.append(pa)
                    job.publish({"type": "pending", "data": pa})
                messages.append({
                    "role": "tool",
                    "tool_call_id": c["id"] or f"call_{round_i}_{i}",
                    "content": _clip(res, per_tool),
                })
            job.publish({"type": "round", "n": round_i + 2})

        # 每一轮的正文都要收：只取最后一轮会把前面已流给用户的正文全丢掉
        final = "\n\n".join(x.strip() for x in said if x.strip())

        if job.tools and (not final.strip() or needs_conclusion(final)):
            try:
                extra = await _force_conclusion(job, ai, messages)
                if extra:
                    # 结论要排在**前面**：拼成「过程 + 结论」的话，
                    # 用户第一眼看到的还是那一大段铺垫，体感依然是卡住了。
                    if final.strip():
                        final = f"{extra}\n\n——— 以下是排查过程 ———\n\n{final.strip()}"
                    else:
                        final = extra
                    said.append(extra)
            except Exception as exc:  # noqa: BLE001
                log.warning("强制收尾失败，沿用原正文：%s", exc)

        if not final.strip():
            final = _concl_from_tools(job) if job.tools else "这一轮没有产出任何内容，请再发一次试试。"

        store.chat_add("assistant", final, {"tools": job.tools, "pending": job.pending})
        job.finish("done", final)
        # done 事件要带 final：强制收尾会把结论提到最前面，
        # 前端若不整段覆盖，页面会和库里不一致。
        job.publish({
            "type": "done",
            "job": job.id,
            "tools": len(job.tools),
            "final": final,
            "pending": job.pending,
        })
    except asyncio.CancelledError:
        job.finish("cancelled", job.text or None, "已取消")
        job.publish({"type": "error", "job": job.id, "error": "已取消"})
        raise
    except ChatAIError as exc:
        msg = str(exc)
        if job.text.strip():
            msg += "\n\n（上面已经生成的部分仍保留，你可以直接接着问。）"
        job.finish("error", job.text or None, str(exc))
        job.publish({"type": "error", "job": job.id, "error": msg})
    except Exception as exc:  # noqa: BLE001
        log.exception("聊天生成失败")
        detail = f"{type(exc).__name__}: {exc}"
        job.finish("error", job.text or None, detail)
        job.publish({"type": "error", "job": job.id, "error": f"生成过程出错：{detail}"})


# ---------------------------------------------------------------- 对外接口
def start_job(question: str, images: list[str] | None = None) -> ChatJob:
    jid = store.chat_job_start(question)
    job = ChatJob(jid, question)
    _JOBS[jid] = job

    messages: list[dict[str, Any]] = [{"role": "system", "content": _system_prompt()}]
    for r in store.chat_history(limit=20):
        if r["role"] in ("user", "assistant") and r.get("content"):
            messages.append({"role": r["role"], "content": r["content"]})
    # 多模态：有图片时用 OpenAI 的 content 数组格式。
    # ⚠️ 不是所有模型都吃这个格式 —— 不支持视觉的模型会直接 400。
    # 所以带图时把「看图」这件事写清楚，让模型知道该用它看到的画面。
    # ⚠️ 调用方（/api/chat）已经先 store.chat_add("user", question) 落库，
    # 而上面的 chat_history 读回来的最后一条**就是这次提问**。
    # 早期实现再 append 一次，导致同一句话在模型上下文里出现两遍
    # （实测 messages = ['system','user','user']），白白多花 token 也容易让模型困惑。
    _last_is_this = bool(messages) and messages[-1].get("role") == "user" \
        and str(messages[-1].get("content") or "").strip() == question
    if images:
        content: list[dict[str, Any]] = []
        if question:
            content.append({"type": "text", "text": question})
        else:
            content.append({"type": "text", "text": "看看这张图。"})
        for img in images:
            content.append({"type": "image_url", "image_url": {"url": img}})
        if _last_is_this and not images:
            pass
        else:
            messages.append({"role": "user", "content": content})
    elif not _last_is_this:
        messages.append({"role": "user", "content": question})

    job.task = asyncio.create_task(_chat_worker(job, messages, ChatAI()), name=f"chat-job-{jid}")
    return job


def get_job(jid: int) -> ChatJob | None:
    return _JOBS.get(jid)


async def cancel_job(jid: int) -> bool:
    job = _JOBS.get(jid)
    if not job or not job.task:
        return False
    job.task.cancel()
    return True


async def shutdown() -> None:
    """关服时取消所有生成任务。

    ⚠️ 必须 await 取消完成。原来只 cancel() 然后立刻 _JOBS.clear()，
    `_chat_worker` 里 `except asyncio.CancelledError: job.finish("cancelled")`
    大概率来不及跑 → chat_jobs 行永远停在 running，
    下次开页面 /api/chat/jobs/latest?running=1 会接上一个死任务。
    """
    tasks = []
    for job in list(_JOBS.values()):
        if job.task and not job.task.done():
            job.task.cancel()
            tasks.append(job.task)
    if tasks:
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True), timeout=2.0
            )
        except asyncio.TimeoutError:
            pass  # 兜底：2 秒还没收干净就别卡着关服
    _JOBS.clear()
