"""AI 意图规划、双边原子部署与安全回滚引擎。"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from . import ai as ai_mod, bridge as bridge_mod, compiler, config, device_facts, home_profile as hp_mod, store, validator, xiaomi_cloud
from .blueprint import SPEC_SCHEMA_DOC, AutomationSpec
from .gateway import GatewayBusinessError, manager as gw_manager

log = logging.getLogger("autopilot.planner")

_SYSTEM_PROMPT = """你是 MiHome AutoPilot 的智能家居自动化架构师。
请根据用户的自然语言需求与家庭真实设备画像，直接输出一个**通用可组合规则 JSON**（支持任意数量的传感器触发、任意数量条件、任意数量执行动作，绝不限制设备个数）。

规则结构（AutomationSpec）：
{spec_schema}

输出格式必须是一个纯 JSON 对象，且仅限以下两种之一：
1) 当需求存在设备歧义（例如同一房间有多个传感器或灯具，不知道用户指哪些）或缺少关键意图时：
{{
  "status": "clarify",
  "question": "简明扼要的问题",
  "options": ["选项A", "选项B"]
}}

2) 当信息足够时：
{{
  "status": "ready",
  "spec": {{
    "name": "简短中文名称",
    "home_id": "家庭ID",
    "preferred_placement": "auto",
    "reason": "一句话说明规划与变量决策理由",
    "trigger_logic": "any",
    "triggers": [
      {{"kind": "device_prop", "did": "...", "siid": 2, "piid": 1, "operator": "=", "value": true, "last_sec": 0}},
      {{"kind": "device_prop", "did": "...", "key": "event.2.1012", "value": {{"sub_props": {{"attr": [{{"key": "prop.<model>.2.2", "value": 1, "value_type": 1}}], "express": 0}}}}}}
    ],
    "condition_logic": "all",
    "conditions": [],
    "actions": [
      {{"kind": "device_prop", "did": "...", "siid": 2, "piid": 1, "value": true, "delay_sec": 0}}
    ]
  }}
}}

关键约束：
- 只能使用下方家庭画像中真实存在的 `did`，绝不允许编造 `did`。
- **触发条件优先用 `key`，不要用 `siid`/`piid` 去猜。**
  下方「米家侧真实可用的触发条件」里已经给出每个条件真实的 `key`、`sc_id`、`value_type`，
  直接照抄那一行即可。尤其是遥控器/无线开关的按键 ——
  它们是 `event.x.yyyy`，不是 `prop`；同一个 key 上的左右键靠 `value.sub_props` 里的值区分。
  用 siid/piid 猜（例如把「单击右键」写成 `siid=2, piid=1`）会编译失败。
- 房间有多个传感器需要交叉验证（如防误关）时，请全部放入 `triggers` 并设 `trigger_logic="all"`；有多个灯具需要同时控制时，请全部放入 `actions`。
- `last_sec` 与 `delay_sec` 单位均为**秒**。
- 当下方提供了「中枢全局变量」且需求确实涉及全局模式/跨规则共享状态时，请自主决定是否加入 `conditions` (`kind="var"`) 或 `actions` (`kind="var_set"`)，并在 `reason` 中说明理由。

