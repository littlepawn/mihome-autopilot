"""米家 App 侧「智能日志」（/app/scene/history）与中枢网关结构化日志解析。

接口依据（2026-11-30 反编译 + 实测复核）：
    POST /app/scene/history
    data = {
      "command": "history",
      "limit": 200,
      "timestamp": <unix 秒>,
      "home_id": <int>,
      "owner_uid": <int>,
    }

判失败标准：msg[].error != 0 或 msg[].local_error != 0。
fail_level：0=全部成功 / 1=部分动作失败 / 2=全部动作失败。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from . import config, store

log = logging.getLogger("autopilot.scenelog")

_PAGE_LIMIT = 200


def _now() -> int:
    return int(time.time())


def _ensure_table() -> None:
    with store._LOCK:
        c = store._connect()
        try:
            c.execute("""
                CREATE TABLE IF NOT EXISTS scene_log (
                    key TEXT PRIMARY KEY,
                    ts REAL NOT NULL,
                    scene_id TEXT NOT NULL DEFAULT '',
                    name TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT '',
                    ok INTEGER NOT NULL DEFAULT 1,
                    fail_level INTEGER NOT NULL DEFAULT 0,
                    error TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    targets TEXT NOT NULL DEFAULT '',
                    detail TEXT NOT NULL DEFAULT '[]',
                    fetched_at REAL NOT NULL
                )
            """)
            cols = {r[1] for r in c.execute("PRAGMA table_info(scene_log)")}
            if "fail_level" not in cols:
                c.execute("ALTER TABLE scene_log ADD COLUMN fail_level INTEGER NOT NULL DEFAULT 0")
            c.execute("CREATE INDEX IF NOT EXISTS idx_scene_log_ts ON scene_log(ts DESC)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_scene_log_ok ON scene_log(ok, ts DESC)")
            c.commit()
        finally:
            c.close()


def _key_of(h: dict[str, Any]) -> str:
    """稳定去重键：场景 id + 时间 + 来源 + 动作签名。"""
    sid = str(h.get("userSceneId") or h.get("scene_id") or "")
    src = str(h.get("from") or "")
    msgs = h.get("msg") or []
    sig = ",".join(
        f"{m.get('target') or m.get('us_id') or ''}:{m.get('methodDesc') or ''}"
        for m in msgs[:4]
    )
    return f"{sid}:{h.get('time')}:{src}:{sig}"


def save(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """落库并返回新出现的失败记录。"""
    if not items:
        return []
    _ensure_table()
    new_fail: list[dict[str, Any]] = []
    now = time.time()
    with store._LOCK:
        c = store._connect()
        try:
            for h in items:
                key = _key_of(h)
                msgs = h.get("msg") or []
                errs = [str(m.get("error")) for m in msgs if m.get("error") not in (0, None)]
                lerrs = [str(m.get("local_error")) for m in msgs if m.get("local_error") not in (0, None)]
                all_err = errs + [e for e in lerrs if e not in errs]
                ok = 0 if all_err else 1
                n_msg = len(msgs)
                n_bad = sum(
                    1 for m in msgs
                    if m.get("error") not in (0, None) or m.get("local_error") not in (0, None)
                )
                fail_level = 0 if n_bad == 0 else (2 if n_bad >= n_msg else 1)
                reasons = sorted({str(m.get("local_reason")) for m in msgs if m.get("local_reason")})
                targets = [str(m.get("targetDesc") or "").strip() for m in msgs if m.get("targetDesc")]
                existed = c.execute("SELECT 1 FROM scene_log WHERE key=?", (key,)).fetchone()
                c.execute(
                    "INSERT OR REPLACE INTO scene_log"
                    "(key,ts,scene_id,name,source,status,ok,fail_level,error,reason,"
                    " targets,detail,fetched_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        key,
                        float(h.get("time") or 0),
                        str(h.get("userSceneId") or ""),
                        str(h.get("name") or ""),
                        str(h.get("from") or ""),
                        str(h.get("status") or ""),
                        ok,
                        fail_level,
                        ",".join(all_err),
                        ",".join(reasons),
                        ",".join(targets),
                        json.dumps(msgs, ensure_ascii=False),
                        now,
                    ),
                )
                if not existed and ok == 0:
                    new_fail.append({
                        "ts": float(h.get("time") or 0),
                        "name": str(h.get("name") or ""),
                        "scene_id": str(h.get("userSceneId") or ""),
                        "targets": targets,
                        "error": ",".join(all_err),
                        "reason": ",".join(reasons),
                        "fail_level": fail_level,
                        "n_msg": n_msg,
                        "n_bad": n_bad,
                        "detail": msgs,
                    })
            c.commit()
        finally:
            c.close()
    return new_fail


def query(
    limit: int = 200,
    only_fail: bool = False,
    since: float = 0,
    min_level: int = 0,
    q: str = "",
) -> list[dict[str, Any]]:
    """查询本地已落库的米家智能日志。"""
    _ensure_table()
    sql = (
        "SELECT ts,scene_id,name,source,status,ok,fail_level,error,reason,"
        "targets,detail FROM scene_log WHERE ts>=?"
    )
    args: list[Any] = [float(since or 0)]
    if only_fail:
        sql += " AND ok=0"
    if min_level:
        sql += " AND COALESCE(fail_level,0)>=?"
        args.append(int(min_level))
    if q and q.strip():
        like = f"%{q.strip()}%"
        sql += " AND (name LIKE ? OR targets LIKE ? OR error LIKE ? OR reason LIKE ?)"
        args.extend([like, like, like, like])
    sql += " ORDER BY ts DESC LIMIT ?"
    args.append(max(1, min(int(limit), 1000)))
    with store._LOCK:
        c = store._connect()
        try:
            rows = c.execute(sql, args).fetchall()
        finally:
            c.close()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        try:
            d["detail"] = json.loads(d.get("detail") or "[]")
        except Exception:  # noqa: BLE001
            d["detail"] = []
        d["targets"] = [t for t in str(d.get("targets") or "").split(",") if t]
        out.append(d)
    return out


def stats(hours: float = 24) -> dict[str, Any]:
    _ensure_table()
    cut = _now() - hours * 3600
    with store._LOCK:
        c = store._connect()
        try:
            row = c.execute(
                "SELECT COUNT(*) n, SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END) fail, "
                "SUM(CASE WHEN COALESCE(fail_level,0)=1 THEN 1 ELSE 0 END) partial, "
                "SUM(CASE WHEN COALESCE(fail_level,0)=2 THEN 1 ELSE 0 END) full_cnt, "
                "MAX(ts) last FROM scene_log WHERE ts>=?",
                (cut,),
            ).fetchone()
            last_any = c.execute("SELECT MAX(ts) t, MAX(fetched_at) f FROM scene_log").fetchone()
        finally:
            c.close()
    return {
        "hours": hours,
        "total": int(row["n"] or 0),
        "failed": int(row["fail"] or 0),
        "partial_failed": int(row["partial"] or 0),
        "full_failed": int(row["full_cnt"] or 0),
        "last_event_ts": float(row["last"] or 0),
        "last_fetch_at": float(last_any["f"] or 0),
    }


def prune(*, keep_days: int = 30) -> dict[str, int]:
    _ensure_table()
    cut = time.time() - max(1, int(keep_days)) * 86400
    with store._LOCK:
        c = store._connect()
        try:
            cur = c.execute("DELETE FROM scene_log WHERE ts < ?", (cut,))
            c.commit()
            return {"deleted": int(cur.rowcount or 0)}
        finally:
            c.close()


def _resolve_home_id() -> int:
    cfg = config.load()
    raw = str((cfg.get("gateway") or {}).get("home_id") or "").strip()
    if not raw:
        raw = str(store.get_current_home_id() or "").strip()
    if not raw:
        from . import xiaomi_cloud
        hs = xiaomi_cloud.homes()
        if hs:
            raw = str(hs[0].get("id") or "").strip()
    if not raw or not raw.isdigit():
        raise ValueError("尚未获取家庭 home_id，请先扫描家庭或选择家庭")
    return int(raw)


def _fetch_sync(limit: int, since_ts: int | None) -> dict[str, Any]:
    from . import xiaomi_cloud

    cred = xiaomi_cloud.load_cred()
    if not cred.get("serviceToken"):
        raise xiaomi_cloud.CloudError("小米云未登录")
    hid = _resolve_home_id()
    uid = int(cred.get("userId") or 0)
    payload = {
        "command": "history",
        "limit": int(limit),
        "timestamp": int(since_ts or _now()),
        "home_id": hid,
        "owner_uid": uid,
    }
    d = xiaomi_cloud._api("/app/scene/history", payload, cred)
    return d.get("result") or {}


async def fetch(limit: int = _PAGE_LIMIT, since_ts: int | None = None) -> dict[str, Any]:
    """拉取一页米家智能日志并落库。"""
    try:
        res = await asyncio.to_thread(_fetch_sync, limit, since_ts)
    except Exception as exc:  # noqa: BLE001
        log.info("[scenelog] 拉取失败：%s", exc)
        return {"ok": False, "error": str(exc)[:200], "count": 0, "new_failures": []}
    hist = res.get("history") or []
    new_fail = await asyncio.to_thread(save, hist)
    ts_list = [float(h.get("time") or 0) for h in hist if h.get("time")]
    page_oldest = min(ts_list) if ts_list else 0.0
    return {
        "ok": True,
        "count": len(hist),
        "new_failures": new_fail,
        "has_more": bool(res.get("hasMore")),
        "page_oldest_ts": page_oldest,
    }


def _oldest_ts() -> float:
    _ensure_table()
    with store._LOCK:
        c = store._connect()
        try:
            r = c.execute("SELECT MIN(ts) t FROM scene_log").fetchone()
        finally:
            c.close()
    return float(r["t"] or 0)


async def sync(hours: float = 72) -> dict[str, Any]:
    """补齐最近一段时间的米家智能日志（最多翻 20 页防跑飞）。"""
    total = 0
    cursor = _now()
    cut = _now() - int(hours * 3600)
    new_fail: list[dict[str, Any]] = []
    for _ in range(20):
        r = await fetch(limit=_PAGE_LIMIT, since_ts=cursor)
        if not r.get("ok"):
            return {
                "ok": False,
                "error": r.get("error"),
                "count": total,
                "new_failures": new_fail,
            }
        cnt = int(r.get("count") or 0)
        total += cnt
        new_fail.extend(r.get("new_failures") or [])
        if cnt == 0:
            break
        # 用「本页拉回的最旧时间戳」推进翻页游标，而不是整张表的 MIN(ts)；
        # 否则库里已有更早历史记录时第一页就会误判已到头，中间漏拉。
        page_oldest = float(r.get("page_oldest_ts") or 0)
        if not page_oldest or page_oldest <= cut or not r.get("has_more"):
            break
        cursor = int(page_oldest) - 1
    return {"ok": True, "count": total, "new_failures": new_fail}


# ---------------------------------------------------------------- 中枢网关结构化日志
def parse_gateway_logs(
    raw_rows: list[str],
    gid_names: dict[str, str],
    *,
    hours: float = 2.0,
    only_error: bool = False,
    q: str = "",
    limit: int = 500,
) -> list[dict[str, Any]]:
    """把中枢网关 getLog 原始文本行解析为结构化可读列表。

    格式：seq|ts_ms|kind|gid|node|...
      kind=='e' → 错误行（r[5]=code, r[6]=msg）
      kind=='i' → 节点输入/回执（只保留 success 回执，避免噪音刷屏）
    """
    cut = int((time.time() - max(0.1, float(hours)) * 3600) * 1000)
    out: list[dict[str, Any]] = []
    q_low = (q or "").strip().lower()
    for line in raw_rows or []:
        parts = str(line).split("|")
        if len(parts) < 5:
            continue
        try:
            ts_ms = int(parts[1])
        except ValueError:
            continue
        if ts_ms < cut:
            continue
        kind = parts[2].strip()
        gid = parts[3].strip()
        node = parts[4].strip()
        gname = gid_names.get(gid, gid)
        item: dict[str, Any] | None = None
        if kind == "r" and len(parts) == 5:
            cfg_raw = node
            state_txt = "规则配置变更"
            try:
                cfg_obj = json.loads(cfg_raw)
                if isinstance(cfg_obj, dict) and isinstance(cfg_obj.get("enable"), bool):
                    state_txt = "规则启用" if cfg_obj["enable"] else "规则停用"
            except Exception:  # noqa: BLE001
                pass
            item = {
                "ts": ts_ms / 1000.0,
                "kind": "rule",
                "ok": 1,
                "gid": gid,
                "name": gname,
                "node": "",
                "code": "",
                "msg": state_txt,
                "text": f"{gname}｜{state_txt}",
            }
        elif kind == "e" and len(parts) >= 6:
            code = parts[5].strip() if len(parts) > 5 else ""
            msg = parts[6].strip() if len(parts) > 6 else ""
            item = {
                "ts": ts_ms / 1000.0,
                "kind": "error",
                "ok": 0,
                "gid": gid,
                "name": gname,
                "node": node,
                "code": code,
                "msg": msg,
                "text": f"{gname}｜节点 {node} 报错 {code} {msg}".strip(),
            }
        elif kind == "i":
            val = parts[5].strip() if len(parts) > 5 else ""
            if val != "success":
                continue
            item = {
                "ts": ts_ms / 1000.0,
                "kind": "ok",
                "ok": 1,
                "gid": gid,
                "name": gname,
                "node": node,
                "code": "",
                "msg": "",
                "text": f"{gname}｜节点 {node} 执行成功",
            }
        if not item:
            continue
        if only_error and item["kind"] != "error":
            continue
        if q_low and q_low not in item["name"].lower() and q_low not in item["text"].lower():
            continue
        out.append(item)
    out.sort(key=lambda x: -x["ts"])
    return out[: max(1, min(int(limit), 1000))]
