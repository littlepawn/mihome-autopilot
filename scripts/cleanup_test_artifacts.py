#!/usr/bin/env python3
"""测试残留清理器 —— 把「测完要清理」从自觉变成一键可查可清。

用法：
    python scripts/cleanup_test_artifacts.py            # 只检查，不改动
    python scripts/cleanup_test_artifacts.py --apply    # 真的清理

检查四面：
  1. 米家云端场景（名字含 测试/TEST/[AP]/自动托管）
  2. 中枢网关图（名字含 测试/TEST/[AP]）
  3. 数据库 managed_automations / backups / verification_tasks
  4. 云端备份快照（mihome_scene 类型的备份记录）

设计原则：**默认只读**。不加 --apply 绝不会删任何东西。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 判断「这是测试产物」的名字特征
TEST_MARKERS = ("测试", "TEST", "[AP]", "自动托管", "test-", "TEST-")

DB_PATH = ROOT / "data" / "autopilot.db"


def _is_test_name(name: str) -> bool:
    n = str(name or "")
    return any(m in n for m in TEST_MARKERS)


def scan_mihome() -> list[dict]:
    """米家云端场景。"""
    from app import store, xiaomi_cloud

    profile = store.get_home_profile() or {}
    home_id = profile.get("home_id")
    if not home_id:
        print("⚠️  没有 home_id（还没登录米家？），跳过米家检查")
        return []
    try:
        scenes = xiaomi_cloud.scene_list(home_id)
    except Exception as exc:  # noqa: BLE001
        print(f"⚠️  拉米家场景失败：{exc}")
        return []
    return [
        {"kind": "mihome_scene", "id": str(s.get("scene_id")), "name": s.get("name")}
        for s in scenes
        if _is_test_name(s.get("name"))
    ]


async def scan_gateway() -> list[dict]:
    """中枢网关图。网关没连上就跳过，不阻塞检查。"""
    try:
        from app import gateway

        mgr = gateway.manager()
        if not mgr.status().get("connected"):
            print("⚠️  网关未连接，跳过网关检查")
            return []
        graphs = await mgr.get_graph_list()
    except Exception as exc:  # noqa: BLE001
        print(f"⚠️  拉网关图失败：{exc}")
        return []
    out = []
    for g in (graphs or []):
        gname = str((g.get("userData") or {}).get("name") or g.get("name") or "")
        if _is_test_name(gname):
            out.append({"kind": "gateway_graph", "id": str(g.get("id") or g.get("gid") or ""), "name": gname})
    return out


def scan_db() -> dict[str, int]:
    """数据库里的残留计数。"""
    if not DB_PATH.exists():
        return {}
    c = sqlite3.connect(DB_PATH)
    counts = {}
    for t in ("managed_automations", "backups", "verification_tasks"):
        try:
            counts[t] = c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        except sqlite3.OperationalError:
            counts[t] = -1
    c.close()
    return counts


async def do_clean(found: list[dict]) -> None:
    """真的删。"""
    import asyncio

    for item in found:
        try:
            if item["kind"] == "mihome_scene":
                from app import xiaomi_cloud

                await asyncio.to_thread(
                    xiaomi_cloud.scene_delete, item["id"], allow_unmanaged=True
                )
            elif item["kind"] == "gateway_graph":
                from app import gateway

                await gateway.manager().delete_graph(item["id"], allow_unmanaged=True)
            print(f"  ✅ 删除 {item['kind']}: {item['name']}")
        except Exception as exc:  # noqa: BLE001
            print(f"  ❌ 删除失败 {item['kind']} {item['name']}: {exc}")

    # 数据库：非 active 的托管记录 + 它们的备份
    #
    # ⚠️ 还要清「云端已经不存在」的 active 记录。
    # 以前的写法只删 `status != 'active'`，于是出现这种死角：
    # 部署 → 云端场景建好 → 手工/脚本把场景删了 → DB 里记录还是 active
    # → 清理脚本认为它是「正在用的」，永远不删 → 每次复查都报残留。
    # 判据是「云端找不到对应的场景/图」，不是 status 字段。
    if DB_PATH.exists():
        c = sqlite3.connect(DB_PATH)
        live_scene_ids: set[str] = set()
        live_gids: set[str] = set()
        try:
            from app import xiaomi_cloud, store as _store

            profile = _store.get_home_profile() or {}
            hid = str(profile.get("home_id") or "")
            if hid:
                for s in xiaomi_cloud.scene_list(hid):
                    live_scene_ids.add(str(s.get("scene_id")))
            from app import gateway as _gw

            for g in await _gw.manager().get_graph_list():
                live_gids.add(str(g.get("id")))
        except Exception as exc:  # noqa: BLE001
            print(f"  ⚠️  读云端清单失败，只按 status 清：{exc}")

        orphan: list[str] = []
        for mid, status, scene_id, gid in c.execute(
            "SELECT id, status, mihome_scene_id, gateway_gid FROM managed_automations"
        ):
            if status != "active":
                orphan.append(mid)
                continue
            # active 但云端已经没有对应资源 → 孤儿
            if scene_id and str(scene_id) not in live_scene_ids:
                orphan.append(mid)
                continue
            if gid and str(gid) not in live_gids:
                orphan.append(mid)

        for i in orphan:
            c.execute("DELETE FROM verification_tasks WHERE managed_id=?", (i,))
            c.execute("DELETE FROM backups WHERE managed_id=?", (i,))
        n = 0
        for i in orphan:
            n += c.execute("DELETE FROM managed_automations WHERE id=?", (i,)).rowcount
        b = c.execute("DELETE FROM backups WHERE managed_id='' OR managed_id IS NULL").rowcount
        c.commit()
        c.close()
        print(f"  ✅ 数据库：清 {n} 条托管记录、{b} 条孤儿备份")


async def _main() -> int:
    ap = argparse.ArgumentParser(description="检查并清理测试残留")
    ap.add_argument("--apply", action="store_true", help="真的执行清理（默认只检查）")
    args = ap.parse_args()

    print("=" * 56)
    print("测试残留检查" + ("（执行清理）" if args.apply else "（只检查，不改动）"))
    print("=" * 56)

    found = scan_mihome() + await scan_gateway()
    if found:
        print(f"\n发现 {len(found)} 个测试产物：")
        for f in found:
            print(f"  · [{f['kind']}] {f['name']}  ({f['id']})")
    else:
        print("\n✅ 云端无测试残留（米家 + 网关）")

    counts = scan_db()
    if counts:
        print("\n数据库：")
        dirty = False
        for t, n in counts.items():
            flag = "" if n == 0 else "  ⚠️"
            if n:
                dirty = True
            print(f"  {t}: {n}{flag}")
        if not dirty:
            print("  ✅ 干净")

    db_dirty = any(v != 0 for v in counts.values())

    # ⚠️ 以前这里写的是 `if args.apply and found:` —— 只清云端残留。
    # 云端干净、但数据库有脏行时，--apply 什么也不做，最后还无条件打印
    # 「✅ 全部干净」。那是在骗自己：脚本说干净，DB 里躺着记录。
    # 现在云端和数据库分开判断，任何一边脏都会清。
    if args.apply and (found or db_dirty):
        print("\n开始清理……")
        await do_clean(found)
        print("\n清理后复核：")
        left = scan_mihome() + await scan_gateway()
        print(f"  云端剩余测试产物：{len(left)}")
        after = scan_db()
        for t, n in after.items():
            print(f"  {t}: {n}")
        if left or any(v != 0 for v in after.values()):
            print("\n❌ 还有残留没清掉，见上")
            return 1
        print("\n✅ 全部干净")
        return 0

    if not args.apply and (found or db_dirty):
        print("\n要清理请加 --apply")
        return 1

    print("\n✅ 全部干净")
    return 0


if __name__ == "__main__":
    import asyncio

    sys.exit(asyncio.run(_main()))