## 输出硬性要求（违反会导致整条流程失败）
- **只输出一个 JSON 对象，从 `{` 开始、到 `}` 结束。**
- **不要在 JSON 前后写任何说明文字、标题、markdown 代码块标记、道歉或解释。**
- 想说的话（比如「这家空调不上报温度」）请放进 `question` 或 `reason` 字段里。
- 拿不准就问：把疑问写进 `status:"clarify"` 的 `question` 里。
- 如果你发现自己想先讲一段分析再给结论 —— 不要写那段分析，直接给 JSON。
"""


def load_mandatory_rules() -> str:
    p = config.knowledge_dir() / "core" / "09-ai-mandatory-rules.md"
    if not p.exists():
        return ""
    return p.read_text(encoding="utf-8")


def _build_messages(
    user_text: str,
    profile: dict[str, Any],
    extra_feedback: str = "",
    *,
    preferred_placement: str = "auto",
    use_variables: bool = True,
    gateway_vars: list[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    sys_msg = _SYSTEM_PROMPT.replace("{spec_schema}", json.dumps(SPEC_SCHEMA_DOC, ensure_ascii=False, indent=2))
    mandatory = load_mandatory_rules()
    if mandatory:
        sys_msg += f"\n\n## AI 必学通用规范（强制遵守）\n{mandatory}"
    # 学到的规则：既包括用户自己写的，也包括系统从「他删过什么/停了什么」自动学到的
    from . import learning
    learned_ctx = learning.learned_context_for_ai(limit=12)
    rules = store.list_learned_rules(only_enabled=True)
    rules_txt = learned_ctx or "\n".join(
        f"- [{r['scope_type']}] {r['title']}: {r['content']}" for r in rules[:20]
    ) or "无"
    facts = [f for f in store.list_device_facts() if f.get("needs_retry_verify")]
    facts_txt = "\n".join(f"- {f['name']}({f['did']}): 超时 {f['timeout_count']} 次" for f in facts[:10]) or "无"

    vars_txt = "未启用或暂无"
    if use_variables and gateway_vars:
        gvars = [v for v in gateway_vars if v.get("is_global")][:25]
        if gvars:
            vars_txt = "\n".join(f"- id={v['id']} | 名称={v['name']} | 类型={v['type']} | 当前值={v['value']}" for v in gvars)

    placement_hint = f"用户指定执行落点：{preferred_placement}（请保留在 blueprint.preferred_placement 中）" if preferred_placement != "auto" else "执行落点：由你根据设备侧智能决策（auto）"

    # 型号级实情：让 AI 一开始就知道「这台设备的属性是 1078 不是 1」
    # 「那台空调不上报」。没有这段，AI 只能凭 spec 猜，猜错就白跑一轮。
    dev_notes = device_facts.glossary_for_ai(profile)
    pitfalls = device_facts.pitfalls_for_ai(limit=5)
    # 米家侧真实可用的触发坐标（含 sc_id / value 形态）。
    # 不注入这段，AI 面对遥控器只会拿 spec 猜 siid/eiid，猜出来的坐标云端查不到。
    mihome_caps = ""
    if preferred_placement in ("mihome_only", "dual_bridged", "auto", ""):
        # 传 user_text：只注入用户这句话里提到的设备，避免 16K 全量把上下文挤爆
        mihome_caps = device_facts.mihome_caps_for_ai(profile, user_text=user_text)

    user_content = (
        f"{hp_mod.compact_prompt_context(profile, focus_text=user_text)}\n\n"
        f"{dev_notes}\n\n"
        f"{mihome_caps}\n\n"
        f"{pitfalls}\n\n"
        f"{placement_hint}\n\n"
        f"中枢全局变量（供自主决策是否复用）：\n{vars_txt}\n\n"
        f"已学习家庭规则：\n{rules_txt}\n\n"
        f"不稳定设备提醒：\n{facts_txt}\n\n"
        f"用户需求：{user_text}"
    )
    if extra_feedback:
        user_content += f"\n\n上一轮编译/校验报错，请修正参数后重新输出 JSON：\n{extra_feedback}"
    return [
        {"role": "system", "content": sys_msg},
        {"role": "user", "content": user_content},
    ]


async def plan_from_text(
    user_text: str,
    profile: dict[str, Any],
    *,
    ai_client: ai_mod.AIClient | None = None,
    preferred_placement: str = "auto",
    use_variables: bool = True,
    gateway_vars: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    client = ai_client or ai_mod.AIClient()
    feedback = ""
    for attempt in range(2):
        try:
            resp = await client.complete_json(
                _build_messages(
                    user_text,
                    profile,
                    feedback,
                    preferred_placement=preferred_placement,
                    use_variables=use_variables,
                    gateway_vars=gateway_vars,
                )
            )
        except ai_mod.AIError:
            # 模型没按 JSON 返回时不直接甩错误 —— 至少把它说的话原样给用户看，
            # 让他知道「AI 其实有想法，只是格式没套对」。小白看到报错只会以为坏了。
            if attempt == 1:
                raise
            feedback = "上一轮没有按 JSON 格式返回。请只输出一个 JSON 对象，不要写任何说明文字。"
            continue
        if resp.get("status") == "clarify":
            return {
                "status": "clarify",
                "question": str(resp.get("question") or "请确认以下细节："),
                "options": [str(x) for x in (resp.get("options") or [])][:4],
            }
        raw_spec = resp.get("spec") or resp.get("blueprint")
        if not isinstance(raw_spec, dict):
            feedback = "缺少 spec 对象"
            continue
        if not raw_spec.get("home_id"):
            raw_spec["home_id"] = str(profile.get("home_id") or "")
        if preferred_placement in ("gateway_only", "mihome_only", "dual_bridged"):
            raw_spec["preferred_placement"] = preferred_placement
        spec_obj = AutomationSpec.from_dict(raw_spec)
        try:
            plan = compiler.compile_spec(spec_obj, profile)
        except compiler.CompileError as exc:
            feedback = str(exc)
            if attempt == 1:
                return {"status": "error", "error": f"编译失败：{exc}"}
            continue
        val = validator.validate_plan(plan, profile)
        if val["ok"]:
            return {"status": "ready", "plan": plan, "validation": val}
        if plan.get("bridge_binding"):
            bridge_mod.release_bridge(plan["bridge_binding"]["id"])
        feedback = "；".join(val["errors"])
        if attempt == 1:
            return {"status": "error", "error": feedback, "validation": val, "plan": plan}
    return {"status": "error", "error": "未能生成有效自动化方案"}


def compile_and_validate(spec_dict: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    """免 LLM 路径：直接将通用规则 IR 编译并校验。"""
    if not spec_dict.get("home_id"):
        spec_dict = {**spec_dict, "home_id": str(profile.get("home_id") or "")}
    spec_obj = AutomationSpec.from_dict(spec_dict)
    plan = compiler.compile_spec(spec_obj, profile)
    val = validator.validate_plan(plan, profile)
    return {"plan": plan, "validation": val}


def _node_hash(graph: dict[str, Any] | None) -> str:
    """节点指纹，用于「取材版本 vs 写入时版本」比对。"""
    from .gateway import _sha
    if not isinstance(graph, dict):
        return ""
    return _sha(graph.get("nodes") or [])


async def deploy_plan(
    plan: dict[str, Any],
    profile: dict[str, Any],
    *,
    enable: bool = False,
) -> dict[str, Any]:
    """双边原子化部署：校验通过后写入中枢网关和/或米家云端；第二步失败时回滚第一步。"""
    val = validator.validate_plan(plan, profile)
    if not val["ok"]:
        raise ValueError("校验未通过，拒绝部署：" + "；".join(val["errors"]))

    mid = str(plan["managed_id"])
    home_id = str(plan.get("home_id") or profile.get("home_id") or "")
    gw_gid = ""
    mihome_sid = ""
    bridge_id = str((plan.get("bridge_binding") or {}).get("id") or "")

    gw = gw_manager()
    bridge_binding = plan.get("bridge_binding")
    if bridge_binding:
        store.save_bridge_allocation({**bridge_binding, "managed_id": mid})
    try:
        if plan.get("gateway_graph"):
            g = plan["gateway_graph"]
            res_gw = await gw.create_graph(
                g["name"],
                g["nodes"],
                enable=enable,
                managed_id=mid,
                reason="deploy_plan",
            )
            gw_gid = str(res_gw["gid"])
            # 读回复核失败 = 网关收下了但节点数对不上，图可能只写了一半。
            # 以前只取 ["gid"] 就把 ok 丢了 —— 部署「成功」返回给用户，
            # 实际网关上是张残缺的图，运行时静默不工作，比直接失败更难查。
            if not res_gw.get("ok", True):
                raise ValueError(
                    f"自动化已提交到网关，但读回校验没通过（期望 "
                    f"{res_gw.get('node_count')} 个节点，实际数量不符）。"
                    "为避免留下半张图，已回滚；请重试一次，若反复出现请告诉我。"
                )

        if plan.get("mihome_scene"):
            sc = dict(plan["mihome_scene"])
            sc["enable"] = bool(enable)
            # xiaomi_cloud 是同步 httpx + 线程锁内 sleep，必须丢线程池跑。
            # 直接在事件循环里调会把整个服务（含网关保活心跳）冻结 25s 以上。
            res_mh = await asyncio.to_thread(xiaomi_cloud.scene_edit, home_id, sc, managed_id=mid)
            mihome_sid = str(res_mh["scene_id"])
    except GatewayBusinessError as exc:
        # 网关**接受连接但拒绝了这次请求**（参数不合法，如 -10002 Invalid node parameter）。
        #
        # 这种情况必须单独处理，不能走下面的通用补偿：
        # ① 第一张图根本没建成功（网关拒收），`gw_gid` 是空的，没什么可删；
        # ② 更关键的是**不要触发重连** —— 连接是好的，重连反而要新的 6 位登录码，
        #    用户会看到「登录码错误或已过期」这种完全误导的提示。
        #
        # 实测踩过：一次参数非法把整个网关连接搞断，重连需要新码，
        # 用户以为是登录码问题，真实原因是编译器生成了网关不接受的节点参数。
        if bridge_id:
            bridge_mod.release_bridge(bridge_id)
        raise ValueError(
            f"中枢网关拒绝了这个自动化（不是连接问题，是参数不合法）：{exc}。"
            "这通常意味着某个设备的属性不支持这种写法，"
            "请把设备名和想要的效果告诉我，我换个写法再试。"
        ) from exc
    except Exception:
        # 原子性补偿：第二步失败时撤销第一步与桥接分配
        # 注意：此时尚未写托管台账，gw_gid 正是本轮刚创建的图，必须传 allow_unmanaged=True 否则会被安全护栏拦截留下孤儿图
        if gw_gid:
            try:
                await gw.delete_graph(gw_gid, managed_id=mid, allow_unmanaged=True)
            except Exception as rb_exc:
                log.error("Rollback gateway graph %s failed: %s", gw_gid, rb_exc)
        if bridge_id:
            bridge_mod.release_bridge(bridge_id)
        raise

    item = {
        "id": mid,
        "name": plan["name"],
        "template": plan["template"],
        "placement": plan["placement"],
        "home_id": home_id,
        "gateway_gid": gw_gid,
        "mihome_scene_id": mihome_sid,
        "bridge_id": bridge_id,
        "enabled": enable,
        "blueprint": plan["blueprint"],
        "compiled": {
            "gateway_graph": plan.get("gateway_graph"),
            "mihome_scene": plan.get("mihome_scene"),
            "bridge_binding": plan.get("bridge_binding"),
            # 我方最后写进网关的节点指纹。回滚/更新前拿它和网关现状比对，
            # 不一致就说明用户自己改过，绝不能覆盖。
            "gateway_base_hash": _node_hash(plan.get("gateway_graph")),
        },
        "human_summary": plan.get("human_summary") or {},
        "status": "active",
    }
    store.save_managed_automation(item)
    # 部署即启用 = 用户「真的用了它」。这条信号必须记，否则学习闭环永远
    # 看不到「这条规则被启用过」（见 toggle_managed 里的说明）。
    if enable:
        store.add_audit_log(
            "user", "toggle_managed", "managed_automation", str(mid),
            {"enable": True, "via": "deploy"},
        )
    store.upsert_verification(mid, status="watching", trigger_count=0, error_count=0, reopen_count=0, summary="已部署，等待首轮日志验效")
    return {"ok": True, "item": item, "validation": val}


async def toggle_managed(managed_id: str, enable: bool) -> dict[str, Any]:
    item = store.get_managed_automation(managed_id)
    if not item or item["status"] == "deleted":
        raise ValueError(f"找不到托管自动化 {managed_id}")
    if item.get("status") == "gone":
        raise ValueError(
            "这条自动化在米家 App 里已经被删掉了，云端没有这个场景，启停不了。\n"
            "列表里点「清理记录」把本地残留清掉即可。"
        )
    # 双边启停要一起成功或一起失败：先做网关侧，云端失败就把网关侧退回原状态。
    # 早期没有补偿，云端一抛错就留下「网关已停用、云端还在跑」的分裂状态。
    did_gateway = False
    if item["gateway_gid"]:
        await gw_manager().set_graph_enabled(item["gateway_gid"], enable, managed_id=managed_id)
        did_gateway = True
    try:
        if item["mihome_scene_id"]:
            await asyncio.to_thread(
                xiaomi_cloud.scene_set_status, item["mihome_scene_id"], enable, managed_id=managed_id
            )
    except Exception as exc:
        if did_gateway:
            try:
                await gw_manager().set_graph_enabled(item["gateway_gid"], not enable, managed_id=managed_id)
            except Exception as rb_exc:  # noqa: BLE001
                log.error("云端启停失败后网关侧回退也失败（%s），当前双边状态不一致", rb_exc)
        raise ValueError(f"云端启停失败，已回退网关侧：{exc}") from exc
    store.update_managed_status(managed_id, enabled=enable)
    # ⚠️ 必须写这条审计。
    #
    # `learning.scan_user_feedback` 靠 `action="toggle_managed"` 判断
    # 「这条规则用户到底启用过没有」，它同时也是「用户是否真的在用它」的信号。
    # 网页上的启停如果不写审计，学习闭环就只对 MCP 路径有效，
    # 用户在页面上操作一万次也学不到东西 —— 功能看着在，实际是空的。
    store.add_audit_log(
        "user", "toggle_managed", "managed_automation", str(managed_id),
        {"enable": bool(enable), "via": "web"},
    )
    return {"ok": True, "id": managed_id, "enabled": enable}


async def delete_managed(managed_id: str) -> dict[str, Any]:
    """删除一条托管自动化（双边）。

    早先是「网关删 → 云端删 → 记删除」，任一步抛错就直接向上抛，
    此时台账还是 active —— 用户看到「删除失败」，但网关那边图已经没了，
    留下一个谁都对不上的状态。

    现在改成：先把台账置 deleting（意图记下来），逐面尽力删，最后按结果定状态。
    单面失败不会阻断另一面，并把失败明细回给用户。
    """
    item = store.get_managed_automation(managed_id)
    if not item:
        raise ValueError(f"找不到托管自动化 {managed_id}")

    store.update_managed_status(managed_id, enabled=False, status="deleting")

    removed: list[str] = []
    failed: list[dict[str, str]] = []

    if item["gateway_gid"]:
        try:
            await gw_manager().delete_graph(item["gateway_gid"], managed_id=managed_id)
            removed.append("gateway_graph")
        except Exception as exc:  # noqa: BLE001
            log.warning("删除网关侧失败（%s）：%s", managed_id, exc)
            failed.append({"target": "gateway_graph", "error": str(exc)})

    if item["mihome_scene_id"]:
        try:
            await asyncio.to_thread(
                xiaomi_cloud.scene_delete, item["mihome_scene_id"], managed_id=managed_id
            )
            removed.append("mihome_scene")
        except Exception as exc:  # noqa: BLE001
            log.warning("删除云端侧失败（%s）：%s", managed_id, exc)
            failed.append({"target": "mihome_scene", "error": str(exc)})

    if item["bridge_id"]:
        try:
            bridge_mod.release_bridge(item["bridge_id"])
            removed.append("bridge")
        except Exception as exc:  # noqa: BLE001
            failed.append({"target": "bridge", "error": str(exc)})

    if failed:
        # 留 deleted 会让用户在列表里看不到、也无法再点一次删除去补救；
        # 留 active 又会显示一条已经不存在的规则。折中：标 need_cleanup，
        # 让它继续出现在列表里，用户能再点一次。
        store.update_managed_status(managed_id, enabled=False, status="need_cleanup")
        store.add_audit_log("system", "delete_partial", "managed", managed_id,
                            {"removed": removed, "failed": failed})
        return {
            "ok": False,
            "id": managed_id,
            "deleted": False,
            "removed": removed,
            "failed": failed,
            "message": "部分面没删成功，这条已标记为「待清理」，可以再点一次删除。",
        }

    store.update_managed_status(managed_id, enabled=False, status="deleted")
    store.add_audit_log("system", "delete", "managed", managed_id, {"removed": removed})
    return {"ok": True, "id": managed_id, "deleted": True, "removed": removed}


_ROLLBACK_REASONS = ("before_update", "before_proposal", "before_scene_edit")


async def rollback_managed(managed_id: str) -> dict[str, Any]:
    """一键回滚至最近一次改前备份（若仅创建无旧版本则执行安全撤回删除）。

    双边规则必须**两面一起回滚**。早期实现是「找到第一份匹配备份就 break」，
    结果一次 before_update 同时产生 gateway + mihome 两份备份时只还原了排在前面的
    网关侧，云端仍留在新版本 —— 双边规则永久分裂，而且用户看不出来。
    现在按 target_type 分组，各取最近一份分别还原；单面失败只记录该面失败，
    不阻断另一面（网关图被人手动删了，云端照样该回滚）。
    """
    item = store.get_managed_automation(managed_id)
    if not item:
        raise ValueError(f"找不到托管自动化 {managed_id}")

    # ⚠️ P0 修复：必须在 SQL 里按 reason 过滤，不能「先取 20 条再筛」。
    # 每次启停会写 2 份 before_toggle / before_scene_toggle，
    # 用户反复启停 10 次就会把真正的 before_update 挤出窗口 →
    # `latest` 变空 → 走进「新建后从未修改过」分支 → **把整条自动化删掉**。
    bks = store.list_backups(
        limit=20,  # 放宽窗口，避免双边规则单面多次修改把另一面的最新改前备份挤出
        managed_id=managed_id,
        reasons=list(_ROLLBACK_REASONS),
    )
    latest: dict[str, dict[str, Any]] = {}
    for bk in bks:
        tt = bk["target_type"]
        if tt in ("gateway_graph", "mihome_scene") and tt not in latest:
            latest[tt] = bk  # list_backups 按 id DESC，第一条即最近

    restored: list[str] = []
    failed: list[dict[str, str]] = []
    diverged: list[dict[str, Any]] = []

    bk_gw = latest.get("gateway_graph")
    if bk_gw and item["gateway_gid"]:
        snap = bk_gw["snapshot"] or {}
        cfg_name = ((snap.get("cfg") or {}).get("userData") or {}).get("name") or item["name"]
        en = bool((snap.get("cfg") or {}).get("enable", True))
        # 分歧检查：网关现状如果既不是我方最后写入的版本、也不是这份备份的版本，
        # 说明用户在这期间自己改过 —— 直接回滚会抹掉他的改动，默认跳过。
        base_hash = str((item.get("compiled") or {}).get("gateway_base_hash") or "")
        cur_hash = ""
        try:
            live = await gw_manager().get_graph(item["gateway_gid"])
            from .gateway import _sha
            cur_hash = _sha(live.get("nodes") or [])
        except Exception as exc:  # noqa: BLE001
            log.warning("回滚前读取网关现状失败：%s", exc)
        if base_hash and cur_hash and cur_hash != base_hash:
            diverged.append({
                "target": "gateway_graph",
                "reason": "这条自动化在你回滚前已被修改过（可能是你自己在极客版后台改的），"
                          "为免覆盖你的改动，网关侧没有回滚。",
                "current_hash": cur_hash,
                "base_hash": base_hash,
            })
            log.info("回滚跳过网关侧：现状 %s ≠ 基线 %s", cur_hash, base_hash)
        else:
            try:
                restored_nodes = snap.get("nodes") or []
                await gw_manager().update_graph(
                    item["gateway_gid"], cfg_name, restored_nodes,
                    enable=en, managed_id=managed_id, reason="rollback",
                )
                # 同步刷新台账里的基线指纹，避免下次再回滚/进化时被误判为「用户手工改过」
                from .gateway import _sha
                item.setdefault("compiled", {})["gateway_base_hash"] = _sha(restored_nodes)
                store.save_managed_automation(item)
                restored.append("gateway_graph")
            except Exception as exc:  # noqa: BLE001
                log.warning("回滚网关侧失败：%s", exc)
                failed.append({"target": "gateway_graph", "error": str(exc)})

    bk_mh = latest.get("mihome_scene")
    if bk_mh and item["mihome_scene_id"]:
        try:
            await asyncio.to_thread(
                xiaomi_cloud.scene_edit, item["home_id"], bk_mh["snapshot"] or {}, managed_id=managed_id
            )
            restored.append("mihome_scene")
        except Exception as exc:  # noqa: BLE001
            log.warning("回滚云端侧失败：%s", exc)
            failed.append({"target": "mihome_scene", "error": str(exc)})

    if not restored and not failed and not diverged:
        # 新建后从未修改过：回滚等价于安全撤回。
        #
        # ⚠️ 必须同时排除 diverged。踩过的坑：网关侧因为「用户改过、为免覆盖」
        # 被跳过时，`restored` 和 `failed` 都是空的 → 走进这里 →
        # **把用户手工改过的自动化连根删掉**。跳过本意是「保护你的改动」，
        # 结果变成了「连你改过的东西一起删」。
        # 分歧时应该返回 diverged_skipped 让用户自己决定，而不是替他删。
        # ⚠️ 必须检查删除结果 —— 原来直接 `await delete_managed()` 丢弃返回值、
        # 无条件 return ok:True，前端照样弹「已回滚」，而删除可能整面失败。
        res = await delete_managed(managed_id)
        if not res.get("ok", False):
            return {
                "ok": False,
                "action": "revert_creation_failed",
                "id": managed_id,
                "message": "这条自动化是新建的（没有旧版本可还原），撤回时删除没成功，请到自动化列表里手动删一次。",
                "detail": res,
            }
        return {"ok": True, "action": "reverted_creation", "id": managed_id}
    if failed and not restored:
        raise ValueError("回滚失败：" + "；".join(f"{f['target']} {f['error']}" for f in failed))
    out: dict[str, Any] = {"ok": True, "action": "restored_snapshot", "restored": restored, "id": managed_id}
    if diverged:
        out["skipped_diverged"] = diverged
        # 有面被跳过时**不能算成功**：否则前端 toast「已回滚」，
        # 而用户在极客版后台的改动其实被静默保护了，双方认知不一致。
        out["ok"] = False
        out["action"] = "diverged_skipped"
        out["message"] = (
            "这条自动化在你回滚前已被改过（可能是你自己在极客版后台改的），"
            "为免覆盖你的改动，网关侧没有回滚。请确认后手动处理。"
        )
    if failed:
        out["partial"] = True
        out["failed"] = failed
        out["ok"] = False
        out.setdefault("message", "部分面回滚失败，详见 failed。")
    return out
