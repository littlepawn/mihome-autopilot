"""SQLite 持久化存储层（支持动态 AUTOPILOT_DATA_DIR，线程安全）。"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from . import config

_LOCK = threading.RLock()
_INITIALIZED_PATHS: set[str] = set()

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS home_profiles (
    home_id TEXT PRIMARY KEY,
    home_name TEXT NOT NULL DEFAULT '',
    profile_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS device_calibrations (
    did TEXT PRIMARY KEY,
    calibration_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS managed_automations (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    template TEXT NOT NULL,
    placement TEXT NOT NULL,
    home_id TEXT NOT NULL DEFAULT '',
    gateway_gid TEXT NOT NULL DEFAULT '',
    mihome_scene_id TEXT NOT NULL DEFAULT '',
    bridge_id TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 0,
    blueprint_json TEXT NOT NULL,
    compiled_json TEXT NOT NULL,
    human_summary_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS backups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    managed_id TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    snapshot_json TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS bridge_allocations (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    direction TEXT NOT NULL,
    channel_key TEXT NOT NULL UNIQUE,
    meta_json TEXT NOT NULL,
    managed_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS device_facts (
    did TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    timeout_count INTEGER NOT NULL DEFAULT 0,
    offline_count INTEGER NOT NULL DEFAULT 0,
    total_actions INTEGER NOT NULL DEFAULT 0,
    needs_retry_verify INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS verification_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    managed_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    trigger_count INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    reopen_count INTEGER NOT NULL DEFAULT 0,
    summary TEXT NOT NULL DEFAULT '',
    last_checked_at REAL NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS optimization_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    managed_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    patch_json TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at REAL NOT NULL,
    resolved_at REAL
);

CREATE TABLE IF NOT EXISTS learned_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_type TEXT NOT NULL DEFAULT 'global',
    scope_key TEXT NOT NULL DEFAULT '',
    rule_kind TEXT NOT NULL DEFAULT 'preference',
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    guard_json TEXT NOT NULL DEFAULT '{}',
    source TEXT NOT NULL DEFAULT 'feedback',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    question TEXT NOT NULL,
    partial TEXT NOT NULL DEFAULT '',
    final TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    tools_json TEXT NOT NULL DEFAULT '[]',
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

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
);
CREATE INDEX IF NOT EXISTS idx_scene_log_ts ON scene_log(ts DESC);
CREATE INDEX IF NOT EXISTS idx_scene_log_ok ON scene_log(ok, ts DESC);
"""


def db_path() -> Path:
    config.ensure_dirs()
    return config.data_dir() / "autopilot.db"


# WAL 模式在 bind mount（Docker Desktop 的 virtiofs/gRPC-FUSE、群晖的共享文件夹）
# 上会间歇性抛 `sqlite3.OperationalError: disk I/O error`。
# 这不是数据损坏，是文件系统对 mmap/shm 的语义差异导致的瞬时失败 ——
# 重开连接重试几乎总能成功。所以统一加一层重试，并配一个定期 checkpoint
# 把 WAL 收进主库，减少 shm/wal 文件长期存在的窗口。
_IO_RETRY = 4
_IO_RETRY_SLEEP = 0.12


