# -*- coding: utf-8 -*-
"""Regression tests for three-tier lifecycle (active/archived/trashed) and housekeeping."""

from __future__ import annotations

import sys
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ownmem import mcp_server as mcp  # noqa: E402
from ownmem.core import backup, db, housekeep, sessions  # noqa: E402
from ownmem.core import store as store_mod  # noqa: E402
from ownmem.core.store import MemoryStore  # noqa: E402


def _days_ago(days: int) -> str:
    return (datetime.now().astimezone() - timedelta(days=days)).isoformat(timespec="seconds")


class TieredMemoryAndHousekeepTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix="ownmem-tier-"))
        stack.enter_context(patch.dict("os.environ", {
            "OWNMEM_HOME": self.tmp,
            "OWNMEM_SESSION": "s_tier",
            "OWNMEM_AGENT": "antigravity",
            "OWNMEM_PROJECT": "",
        }))
        self.conn = db.connect()
        self.addCleanup(self.conn.close)
        self.store = MemoryStore(self.conn)
        sessions.touch_session(self.conn, "s_tier", agent="antigravity")

    def test_write_never_evicts_self_and_evicts_to_archived_with_grace(self):
        old_cap = store_mod.MAX_MEMORIES
        store_mod.MAX_MEMORIES = 3
        try:
            m1, _ = self.store.add("第一条高优旧记忆 alpha-1", importance="high", skip_dedup=True)
            m2, _ = self.store.add("第二条高优新记忆 beta-2", importance="high", skip_dedup=True)
            m3, _ = self.store.add("第三条高优新记忆 gamma-3", importance="high", skip_dedup=True)
            # Backdate m1 past the 14-day grace period
            self.conn.execute("UPDATE memories SET created_at=? WHERE id=?", (_days_ago(40), m1["id"]))
            # Write a lower-importance normal entry when full: must survive, m1 archived (not trashed)
            m4, _ = self.store.add("刚写的普通新记忆 delta-4", importance="normal", skip_dedup=True)
            self.assertIsNotNone(m4)
            self.assertEqual(self.store.get(m4["id"])["status"], "active")
            self.assertEqual(self.store.get(m1["id"])["status"], "archived")
            self.assertEqual(self.store.get(m2["id"])["status"], "active")
            self.assertEqual(self.store.get(m3["id"])["status"], "active")
            trashed = self.conn.execute("SELECT COUNT(*) c FROM memories WHERE status='trashed'").fetchone()["c"]
            self.assertEqual(trashed, 0)
        finally:
            store_mod.MAX_MEMORIES = old_cap

    def test_superseded_history_does_not_consume_hot_capacity(self):
        old_cap = store_mod.MAX_MEMORIES
        store_mod.MAX_MEMORIES = 2
        try:
            old, _ = self.store.add("旧方案版本一 aaa", importance="high", skip_dedup=True)
            new, _ = self.store.add("新方案版本二 bbb", importance="high", skip_dedup=True)
            self.store.link_supersede(old["id"], new["id"], agent="test")
            # Live active is 1 (new), superseded is 1 (old). Adding one more live entry reaches 2/2 without eviction.
            third, _ = self.store.add("另一个独立结论 ccc", importance="normal", skip_dedup=True)
            self.assertEqual(self.store.get(old["id"])["status"], "active")
            self.assertEqual(self.store.get(new["id"])["status"], "active")
            self.assertEqual(self.store.get(third["id"])["status"], "active")
            stats = self.store.stats()
            self.assertEqual(stats["live_active"], 2)
            self.assertEqual(stats["superseded"], 1)
            self.assertEqual(stats["archived"], 0)
        finally:
            store_mod.MAX_MEMORIES = old_cap

    def test_archive_search_unarchive_and_always_protection(self):
        pin, _ = self.store.add("常驻红线：绝不删系统文件", importance="always", skip_dedup=True)
        ok, msg = self.store.archive(pin["id"], agent="test")
        self.assertFalse(ok)
        self.assertIn("always", msg)

        mem, _ = self.store.add("冷归档可检索测试：量子光学实验记录", importance="normal", skip_dedup=True)
        ok, _ = self.store.archive(mem["id"], agent="test", reason="过时实验")
        self.assertTrue(ok)
        self.assertEqual(self.store.get(mem["id"])["status"], "archived")

        # Hot search misses archived; include_archived=True finds it
        hot_ids = [m["id"] for m, _ in self.store.search("量子光学实验", count_hits=False)]
        self.assertNotIn(mem["id"], hot_ids)
        cold_ids = [m["id"] for m, _ in self.store.search("量子光学实验", include_archived=True, count_hits=False)]
        self.assertIn(mem["id"], cold_ids)

        # Unarchive warms back into active
        ok, _ = self.store.unarchive(mem["id"], agent="test")
        self.assertTrue(ok)
        self.assertEqual(self.store.get(mem["id"])["status"], "active")

    def test_backup_roundtrip_with_archived_and_legacy_bundle(self):
        m_hot, _ = self.store.add("热库条目：日常配置", importance="high", skip_dedup=True)
        m_cold, _ = self.store.add("冷归档条目：三个月前的阶段记录", importance="normal", skip_dedup=True)
        self.store.archive(m_cold["id"], agent="test")
        bundle = backup.full_export(self.conn, version="0.10.0")
        self.assertEqual(len(bundle["archived"]), 1)
        self.assertEqual(bundle["archived"][0]["id"], m_cold["id"])

        # Replace restore preserves archived tier
        added = backup.import_bundle(self.conn, bundle, replace=True)
        self.assertEqual(added["memories"], 1)
        self.assertEqual(added["archived"], 1)
        self.assertEqual(self.store.get(m_hot["id"])["status"], "active")
        self.assertEqual(self.store.get(m_cold["id"])["status"], "archived")

        # Legacy bundle without 'archived' key still imports cleanly
        legacy = dict(bundle)
        legacy.pop("archived", None)
        added_legacy = backup.import_bundle(self.conn, legacy, replace=True)
        self.assertEqual(added_legacy["archived"], 0)
        self.assertEqual(added_legacy["memories"], 1)

    def test_wipe_includes_archived_memories(self):
        m1, _ = self.store.add("待抹除来源的冷归档内容", agent="tempbot", skip_dedup=True)
        self.store.archive(m1["id"], agent="test")
        n, _ = self.store.wipe(agent="tempbot", hard=False)
        self.assertEqual(n, 1)
        self.assertEqual(self.store.get(m1["id"])["status"], "trashed")

    def test_housekeep_tidy_clusters_oversized_and_mcp_tools(self):
        # 1. Stale progress (>30d, hits=0) -> candidate
        stale, _ = self.store.add("十月阶段进度：完成了首页原型稿", category="progress", importance="normal", skip_dedup=True)
        self.conn.execute("UPDATE memories SET created_at=? WHERE id=?", (_days_ago(40), stale["id"]))
        # 2. Old pitfall -> protected, never auto-archived
        pit, _ = self.store.add("踩坑：Windows 管道默认 GBK 编码", kind="pitfall", category="progress", importance="normal", skip_dedup=True)
        self.conn.execute("UPDATE memories SET created_at=? WHERE id=?", (_days_ago(60), pit["id"]))
        # 3. Fragment cluster (3 progress items within 24h in same project)
        for i in range(3):
            self.store.add(f"测试代理排查步骤 {i}：第 {i} 次抓包测试结果", category="progress", project="netfix", skip_dedup=True)
        # 4. Oversized memory (>=900 chars)
        big, _ = self.store.add("长条目结论：" + ("详细过程描述与参数记录。" * 100), importance="high", skip_dedup=True)

        rep = housekeep.report(self.conn, days=30, min_chars=900)
        stale_ids = [x["id"] for x in rep["stale_candidates"]]
        self.assertIn(stale["id"], stale_ids)
        self.assertNotIn(pit["id"], stale_ids)
        self.assertTrue(any(c["project"] == "netfix" and c["count"] >= 3 for c in rep["fragment_clusters"]))
        self.assertTrue(any(x["id"] == big["id"] for x in rep["oversized"]))

        # Dry-run tidy does not modify DB
        dry = housekeep.tidy(self.conn, days=30, dry_run=True)
        self.assertEqual(dry["archived"], 0)
        self.assertEqual(self.store.get(stale["id"])["status"], "active")

        # Apply tidy moves stale to archived and keeps pitfall active
        applied = housekeep.tidy(self.conn, days=30, dry_run=False, agent="test")
        self.assertEqual(applied["archived"], 1)
        self.assertEqual(self.store.get(stale["id"])["status"], "archived")
        self.assertEqual(self.store.get(pit["id"])["status"], "active")

        # MCP tools respect scope & archive/unarchive roundtrip
        with patch.object(mcp, "_conn", return_value=self.conn):
            text_rep = mcp._t_housekeep_report(days=30, min_chars=900)
            self.assertIn("OwnMem 整理体检", text_rep)
            self.assertIn("冷归档 1", text_rep)

            res_un = mcp._t_unarchive_memory(stale["id"])
            self.assertIn("回温", res_un)
            self.assertEqual(self.store.get(stale["id"])["status"], "active")

            res_ar = mcp._t_archive_memory(stale["id"], reason="手动测试整理")
            self.assertIn("冷归档", res_ar)
            self.assertEqual(self.store.get(stale["id"])["status"], "archived")

            # Incognito blocks archive/unarchive
            sessions.set_mode(self.conn, "s_tier", "incognito", agent="test")
            denied = mcp._t_unarchive_memory(stale["id"])
            self.assertIn("不可修改", denied)

    def test_recent_progress_fragment_hint_and_dynamic_capacity(self):
        self.store.add("代理接口连接排查第一轮：检查 Clash 规则与端口转发", category="progress", project="proxy", skip_dedup=True)
        _, msg = self.store.add("代理接口连接排查第二轮：检查 Clash 规则与本地日志", category="progress", project="proxy", skip_dedup=True)
        self.assertIn("supersedes", msg)

        db.set_setting(self.conn, "max_memories", "3456")
        self.assertEqual(self.store.capacity(), 3456)


if __name__ == "__main__":
    unittest.main()
