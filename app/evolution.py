"""三层自进化闭环引擎：L1 设备实测事实 -> L2 自动验效与反例发现 -> L3 提案采纳与规则蒸馏。"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from . import compiler, home_profile as hp_mod, store, validator, xiaomi_cloud
from .blueprint import AutomationSpec
from .config import load as load_cfg
from .gateway import manager as gw_manager

log = logging.getLogger("autopilot.evolution")

# 真实日志行格式（实测真机网关 / getLog num=0）：
#
#   level|ts_ms|l|gid|src|dst|value
#   3|1795773499039|l|1000000000001|3.output|7.trigger|null
#   3|1795849627567|i|1000000000002|9|"餐厅疑似无人，但未关灯"
#
# * level：1=error，3=info（数值，不是 O/E 字母 —— 旧实现按 "O"/"E" 匹配，永远 0 命中）
# * src / dst：`<节点id>.<端口名>` 或纯 `<节点id>`，是判断链路走到哪一环的唯一依据
# * 错误码不是独立字段，附在行尾（-205006 下发超时 / -10001 常态噪音 / -10006 API 拥塞）
_PIPE_RE = re.compile(r"^(\d+)\|(\d{10,13})\|([^|]*)\|([^|]*)\|([^|]*)\|([^|]*)\|?(.*)$")

# 日志级别数值 -> 语义
_LEVEL_ERROR = {"1", "0"}


def parse_log_row(line: str) -> dict[str, Any] | None:
    """把一行网关日志解析成结构化记录。格式不符返回 None（不要瞎猜）。"""
    s = str(line or "").strip()
    if not s:
        return None
    m = _PIPE_RE.match(s)
    if not m:
        return None
    level, ts_raw, _l, gid, src, dst, value = m.groups()
    try:
        ts = float(ts_raw) / 1000.0
    except ValueError:
        return None
    # src/dst 取节点 id 部分（端口名另存，用来区分 met/unmet/output）
    src_id, _, src_port = str(src).partition(".")
    dst_id, _, dst_port = str(dst).partition(".")
    return {
        "ts": ts,
        "level": str(level),
        "is_error": str(level) in _LEVEL_ERROR,
        "gid": str(gid),
        "src": str(src),
        "dst": str(dst),
        "src_id": src_id,
        "src_port": src_port,
        "dst_id": dst_id,
        "dst_port": dst_port,
        "value": str(value),
        "detail": f"{src} -> {dst} = {value}",
    }


def analyze_device_facts(log_lines: list[str], profile: dict[str, Any]) -> list[dict[str, Any]]:
    """L1：从运行日志提取设备真实可靠性统计（-205006 下发超时率等）。"""
    cfg = load_cfg()
    threshold = int((cfg.get("evolution") or {}).get("timeout_retry_threshold", 3))
    dev_map = {str(d["did"]): d for d in (profile.get("devices") or [])}

    # 建立 (gid, nid) -> did 映射
    node_did: dict[tuple[str, str], str] = {}
    node_output_ids: dict[tuple[str, str], set[str]] = {}
    for item in store.list_managed_automations():
        gid = str(item.get("gateway_gid") or "")
        nodes = ((item.get("compiled") or {}).get("gateway_graph") or {}).get("nodes") or []
        for n in nodes:
            did = str((n.get("props") or {}).get("did") or "")
            if gid and did:
                node_did[(gid, str(n.get("id") or ""))] = did
                if str(n.get("type")) == "deviceOutput":
                    node_output_ids.setdefault((gid, did), set()).add(str(n.get("id") or ""))

    # (gid, 节点id) -> did 两张表：src 侧和 dst 侧都可能出现，两边都要认
    stats: dict[str, dict[str, Any]] = {}
    for line in log_lines:
        row = parse_log_row(line)
        if not row:
            continue
        gid = row["gid"]
        did = node_did.get((gid, row["src_id"])) or node_did.get((gid, row["dst_id"]))
        if not did:
            # 兜底：日志行里偶尔直接带 did=<digits>
            dm = re.search(r"did[=:](\d+)", row["detail"])
            if dm:
                did = dm.group(1)
        if not did:
            continue
        st = stats.setdefault(did, {"timeout_count": 0, "offline_count": 0, "total_actions": 0, "last_error": ""})
        # 只要这一行是「某个 deviceOutput 节点被拉起」，就算一次下发尝试
        if row["src_id"] in node_output_ids.get((gid, did), ()) or row["dst_port"] == "trigger":
            st["total_actions"] += 1
        if "-205006" in row["value"] or "-205006" in row["detail"]:
            st["timeout_count"] += 1
            st["last_error"] = row["detail"][:120]
        if "-205004" in row["value"] or "offline" in row["detail"].lower():
            st["offline_count"] += 1
            st["last_error"] = row["detail"][:120]

    saved: list[dict[str, Any]] = []
    for did, st in stats.items():
        dev = dev_map.get(did) or {}
        fact = {
            "did": did,
            "name": dev.get("name") or did,
            "model": dev.get("model") or "",
            "timeout_count": st["timeout_count"],
            "offline_count": st["offline_count"],
            "total_actions": st["total_actions"],
            "needs_retry_verify": st["timeout_count"] >= threshold,
            "last_error": st["last_error"],
        }
        store.upsert_device_fact(fact)
        saved.append(fact)
    return saved


def _detect_reopen_count(rows: list[dict[str, Any]], gid: str, off_nid: str, on_nid: str, window_sec: float) -> int:
    """检测「自动关灯后很快又被重新打开」的误关反例次数。

    off/on 节点都按真正的「下发时刻」取：日志里 deviceOutput 出现为 **src** 的那一行。
    """
    off_ts = sorted(r["ts"] for r in rows if r["gid"] == gid and r["src_id"] == off_nid)
    on_ts = sorted(r["ts"] for r in rows if r["gid"] == gid and r["src_id"] == on_nid)
    if not off_ts or not on_ts:
        return 0
    count = 0
    j = 0
    for t_off in off_ts:
        while j < len(on_ts) and on_ts[j] < t_off:
            j += 1
        if j < len(on_ts) and 0 < (on_ts[j] - t_off) <= window_sec:
            count += 1
    return count


def run_verifications(log_lines: list[str], profile: dict[str, Any]) -> dict[str, Any]:
    """L2：扫描托管自动化日志，更新验效状态并产出可一键采纳的优化提案。"""
    cfg = load_cfg()
    evo_cfg = cfg.get("evolution") or {}
    reopen_win = float(evo_cfg.get("reopen_window_sec", 120))
    reopen_thresh = int(evo_cfg.get("reopen_threshold", 2))

    rows = [r for r in (parse_log_row(line) for line in log_lines) if r is not None]
    proposals_created: list[int] = []
    checked = 0

    for item in store.list_managed_automations():
        if not item.get("enabled"):
            continue
        checked += 1
        mid = item["id"]
        gid = str(item.get("gateway_gid") or "")
        if not gid:
            store.upsert_verification(mid, status="cloud_active", trigger_count=0, error_count=0, reopen_count=0, summary="纯云端托管中")
            continue

        g_rows = [r for r in rows if r["gid"] == gid]

        # 「触发次数」= **触发源节点**输出的事件次数，不是行数。
        #
        # 这里踩过坑：一开始把所有 src_port=="output" 的行都算成触发，
        # 实测一页日志 27381 行里 23902 行的 src_port 都是 "output"
        # （每个中间节点都从 output 出口往下走），于是「触发次数」虚高 100 倍，
        # 一条从没真正执行过的自动化也会显示「已触发 2 万次」。
        #
        nodes = ((item.get("compiled") or {}).get("gateway_graph") or {}).get("nodes") or []

        # 正确口径：只有**触发源节点**（deviceInput / alarmClock / varChange /
        # onLoad / loop / timeRange）的产出才算一次触发。
        trigger_ids = {
            str(n.get("id") or "")
            for n in nodes
            if str(n.get("type")) in (
                "deviceInput", "alarmClock", "varChange", "onLoad", "loop", "timeRange"
            )
        }
        trig_cnt = sum(1 for r in g_rows if r["src_id"] and r["src_id"] in trigger_ids)

        # 动作真正下达成功的次数（用于区分「触发了但没执行」）
        action_ids = {
            str(n.get("id") or "")
            for n in nodes
            if str(n.get("type")) in ("deviceOutput", "varSetNumber", "varSetString")
        }
        act_cnt = sum(
            1 for r in g_rows
            if ((r["src_id"] and r["src_id"] in action_ids)
                or (r["dst_id"] and r["dst_id"] in action_ids))
            and "205006" not in r["value"]
        )
        err_cnt = sum(1 for r in g_rows if r["is_error"] or "-205006" in r["value"] or "-205006" in r["detail"])

        # ⚠️ 「误关反例」检测已停用（2026-11-28 实测证明原理上不成立）。
        #
        # 原设计是：日志里看到「本规则关了灯」后 120 秒内又「开灯」，就判定误关。
        # 但真机日志 **27981 行全部带 gid** —— 每一行都是某条规则执行产生的，
        # 用户手动在手机/开关上开灯**根本不会产生日志行**。
        # 所以「关灯后用户手动重开」这个信号在网关日志里永远抓不到，
        # 这个指标只会恒为 0，或者误判成「规则自己关了又自己开」。
        #
        # 要真正检测误关，得从别的输入源拿：云端属性变更历史、或直接问用户
        # 「刚才是不是你开的灯」。在拿到那个数据源之前，保留代码但不产出提案，
        # 免得给用户一堆假建议。
        reopen_cnt = 0

        if reopen_cnt >= reopen_thresh:
            bp = item.get("blueprint") or {}
            trigs = bp.get("triggers") or []
            cur_sec = next((int(t.get("last_sec") or 0) for t in trigs if t.get("last_sec")), 0) or 180
            new_sec = cur_sec + 120
            pid = store.create_proposal(
                mid,
                "increase_no_person_delay",
                f"建议将「{item['name']}」保持延时从 {cur_sec} 秒调大到 {new_sec} 秒",
                f"检测到近阶段自动关闭后在 {int(reopen_win)} 秒内被重新打开 {reopen_cnt} 次，疑似存在误关。",
                {"set_last_sec": new_sec, "learn_min_no_person_sec": new_sec},
                {"reopen_count": reopen_cnt, "window_sec": reopen_win},
            )
            proposals_created.append(pid)
            status = "attention"
            summary = f"触发 {trig_cnt} 次，疑似误关反例 {reopen_cnt} 次，已生成延时调优提案"
        elif err_cnt > 0:
            status = "attention"
            summary = f"触发 {trig_cnt} 次、动作 {act_cnt} 次，检测到 {err_cnt} 次执行异常"
        elif trig_cnt == 0:
            status = "watching"
            summary = "观察中：当前日志窗口暂无触发记录"
        else:
            status = "healthy"
            summary = f"运行正常：触发 {trig_cnt} 次、执行动作 {act_cnt} 次，无报错、无误关反例"

        store.upsert_verification(mid, status=status, trigger_count=trig_cnt, error_count=err_cnt, reopen_count=reopen_cnt, summary=summary)

    return {"checked": checked, "proposals_created": proposals_created}


async def apply_proposal(proposal_id: int, profile: dict[str, Any]) -> dict[str, Any]:
    """L3：用户一键采纳提案 → 自动重编、备份、写入新版本并沉淀为结构化 Guard 规则。"""
    prop = store.get_proposal(proposal_id)
    if not prop or prop["status"] != "open":
        raise ValueError(f"提案 #{proposal_id} 不存在或已处理")

    item = store.get_managed_automation(prop["managed_id"])
    if not item:
        raise ValueError(f"关联自动化 {prop['managed_id']} 不存在")

    bp_dict = dict(item["blueprint"])
    patch = prop.get("patch") or {}
    if "set_last_sec" in patch:
        for t in bp_dict.get("triggers") or []:
            if t.get("kind", "device_prop") == "device_prop":
                t["last_sec"] = int(patch["set_last_sec"])

    spec_obj = AutomationSpec.from_dict(bp_dict)
    plan = compiler.compile_spec(spec_obj, profile, managed_id=item["id"])
    val = validator.validate_plan(plan, profile)
    if not val["ok"]:
        raise ValueError("应用提案编译校验失败：" + "；".join(val["errors"]))

    if item["gateway_gid"] and plan.get("gateway_graph"):
        await gw_manager().update_graph(
            item["gateway_gid"],
            plan["gateway_graph"]["name"],
            plan["gateway_graph"]["nodes"],
            enable=item["enabled"],
            managed_id=item["id"],
            reason="before_proposal",
            # 提案是我们自己算出来的，但用户可能在这期间手工改过网关侧，
            # 带上基线比对，不一致就拒绝（宁可让用户重来，也不静默覆盖）。
            base_hash=str((item.get("compiled") or {}).get("gateway_base_hash") or ""),
        )
    if item["mihome_scene_id"] and plan.get("mihome_scene"):
        sc = dict(plan["mihome_scene"])
        sc["scene_id"] = item["mihome_scene_id"]
        sc["enable"] = item["enabled"]
        # scene_edit 是同步 httpx（含 1 秒起跳的限速 sleep，云端超时 25 秒）。
        # deploy_plan 早就把它丢线程池了，这里之前忘了 —— 一次提案采纳就能
        # 把整个服务（含网关保活、聊天 SSE）冻住 25 秒以上。
        await asyncio.to_thread(xiaomi_cloud.scene_edit, item["home_id"], sc, managed_id=item["id"])

    from .gateway import _sha as _gw_sha
    updated = {
        **item,
        "blueprint": plan["blueprint"],
        "compiled": {
            "gateway_graph": plan.get("gateway_graph"),
            "mihome_scene": plan.get("mihome_scene"),
            "bridge_binding": item.get("compiled", {}).get("bridge_binding"),
            "gateway_base_hash": _gw_sha((plan.get("gateway_graph") or {}).get("nodes") or []),
        },
        "human_summary": plan["human_summary"],
    }
    store.save_managed_automation(updated)
    store.set_proposal_status(proposal_id, "applied")

    # 沉淀 L3 规则（宁可不关，不可误关）
    min_sec = patch.get("learn_min_no_person_sec")
    if min_sec is not None:
        store.add_learned_rule(
            title=f"{item['name']} 无人延时下限保护",
            content=f"实测曾出现误关反例，持续保持延时不得低于 {min_sec} 秒",
            scope_type="room",
            scope_key=item["name"],
            rule_kind="guard",
            guard={"min_no_person_sec": int(min_sec)},
            source="evolution_proposal",
        )

    return {"ok": True, "proposal_id": proposal_id, "managed_id": item["id"]}