def _raw_connect(ps: str) -> sqlite3.Connection:
    conn = sqlite3.connect(ps, timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    # 让 SQLite 在遇到短暂 I/O 问题时自己多等一会儿（毫秒）
    with contextlib.suppress(sqlite3.Error):
        conn.execute("PRAGMA busy_timeout = 8000")
    with contextlib.suppress(sqlite3.Error):
        conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def _connect() -> sqlite3.Connection:
    p = db_path()
    ps = str(p)
    last_exc: BaseException | None = None
    for attempt in range(_IO_RETRY):
        try:
            conn = _raw_connect(ps)
            with _LOCK:
                if ps not in _INITIALIZED_PATHS:
                    conn.executescript(SCHEMA)
                    conn.commit()
                    _INITIALIZED_PATHS.add(ps)
            return conn
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            last_exc = exc
            # ⚠️ 重试前必须关掉这次开的连接。
            # 原来直接 continue，每重试一次就泄漏一个连接 ——
            # 磁盘 I/O 抖动时恰好是最需要稳住的时候，却在漏资源。
            with contextlib.suppress(Exception):
                conn.close()
            # 只对「disk I/O error」和锁相关做重试；其它（如表不存在）重试没意义
            if "disk i/o error" not in msg and "database is locked" not in msg and "unable to open" not in msg:
                raise
            time.sleep(_IO_RETRY_SLEEP * (attempt + 1))
            continue
    raise last_exc or sqlite3.OperationalError("数据库连接失败")


def checkpoint(*, mode: str = "TRUNCATE") -> dict[str, Any]:
    """把 WAL 收进主库文件。

    WAL 模式下数据先写 -wal 文件，长期不 checkpoint 会让 -wal/-shm
    一直变大；在 bind mount 上还会放大 I/O 错误的概率。定期收一次最稳。
    """
    # ⚠️ mode 是拼进 SQL 的（PRAGMA 不支持参数绑定），必须白名单校验。
    # 合法值只有这四种，传别的直接拒，别让调用方塞进任意 SQL。
    _VALID = {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}
    mode = str(mode or "TRUNCATE").strip().upper()
    if mode not in _VALID:
        return {"error": f"无效的 checkpoint 模式：{mode}（只支持 {'/'.join(sorted(_VALID))}）",
                "mode": mode}
    conn = _connect()
    try:
        row = conn.execute(f"PRAGMA wal_checkpoint({mode})").fetchone()
        return {"result": tuple(row) if row else None, "mode": mode}
    except sqlite3.Error as exc:
        return {"error": str(exc), "mode": mode}
    finally:
        conn.close()


def reset_init_cache() -> None:
    with _LOCK:
        _INITIALIZED_PATHS.clear()


# ---------------------------------------------------------------- KV
def kv_get(k: str, default: str | None = None) -> str | None:
    conn = _connect()
    try:
        row = conn.execute("SELECT v FROM kv WHERE k = ?", (k,)).fetchone()
        return str(row["v"]) if row else default
    finally:
        conn.close()


def kv_set(k: str, v: str) -> None:
    conn = _connect()
    try:
        with _LOCK:
            conn.execute(
                "INSERT INTO kv(k, v, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v, updated_at=excluded.updated_at",
                (k, str(v), time.time()),
            )
            conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------- Home Profile & Calibrations
def save_home_profile(home_id: str, home_name: str, profile: dict[str, Any]) -> None:
    conn = _connect()
    try:
        with _LOCK:
            conn.execute(
                "INSERT INTO home_profiles(home_id, home_name, profile_json, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(home_id) DO UPDATE SET home_name=excluded.home_name, profile_json=excluded.profile_json, updated_at=excluded.updated_at",
                (home_id, home_name, json.dumps(profile, ensure_ascii=False), time.time()),
            )
            conn.commit()
    finally:
        conn.close()
    # 画像落库或切换家庭时，让 mihome_scene_ids 的 _KNOWN_HOME_ID 缓存失效，
    # 避免启动阶段命中 _NO_HOME 后永远短路或沿用旧家庭缓存。
    try:
        from . import mihome_scene_ids
        mihome_scene_ids.invalidate_cache()
    except Exception:  # noqa: BLE001
        pass


def get_current_home_id() -> str:
    """只取当前家庭的 home_id，不反序列化整份画像。

    ⚠️ 别用 `get_home_profile()` 来拿 home_id：那份 JSON 里有 185 台设备，
    实测单次 1.07ms。而 TCA 查询这类「只要一个 id」的热路径会被调上百次，
    光读 profile 就白花上百毫秒。
    """
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT home_id FROM home_profiles ORDER BY updated_at DESC LIMIT 1"
        ).fetchone()
        return str(row["home_id"]) if row else ""
    finally:
        conn.close()


def get_home_profile(home_id: str = "") -> dict[str, Any] | None:
    conn = _connect()
    try:
        if home_id:
            row = conn.execute("SELECT * FROM home_profiles WHERE home_id = ?", (home_id,)).fetchone()
        else:
            row = conn.execute("SELECT * FROM home_profiles ORDER BY updated_at DESC LIMIT 1").fetchone()
        if not row:
            return None
        return json.loads(row["profile_json"])
    finally:
        conn.close()


def save_calibration(did: str, data: dict[str, Any]) -> None:
    conn = _connect()
    try:
        with _LOCK:
            conn.execute(
                "INSERT INTO device_calibrations(did, calibration_json, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(did) DO UPDATE SET calibration_json=excluded.calibration_json, updated_at=excluded.updated_at",
                (str(did), json.dumps(data, ensure_ascii=False), time.time()),
            )
            conn.commit()
    finally:
        conn.close()


def get_calibrations() -> dict[str, dict[str, Any]]:
    conn = _connect()
    try:
        rows = conn.execute("SELECT did, calibration_json FROM device_calibrations").fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            try:
                out[str(r["did"])] = json.loads(r["calibration_json"])
            except json.JSONDecodeError:
                pass
        return out
    finally:
        conn.close()


