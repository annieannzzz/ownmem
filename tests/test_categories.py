"""Memory classification through storage, recall, MCP and existing backups."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch

from ownmem import mcp_server as mcp
from ownmem.core import audit, backup, categories, db, digest, sessions
from ownmem.core.store import MemoryStore
from ownmem.gateway import policy, recall


class CategoryTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {"OWNMEM_HOME": temp.name, "OWNMEM_SESSION": "chat", "OWNMEM_PROJECT": "",
                                     "OWNMEM_AGENT": "fixture", "OWNMEM_AUDIT_DETAIL": "content"})
        env.start()
        self.addCleanup(env.stop)
        self.conn = db.connect()
        self.addCleanup(self.conn.close)
        self.store = MemoryStore(self.conn)

    def add(self, text, **kwargs):
        item, message = self.store.add(text, **kwargs)
        self.assertIsNotNone(item, message)
        return item

    def test_classification_is_independent_of_kind_and_project(self):
        text = "use a signed checklist for the synthetic deployment"
        rule = self.add(text, category="rule", kind="conclusion", project="alpha")
        method = self.add(text, category="workflow", kind="pitfall", project="alpha")
        self.add(text, category="rule", project="beta")
        rejected, _ = self.store.add(text, category="rule", project="alpha")
        self.assertIsNone(rejected)
        self.assertEqual(self.store.count_active(category="rule", project="alpha"), 1)
        rows = self.store.search("deployment checklist", project="alpha", category="workflow")
        self.assertEqual([row[0]["id"] for row in rows], [method["id"]])
        self.assertFalse(self.store.link_supersede(rule["id"], method["id"])[0])
        with self.assertRaisesRegex(ValueError, "找不到"):
            self.store.categorize([method["id"], "missing"], "reference")
        self.assertEqual(self.store.get(method["id"])["category"], "workflow")
        self.assertEqual(self.store.categorize([method["id"], method["id"]], "reference"), 1)
        self.assertEqual(self.store.category_counts()["reference"], 1)
        self.assertEqual(len(audit.list_events(self.conn, events=["categorize"])), 1)

    def test_scope_applies_to_recall_reports_and_digest(self):
        sessions.set_project(self.conn, "previous", "alpha")
        entries = [("rule", "deployment standard visible alpha", "one"),
                   ("preference", "deployment standard hidden marker", "two"),
                   ("preference", "deployment standard hidden marker optional", "three")]
        ids = {}
        for category, body, agent in entries:
            item = self.add(body, category=category, agent=agent, project="alpha", skip_dedup=True)
            audit.log(self.conn, "write", session_id="previous", memory_id=item["id"])
            ids[category] = item["id"]
        self.add("hidden pinned marker", category="preference", importance="always")
        self.add("deployment standard foreign project", category="rule", project="beta")
        digest.save(self.conn, "previous", note="freeform hidden marker")
        sessions.set_project(self.conn, "chat", "alpha")
        sessions.set_categories(self.conn, "chat", "rule")
        result = recall.recall_context(self.conn, "deployment standard", session_id="chat", log=False)
        self.assertIn("visible alpha", result["context"])
        self.assertNotIn("hidden marker", result["context"])
        self.assertNotIn("hidden pinned marker", result["context"])
        self.assertNotIn("foreign project", result["context"])
        self.assertEqual(result["categories"], ["rule"])
        self.assertNotIn("hidden marker", mcp._t_search_memory("deployment standard"))
        self.assertIn("不在", mcp._t_search_memory("deployment standard", category="preference"))
        self.assertIn("未找到", mcp._t_get_memory(ids["preference"]))
        self.assertNotIn("hidden marker", mcp._t_divergence_report("deployment standard"))
        self.assertNotIn("hidden marker", mcp._t_duplicates_report(low=0.1))
        self.assertNotIn("hidden marker", mcp._t_last_progress())
        sessions.set_mode(self.conn, "chat", "blank")
        self.assertFalse(recall.recall_context(self.conn, "deployment standard", session_id="chat", log=False)["context"])

    def test_writes_and_staging_obey_scope(self):
        sessions.set_categories(self.conn, "chat", "decision")
        accepted = policy.guarded_write(self.conn, "Chosen design uses a queue", session_id="chat")
        self.assertEqual(self.store.get(accepted["id"])["category"], "decision")
        self.assertIn("范围", mcp._t_add_memory("Separate workflow advice", category="workflow"))
        sessions.set_mode(self.conn, "chat", "incognito")
        blocked = policy.guarded_write(self.conn, "Unapproved workflow candidate", session_id="chat", category="workflow")
        self.assertFalse(blocked["staged"])
        staged = policy.guarded_write(self.conn, "Another decision to review", session_id="chat")
        self.assertTrue(staged["staged"])
        self.assertEqual(policy.list_staged(self.conn, "chat")[0]["category"], "decision")
        approved = policy.promote(self.conn, "chat", sids=[staged["staged_id"]], category="reference")
        self.assertEqual(self.store.get(approved["ids"][0])["category"], "reference")

    def test_backup_round_trip_and_old_rows(self):
        item = self.add("stored with a category", category="rule")
        sessions.set_categories(self.conn, "chat", "rule,decision")
        snapshot = backup.full_export(self.conn)
        target = db.connect(Path(os.environ["OWNMEM_HOME"]) / "restore.db")
        self.addCleanup(target.close)
        backup.import_bundle(target, snapshot, replace=True)
        self.assertEqual(MemoryStore(target).get(item["id"])["category"], "rule")
        self.assertEqual(sessions.get_categories(target, "chat"), ("rule", "decision"))
        legacy = json.loads(json.dumps(snapshot))
        for entry in legacy["memories"]:
            entry.pop("category")
        for session in legacy["sessions"]:
            session.pop("categories")
        backup.import_bundle(target, legacy, replace=True)
        self.assertEqual(MemoryStore(target).get(item["id"])["category"], "uncategorized")
        self.assertEqual(sessions.get_categories(target, "chat"), ())

    def test_auto_category_records_handoff_and_respects_explicit_choice(self):
        saved = policy.guarded_write(self.conn, "【项目进度】导入功能已完成，下一位从导出测试接手。",
                                     session_id="chat", category="auto", agent="first")
        self.assertEqual(saved["category"], "progress")
        event = audit.list_events(self.conn, events=["write"])[0]
        self.assertEqual(json.loads(event["metadata"])["category_source"], "inferred")
        with patch.dict(os.environ, {"OWNMEM_AGENT": "second"}):
            self.assertIn("导出测试", mcp._t_search_memory("导出测试", category="progress"))
        chosen = policy.guarded_write(self.conn, "We decided to adopt a queue", session_id="chat", category="reference")
        self.assertEqual(chosen["category"], "reference")
        self.assertEqual(chosen["category_source"], "explicit")
        unclear = policy.guarded_write(self.conn, "The sample contains seven orange items.", session_id="chat")
        self.assertEqual(unclear["category"], "uncategorized")
        sessions.set_categories(self.conn, "chat", "rule")
        denied = policy.guarded_write(self.conn, "We deployed the export fix", session_id="chat")
        self.assertFalse(denied["ok"])
        self.assertEqual(categories.infer("用户偏好：喜欢简短格式"), "preference")
        self.assertEqual(categories.infer("【技术】缓存定位问题。", kind="pitfall"), "workflow")


if __name__ == "__main__":
    main()