# ---------------------------------------------------------------- Managed Automations
def save_managed_automation(item: dict[str, Any]) -> None:
    now = time.time()
    conn = _connect()
    try:
        with _LOCK:
            conn.execute(
                """INSERT INTO managed_automations(
                    id, name, template, placement, home_id, gateway_gid, mihome_scene_id,
                    bridge_id, enabled, blueprint_json, compiled_json, human_summary_json,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name,
                    template=excluded.template,
                    placement=excluded.placement,
                    home_id=excluded.home_id,
                    gateway_gid=excluded.gateway_gid,
                    mihome_scene_id=excluded.mihome_scene_id,
                    bridge_id=excluded.bridge_id,
                    enabled=excluded.enabled,
                    blueprint_json=excluded.blueprint_json,
                    compiled_json=excluded.compiled_json,
                    human_summary_json=excluded.human_summary_json,
                    status=excluded.status,
                    updated_at=excluded.updated_at""",
                (
                    item["id"],
                    item["name"],
                    item.get("template", "custom_rule"),
                    item["placement"],
                    item.get("home_id", ""),
                    item.get("gateway_gid", ""),
                    item.get("mihome_scene_id", ""),
                    item.get("bridge_id", ""),
                    1 if item.get("enabled") else 0,
                    json.dumps(item.get("blueprint") or {}, ensure_ascii=False),
                    json.dumps(item.get("compiled") or {}, ensure_ascii=False),
                    json.dumps(item.get("human_summary") or {}, ensure_ascii=False),
                    item.get("status", "active"),
                    float(item.get("created_at") or now),
                    now,
                ),
            )
            conn.commit()
    finally:
        conn.close()


def _row_to_managed(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": r["id"],
        "name": r["name"],
        "template": r["template"],
        "placement": r["placement"],
        "home_id": r["home_id"],
        "gateway_gid": r["gateway_gid"],
        "mihome_scene_id": r["mihome_scene_id"],
        "bridge_id": r["bridge_id"],
        "enabled": bool(r["enabled"]),
        "blueprint": json.loads(r["blueprint_json"]),
        "compiled": json.loads(r["compiled_json"]),
        "human_summary": json.loads(r["human_summary_json"]),
        "status": r["status"],
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
    }


def list_managed_automations(include_deleted: bool = False) -> list[dict[str, Any]]:
    conn = _connect()
    try:
        if include_deleted:
            rows = conn.execute("SELECT * FROM managed_automations ORDER BY updated_at DESC").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM managed_automations WHERE status != 'deleted' ORDER BY updated_at DESC"
            ).fetchall()
        return [_row_to_managed(r) for r in rows]
    finally:
        conn.close()


def get_managed_automation(managed_id: str) -> dict[str, Any] | None:
    conn = _connect()
    try:
        r = conn.execute("SELECT * FROM managed_automations WHERE id = ?", (managed_id,)).fetchone()
        return _row_to_managed(r) if r else None
    finally:
        conn.close()


def find_managed_by_scene_id(scene_id: str) -> dict[str, Any] | None:
    conn = _connect()
    try:
        r = conn.execute(
            "SELECT * FROM managed_automations WHERE mihome_scene_id = ? AND status != 'deleted'",
            (str(scene_id),),
        ).fetchone()
        return _row_to_managed(r) if r else None
    finally:
        conn.close()


def find_managed_by_gid(gid: str) -> dict[str, Any] | None:
    conn = _connect()
    try:
        r = conn.execute(
            "SELECT * FROM managed_automations WHERE gateway_gid = ? AND status != 'deleted'",
            (str(gid),),
        ).fetchone()
        return _row_to_managed(r) if r else None
    finally:
        conn.close()


def update_managed_status(managed_id: str, *, enabled: bool | None = None, status: str | None = None) -> None:
    conn = _connect()
    try:
        with _LOCK:
            sets = ["updated_at = ?"]
            vals: list[Any] = [time.time()]
            if enabled is not None:
                sets.append("enabled = ?")
                vals.append(1 if enabled else 0)
            if status is not None:
                sets.append("status = ?")
                vals.append(status)
            vals.append(managed_id)
            conn.execute(f"UPDATE managed_automations SET {', '.join(sets)} WHERE id = ?", vals)
            conn.commit()
    finally:
        conn.close()


def mark_managed_gone(managed_id: str) -> None:
    """把托管记录标记成「云端已不存在」。

    用户在米家 App 里手动删了场景，本地不知道。下次拉列表时核对发现
    场景 id 在云端查不到 → 用这个把它标成 `gone`，并关掉 `enabled`
    （否则界面显示「已启用」，而实际根本没在跑）。

    ⚠️ 用 `gone` 而不是 `deleted`：`deleted` 表示「用户在本工具里删的」，
    会被 `learning.scan_user_feedback` 当成负反馈去学偏好。
    用户在米家删的属于外部变更，不该反过来教我们「这家人不喜欢这类自动化」。
    """
    update_managed_status(managed_id, enabled=False, status="gone")


# ---------------------------------------------------------------- Backups
def create_backup(target_type: str, target_id: str, snapshot: Any, *, managed_id: str = "", reason: str = "") -> int:
    conn = _connect()
    try:
        with _LOCK:
            cur = conn.execute(
                "INSERT INTO backups(target_type, target_id, managed_id, reason, snapshot_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (target_type, str(target_id), managed_id, reason, json.dumps(snapshot, ensure_ascii=False), time.time()),
            )
            conn.commit()
            return int(cur.lastrowid)
    finally:
        conn.close()


def list_backups(
    limit: int = 50, managed_id: str = "", reasons: list[str] | None = None
) -> list[dict[str, Any]]:
    """列出备份。`reasons` 用于在 **SQL 里** 过滤出可回滚的备份。

    为什么必须在这里过滤（踩过的 P0）：回滚只认 before_update / before_delete 这类备份，
    但每次启停会各写 2 份 before_toggle / before_scene_toggle。
    以前的写法是「先 LIMIT 20 再在 Python 里筛 reason」——
    用户反复启停 10 次就把真正的 before_update 挤出窗口，
    `latest` 变空 → 走进「新建后从未修改过」分支 → **把整条自动化删掉，还回报「已回滚」**。
    """
    conn = _connect()
    try:
        where = []
        params: list[Any] = []
        if managed_id:
            where.append("managed_id = ?")
            params.append(managed_id)
        if reasons:
            where.append("reason IN (" + ",".join("?" for _ in reasons) + ")")
            params.extend(reasons)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        rows = conn.execute(
            f"SELECT * FROM backups{clause} ORDER BY id DESC LIMIT ?", (*params, limit)
        ).fetchall()
        return [
            {
                "id": r["id"],
                "target_type": r["target_type"],
                "target_id": r["target_id"],
                "managed_id": r["managed_id"],
                "reason": r["reason"],
                "snapshot": json.loads(r["snapshot_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]
    finally:
        conn.close()


def get_backup(backup_id: int) -> dict[str, Any] | None:
    conn = _connect()
    try:
        r = conn.execute("SELECT * FROM backups WHERE id = ?", (backup_id,)).fetchone()
        if not r:
            return None
        return {
            "id": r["id"],
            "target_type": r["target_type"],
            "target_id": r["target_id"],
            "managed_id": r["managed_id"],
            "reason": r["reason"],
            "snapshot": json.loads(r["snapshot_json"]),
            "created_at": r["created_at"],
        }
    finally:
        conn.close()


# ---------------------------------------------------------------- Bridge Allocations
def save_bridge_allocation(alloc: dict[str, Any]) -> None:
    """保存桥接通道分配。

    channel_key 上有 UNIQUE 约束。早先只对 id 做 ON CONFLICT，同一个 channel_key
    被第二次保存时（并发部署各自分配到了同一个事件名）会直接抛
    `UNIQUE constraint failed`，然后被上层 except 吞成一句模糊的 400，
    而此时网关侧图可能已经写进去了 —— 留下一条看不见的孤儿自动化。
    这里**不能**用 ON CONFLICT(channel_key) DO UPDATE 悄悄覆盖：
    两条规则抢同一条通道本身就是必须暴露的错误（回声闭环的来源），
    覆盖掉会让 detect_bridge_cycles 再也看不到冲突。
    正确做法是把 UNIQUE 冲突翻译成人能看懂的话再抛，让上层明确拒绝这次部署。
    """
    conn = _connect()
    try:
        with _LOCK:
            try:
                conn.execute(
                    "INSERT INTO bridge_allocations(id, kind, direction, channel_key, meta_json, managed_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET managed_id=excluded.managed_id, meta_json=excluded.meta_json",
                    (
                        alloc["id"],
                        alloc["kind"],
                        alloc["direction"],
                        alloc["channel_key"],
                        json.dumps(alloc.get("meta") or {}, ensure_ascii=False),
                        alloc.get("managed_id", ""),
                        time.time(),
                    ),
                )
                conn.commit()
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                raise ValueError(
                    f"桥接通道冲突：{alloc.get('channel_key')} 已被占用（通常是并发部署抢到了同一个事件名）"
                ) from exc
    finally:
        conn.close()


def list_bridge_allocations() -> list[dict[str, Any]]:
    conn = _connect()
    try:
        rows = conn.execute("SELECT * FROM bridge_allocations ORDER BY created_at DESC").fetchall()
        return [
            {
                "id": r["id"],
                "kind": r["kind"],
                "direction": r["direction"],
                "channel_key": r["channel_key"],
                "meta": json.loads(r["meta_json"]),
                "managed_id": r["managed_id"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]
    finally:
        conn.close()


def delete_bridge_allocation(bridge_id: str) -> None:
    conn = _connect()
    try:
        with _LOCK:
            conn.execute("DELETE FROM bridge_allocations WHERE id = ?", (bridge_id,))
            conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------- L1 Device Facts
def upsert_device_fact(fact: dict[str, Any]) -> None:
    conn = _connect()
    try:
        with _LOCK:
            conn.execute(
                """INSERT INTO device_facts(
                    did, name, model, timeout_count, offline_count, total_actions,
                    needs_retry_verify, last_error, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(did) DO UPDATE SET
                    name=excluded.name,
                    model=excluded.model,
                    timeout_count=excluded.timeout_count,
                    offline_count=excluded.offline_count,
                    total_actions=excluded.total_actions,
                    needs_retry_verify=excluded.needs_retry_verify,
                    last_error=excluded.last_error,
                    updated_at=excluded.updated_at""",
                (
                    str(fact["did"]),
                    fact.get("name", ""),
                    fact.get("model", ""),
                    int(fact.get("timeout_count", 0)),
                    int(fact.get("offline_count", 0)),
                    int(fact.get("total_actions", 0)),
                    1 if fact.get("needs_retry_verify") else 0,
                    fact.get("last_error", ""),
                    time.time(),
                ),
            )
            conn.commit()
    finally:
        conn.close()


def list_device_facts() -> list[dict[str, Any]]:
    conn = _connect()
    try:
        rows = conn.execute("SELECT * FROM device_facts ORDER BY timeout_count DESC, updated_at DESC").fetchall()
        return [
            {
                "did": r["did"],
                "name": r["name"],
                "model": r["model"],
                "timeout_count": r["timeout_count"],
                "offline_count": r["offline_count"],
                "total_actions": r["total_actions"],
                "needs_retry_verify": bool(r["needs_retry_verify"]),
                "last_error": r["last_error"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]
    finally:
        conn.close()


# ---------------------------------------------------------------- L2 Verification & Proposals
def upsert_verification(managed_id: str, *, status: str, trigger_count: int, error_count: int, reopen_count: int, summary: str) -> None:
    """写入/更新一条验效记录。

    改自「先 SELECT 再 INSERT/UPDATE」：进化循环（后台）与 /api/evolution/scan（手动）
    并发时会各自 SELECT 到空、各插一行，此后 upsert 只更新第一行，UI 读到的是陈旧副本。
    现在用唯一索引 + ON CONFLICT 原子冲突，并顺手清掉历史遗留的重复行。
    """
    now = time.time()
    conn = _connect()
    try:
        with _LOCK:
            # 老库里可能已有重复行，先按 managed_id 去重只留最新一条
            dup = conn.execute(
                "SELECT managed_id FROM verification_tasks GROUP BY managed_id HAVING COUNT(*) > 1"
            ).fetchall()
            for r in dup:
                keep = conn.execute(
                    "SELECT id FROM verification_tasks WHERE managed_id = ? ORDER BY last_checked_at DESC, id DESC LIMIT 1",
                    (r["managed_id"],),
                ).fetchone()
                if keep:
                    conn.execute(
                        "DELETE FROM verification_tasks WHERE managed_id = ? AND id != ?",
                        (r["managed_id"], keep["id"]),
                    )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_verif_managed ON verification_tasks(managed_id)"
            )
            conn.execute(
                "INSERT INTO verification_tasks(managed_id, status, trigger_count, error_count, reopen_count, summary, last_checked_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(managed_id) DO UPDATE SET "
                "status=excluded.status, trigger_count=excluded.trigger_count, error_count=excluded.error_count, "
                "reopen_count=excluded.reopen_count, summary=excluded.summary, last_checked_at=excluded.last_checked_at",
                (managed_id, status, trigger_count, error_count, reopen_count, summary, now, now),
            )
            conn.commit()
    finally:
        conn.close()


def list_verifications() -> list[dict[str, Any]]:
    conn = _connect()
    try:
        rows = conn.execute("SELECT * FROM verification_tasks ORDER BY last_checked_at DESC").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def create_proposal(managed_id: str, kind: str, title: str, description: str, patch: dict[str, Any], evidence: dict[str, Any]) -> int:
    conn = _connect()
    try:
        with _LOCK:
            existing = conn.execute(
                "SELECT id FROM optimization_proposals WHERE managed_id = ? AND kind = ? AND status = 'open'",
                (managed_id, kind),
            ).fetchone()
            if existing:
                return int(existing["id"])
            cur = conn.execute(
                "INSERT INTO optimization_proposals(managed_id, kind, title, description, patch_json, evidence_json, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'open', ?)",
                (
                    managed_id,
                    kind,
                    title,
                    description,
                    json.dumps(patch, ensure_ascii=False),
                    json.dumps(evidence, ensure_ascii=False),
                    time.time(),
                ),
            )
            conn.commit()
            return int(cur.lastrowid)
    finally:
        conn.close()


def list_proposals(status: str = "") -> list[dict[str, Any]]:
    conn = _connect()
    try:
        if status:
            rows = conn.execute(
                "SELECT * FROM optimization_proposals WHERE status = ? ORDER BY id DESC", (status,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM optimization_proposals ORDER BY id DESC").fetchall()
        return [
            {
                "id": r["id"],
                "managed_id": r["managed_id"],
                "kind": r["kind"],
                "title": r["title"],
                "description": r["description"],
                "patch": json.loads(r["patch_json"]),
                "evidence": json.loads(r["evidence_json"]),
                "status": r["status"],
                "created_at": r["created_at"],
                "resolved_at": r["resolved_at"],
            }
            for r in rows
        ]
    finally:
        conn.close()


def get_proposal(proposal_id: int) -> dict[str, Any] | None:
    conn = _connect()
    try:
        r = conn.execute("SELECT * FROM optimization_proposals WHERE id = ?", (proposal_id,)).fetchone()
        if not r:
            return None
        return {
            "id": r["id"],
            "managed_id": r["managed_id"],
            "kind": r["kind"],
            "title": r["title"],
            "description": r["description"],
            "patch": json.loads(r["patch_json"]),
            "evidence": json.loads(r["evidence_json"]),
            "status": r["status"],
            "created_at": r["created_at"],
            "resolved_at": r["resolved_at"],
        }
    finally:
        conn.close()


def set_proposal_status(proposal_id: int, status: str) -> None:
    conn = _connect()
    try:
        with _LOCK:
            conn.execute(
                "UPDATE optimization_proposals SET status = ?, resolved_at = ? WHERE id = ?",
                (status, time.time(), proposal_id),
            )
            conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------- L3 Learned Rules
def add_learned_rule(
    title: str,
    content: str,
    *,
    scope_type: str = "global",
    scope_key: str = "",
    rule_kind: str = "preference",
    guard: dict[str, Any] | None = None,
    source: str = "feedback",
) -> int:
    conn = _connect()
    try:
        with _LOCK:
            cur = conn.execute(
                "INSERT INTO learned_rules(scope_type, scope_key, rule_kind, title, content, guard_json, source, enabled, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)",
                (
                    scope_type,
                    scope_key,
                    rule_kind,
                    title,
                    content,
                    json.dumps(guard or {}, ensure_ascii=False),
                    source,
                    time.time(),
                ),
            )
            conn.commit()
            return int(cur.lastrowid)
    finally:
        conn.close()


def list_learned_rules(only_enabled: bool = True) -> list[dict[str, Any]]:
    conn = _connect()
    try:
        if only_enabled:
            rows = conn.execute("SELECT * FROM learned_rules WHERE enabled = 1 ORDER BY id DESC").fetchall()
        else:
            rows = conn.execute("SELECT * FROM learned_rules ORDER BY id DESC").fetchall()
        return [
            {
                "id": r["id"],
                "scope_type": r["scope_type"],
                "scope_key": r["scope_key"],
                "rule_kind": r["rule_kind"],
                "title": r["title"],
                "content": r["content"],
                "guard": json.loads(r["guard_json"] or "{}"),
                "source": r["source"],
                "enabled": bool(r["enabled"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]
    finally:
        conn.close()


def delete_learned_rule(rule_id: int) -> bool:
    conn = _connect()
    try:
        with _LOCK:
            cur = conn.execute("DELETE FROM learned_rules WHERE id = ?", (rule_id,))
            conn.commit()
            return cur.rowcount > 0
    finally:
        conn.close()


# ---------------------------------------------------------------- Audit Logs
def add_audit_log(actor: str, action: str, target_type: str, target_id: str, detail: dict[str, Any]) -> None:
    conn = _connect()
    try:
        with _LOCK:
            conn.execute(
                "INSERT INTO audit_logs(actor, action, target_type, target_id, detail_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (actor, action, target_type, str(target_id), json.dumps(detail, ensure_ascii=False), time.time()),
            )
            conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------- 聊天记录
def chat_add(role: str, content: str, meta: dict[str, Any] | None = None) -> int:
    conn = _connect()
    try:
        with _LOCK:
            cur = conn.execute(
                "INSERT INTO chat_messages(role, content, meta_json, created_at) VALUES (?, ?, ?, ?)",
                (str(role), str(content), json.dumps(meta or {}, ensure_ascii=False), time.time()),
            )
            conn.commit()
            return int(cur.lastrowid)
    finally:
        conn.close()


def chat_history(limit: int = 40) -> list[dict[str, Any]]:
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM chat_messages ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
        out = []
        for r in reversed(rows):
            try:
                meta = json.loads(r["meta_json"] or "{}")
            except json.JSONDecodeError:
                meta = {}
            out.append({
                "id": r["id"],
                "role": r["role"],
                "content": r["content"],
                "meta": meta,
                "created_at": r["created_at"],
            })
        return out
    finally:
        conn.close()


def chat_clear() -> None:
    conn = _connect()
    try:
        with _LOCK:
            conn.execute("DELETE FROM chat_messages")
            conn.execute("DELETE FROM chat_jobs")
            conn.commit()
    finally:
        conn.close()


def chat_job_start(question: str) -> int:
    conn = _connect()
    try:
        with _LOCK:
            now = time.time()
            cur = conn.execute(
                "INSERT INTO chat_jobs(question, partial, status, created_at, updated_at) VALUES (?, '', 'running', ?, ?)",
                (str(question), now, now),
            )
            conn.commit()
            return int(cur.lastrowid)
    finally:
        conn.close()


def chat_job_partial(jid: int, text: str) -> None:
    conn = _connect()
    try:
        with _LOCK:
            conn.execute(
                "UPDATE chat_jobs SET partial = ?, updated_at = ? WHERE id = ?",
                (str(text), time.time(), int(jid)),
            )
            conn.commit()
    finally:
        conn.close()


def chat_job_finish(jid: int, status: str, final: str | None, tools: list[dict[str, Any]] | None, error: str | None) -> None:
    conn = _connect()
    try:
        with _LOCK:
            conn.execute(
                "UPDATE chat_jobs SET status = ?, final = ?, tools_json = ?, error = ?, updated_at = ? WHERE id = ?",
                (
                    str(status),
                    final,
                    json.dumps(tools or [], ensure_ascii=False, default=str),
                    error,
                    time.time(),
                    int(jid),
                ),
            )
            conn.commit()
    finally:
        conn.close()


def chat_job_get(jid: int) -> dict[str, Any] | None:
    conn = _connect()
    try:
        r = conn.execute("SELECT * FROM chat_jobs WHERE id = ?", (int(jid),)).fetchone()
        if not r:
            return None
        try:
            tools = json.loads(r["tools_json"] or "[]")
        except json.JSONDecodeError:
            tools = []
        return {
            "id": r["id"],
            "question": r["question"],
            "partial": r["partial"],
            "final": r["final"],
            "status": r["status"],
            "tools": tools,
            "error": r["error"],
            "created_at": r["created_at"],
        }
    finally:
        conn.close()


# ---------------------------------------------------------------- 备份保留策略
def prune_backups(*, keep_per_target: int = 20, keep_days: int = 90) -> dict[str, int]:
    """清理旧备份，但**每个目标至少留最新 N 份**。

    为什么要有下限：
      备份是回滚的唯一依据。如果只按时间清（比如「删 30 天前的」），
      一条半年没动过的规则会连最后一根救命稻草都被删掉 —— 那时想回滚就没得选了。
    所以策略是双条件：**超过 keep_days 天才考虑删，且每个 (target_type,target_id)
    必须保留最近 keep_per_target 份**。

    这两条同时满足才删。宁可多占点空间，也不能让「回滚不了」发生。
    """
    now = time.time()
    cutoff = now - max(1, keep_days) * 86400
    conn = _connect()
    removed = 0
    try:
        with _LOCK:
            # 每个目标的最新 N 份 id
            keep_ids: set[int] = set()
            for r in conn.execute(
                "SELECT id FROM backups b WHERE ("
                " SELECT COUNT(*) FROM backups b2 "
                " WHERE b2.target_type=b.target_type AND b2.target_id=b.target_id "
                "   AND (b2.created_at > b.created_at OR (b2.created_at = b.created_at AND b2.id > b.id))"
                f") < {int(keep_per_target)}"
            ).fetchall():
                keep_ids.add(int(r["id"]))

            olds = conn.execute(
                "SELECT id FROM backups WHERE created_at < ?", (cutoff,)
            ).fetchall()
            to_del = [int(r["id"]) for r in olds if int(r["id"]) not in keep_ids]
            for bid in to_del:
                conn.execute("DELETE FROM backups WHERE id = ?", (bid,))
            removed = len(to_del)
            conn.commit()   # ← 必须先提交，VACUUM 不能在事务里跑
            # 踩过的坑（P1）：原来写成 `if removed: conn.execute("VACUUM")` 紧跟在 DELETE 后面，
            # 此时 DELETE 已经开启隐式事务，VACUUM 直接抛
            # `sqlite3.OperationalError: cannot VACUUM from within a transaction`，
            # 异常穿透 → finally 关连接 → 整个事务回滚 → **一份都没删掉**。
            # 更阴的是：只在「确实有东西要删」时才触发，空库冒烟测试永远看不出问题，
            # 于是清理策略上线后一直静默失效。
            if removed:
                try:
                    conn.execute("VACUUM")
                    conn.commit()
                except sqlite3.OperationalError:
                    pass  # 空间回收失败不影响「已经删掉了」这个事实
    finally:
        conn.close()
    return {"removed": removed, "kept_newest_per_target": keep_per_target, "older_than_days": keep_days}


def backup_stats() -> dict[str, Any]:
    """备份库现状：总数、按目标分布、每个目标最旧/最新时间。"""
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT target_type, target_id, COUNT(*) AS n, MIN(created_at) AS oldest, MAX(created_at) AS newest "
            "FROM backups GROUP BY target_type, target_id ORDER BY n DESC"
        ).fetchall()
        total = conn.execute("SELECT COUNT(*) AS n FROM backups").fetchone()["n"]
        return {
            "total": int(total),
            "targets": [
                {
                    "target_type": r["target_type"],
                    "target_id": r["target_id"],
                    "snapshots": int(r["n"]),
                    "oldest": r["oldest"],
                    "newest": r["newest"],
                }
                for r in rows
            ],
        }
    finally:
        conn.close()


def clear_chat_history(*, keep_days: int = 30) -> dict[str, int]:
    """清理聊天与任务记录（这两张表只增不删，长期会撑大库）。"""
    cutoff = time.time() - max(1, keep_days) * 86400
    conn = _connect()
    try:
        with _LOCK:
            c1 = conn.execute("DELETE FROM chat_messages WHERE created_at < ?", (cutoff,)).rowcount
            c2 = conn.execute("DELETE FROM chat_jobs WHERE created_at < ?", (cutoff,)).rowcount
            conn.commit()
        return {"chat_messages_removed": int(c1), "chat_jobs_removed": int(c2), "older_than_days": keep_days}
    finally:
        conn.close()


def list_audit_logs(limit: int = 200, action: str = "") -> list[dict[str, Any]]:
    """读审计日志（新的在前）。action 非空时只取该动作。"""
    conn = _connect()
    try:
        if action:
            rows = conn.execute(
                "SELECT * FROM audit_logs WHERE action = ? ORDER BY id DESC LIMIT ?",
                (action, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        out = []
        for r in rows:
            try:
                detail = json.loads(r["detail_json"])
            except Exception:  # noqa: BLE001
                detail = {}
            out.append({
                "id": r["id"], "actor": r["actor"], "action": r["action"],
                "target_type": r["target_type"], "target_id": r["target_id"],
                "detail": detail, "created_at": r["created_at"],
            })
        return out
    finally:
        conn.close()


def clear_audit_logs(*, keep_days: int = 90) -> dict[str, int]:
    cutoff = time.time() - max(1, keep_days) * 86400
    conn = _connect()
    try:
        with _LOCK:
            c = conn.execute("DELETE FROM audit_logs WHERE created_at < ?", (cutoff,)).rowcount
            conn.commit()
        return {"audit_logs_removed": int(c), "older_than_days": keep_days}
    finally:
        conn.close()
