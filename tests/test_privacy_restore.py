"""Regression tests for the model boundary, hard erasure, and backup restore."""

import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ownmem import mcp_server as mcp
from ownmem.core import audit, backup, db, digest, sessions
from ownmem.core.store import MemoryStore
from ownmem.gateway import policy, recall
from ownmem.gateway.read_policy import log_reads


class PrivacyRestoreTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.dict("os.environ", {
            "OWNMEM_HOME": tmp, "OWNMEM_SESSION": "here", "OWNMEM_AGENT": "codex",
            "OWNMEM_PROJECT": "", "OWNMEM_AUDIT_DETAIL": "content",
        }))
        self.conn = db.connect()
        self.addCleanup(self.conn.close)
        self.store = MemoryStore(self.conn)
        stack.enter_context(patch.object(mcp, "_conn", return_value=self.conn))
        sessions.set_mode(self.conn, "here", "normal")
        sessions.set_project(self.conn, "here", "alpha")

    def add(self, content, **kwargs):
        mem, _ = self.store.add(content, skip_dedup=True, **kwargs)
        self.assertIsNotNone(mem)
        return mem["id"]

    def test_direct_reads_reports_and_chain_share_session_scope(self):
        conclusion = self.add("scopeprobe final decision", project="alpha")
        process = self.add("scopeprobe forbidden draft", kind="process", project="alpha")
        other = self.add("scopeprobe foreign tenant", project="beta")
        pitfall = self.add("scopeprobe allowed pitfall", kind="pitfall")
        self.assertTrue(self.store.link_supersede(process, conclusion)[0])
        sessions.set_view(self.conn, "here", "result-only")
        self.assertIn("final decision", mcp._t_search_memory("scopeprobe"))
        self.assertNotIn("foreign tenant", mcp._t_search_memory("scopeprobe"))
        self.assertNotIn("foreign tenant", mcp._t_search_memory("scopeprobe", project="beta"))
        self.assertNotIn("foreign tenant", mcp._t_get_memory(other))
        self.assertNotIn("forbidden draft", mcp._t_get_memory(conclusion))
        self.assertNotIn("forbidden draft", mcp._t_get_memory(process))
        self.assertNotIn(process, mcp._t_get_memory(conclusion))
        self.assertIn("只看结论", mcp._t_last_progress())
        self.assertIn("只看结论", mcp._t_duplicates_report())
        sessions.set_view(self.conn, "here", "blind-review")
        self.assertNotIn("final decision", mcp._t_get_memory(conclusion))
        self.assertIn("allowed pitfall", mcp._t_get_memory(pitfall))
        self.assertIn("盲审", mcp._t_divergence_report("scopeprobe"))
        sessions.set_view(self.conn, "here", "normal")
        self.assertIn("forbidden draft", mcp._t_get_memory(conclusion))
        sessions.af_set_phase(self.conn, "here", "independent")
        self.assertIn("独立作答", mcp._t_search_memory("scopeprobe"))
        self.assertIn("独立作答", mcp._t_get_memory(conclusion))
        self.assertNotIn("final decision", recall.recall_context(self.conn, "scopeprobe", session_id="here")["context"])
        sessions.set_mode(self.conn, "here", "ghost")
        self.assertIn("ghost", mcp._t_get_memory(pitfall))

    def test_no_model_approval_bulk_wipe_other_project_changes_or_audit_excerpts(self):
        audit.log(self.conn, "write", session_id="away", detail="other-session-copy")
        audit.log(self.conn, "write_blocked", session_id="here", detail="local-blocked-copy")
        self.assertNotIn("other-session-copy", mcp._t_audit_log(session_id="away"))
        self.assertNotIn("away", mcp._t_session_receipt(session_id="away"))
        self.assertIn("here", mcp._t_audit_log())
        self.assertNotIn("local-blocked-copy", mcp._t_audit_log())
        self.assertNotIn("local-blocked-copy", mcp._t_session_receipt())
        self.assertTrue({"promote", "wipe_source"}.isdisjoint(t.name for t in mcp.TOOLS))
        foreign = self.add("outside project mutation", project="beta")
        local = self.add("inside project mutation", project="alpha")
        self.assertIn("未找到", mcp._t_delete_memory(foreign))
        self.assertEqual(self.store.get(foreign)["status"], "active")
        mcp._t_delete_memory(local)
        self.assertEqual(self.store.get(local)["status"], "trashed")
        sessions.set_mode(self.conn, "here", "incognito")
        self.assertIn("不可修改", mcp._t_restore_memory(local))
        sessions.set_mode(self.conn, "here", "normal")
        mcp._t_restore_memory(local)
        self.assertEqual(self.store.get(local)["status"], "active")

    def test_independent_answer_stays_independent_and_in_assigned_project(self):
        content = "The lookup index should use a balanced tree for relational keys."
        existing = self.add(content, project="alpha")
        mcp._t_answer_first("begin")
        self.assertIn("只能由用户", mcp._t_answer_first("reveal"))
        self.assertIn("只能由用户", mcp._t_answer_first("cancel"))
        self.assertEqual(sessions.af_phase(self.conn, "here"), "independent")
        self.assertNotIn(existing, mcp._t_add_memory(content, supersedes=existing))
        with patch.dict("os.environ", {"OWNMEM_PROJECT": "override"}):
            mcp._t_answer_first("submit", content)
        answer = sessions.af_answer_id(self.conn, "here")
        self.assertNotEqual(answer, existing)
        self.assertEqual(self.store.get(answer)["project"], "override")
        sessions.af_set_phase(self.conn, "here", "compare")
        mcp._t_answer_first("begin")
        self.assertEqual(sessions.af_phase(self.conn, "here"), "compare")

    def test_ghost_writes_do_not_store_content_even_on_quality_reject(self):
        sessions.set_mode(self.conn, "here", "ghost")
        for channel in ("auto", "explicit"):
            mcp._t_add_memory("Can you repeat ghostprobe?", channel=channel)
        self.assertFalse(policy.list_staged(self.conn, "here"))
        self.assertFalse(self.store.all_active())
        events = audit.list_events(self.conn, session_id="here", events=["write_blocked"])
        self.assertEqual(len(events), 2)
        self.assertTrue(all(e["detail"] == "" for e in events))

    def test_batch_and_single_erasure_remove_content_but_keep_unrelated_digest_text(self):
        a = self.add("wipeprobe meeting location", project="alpha", agent="wipe", session_id="past")
        b = self.add("purgeprobe database token", project="alpha", session_id="past")
        c = self.add("surviving release milestone", project="alpha", session_id="past")
        sessions.set_project(self.conn, "past", "alpha")
        sessions.set_project(self.conn, "legacy", "alpha")
        for mid in (a, b, c):
            audit.log(self.conn, "write", session_id="past", memory_id=mid, detail=self.store.get(mid)["content"])
            audit.log(self.conn, "recall", session_id="past", memory_id=mid)
        audit.log(self.conn, "recall", session_id="legacy", memory_id=b)
        modern = digest.save(self.conn, "past", note="keep the handoff note")
        legacy = digest.save(self.conn, "legacy")
        self.conn.execute("UPDATE session_digests SET topics=? WHERE id=?",
                          (json.dumps(digest.get(self.conn, legacy["id"])["topics"]), legacy["id"]))
        audit.log(self.conn, "digest_inject", memory_id=legacy["id"], detail=legacy["text"])
        audit.log(self.conn, "digest_inject", memory_id=modern["id"], detail=modern["text"])
        self.assertTrue(self.store.link_supersede(c, b)[0])
        sessions.af_set_phase(self.conn, "past", "compare")
        sessions.af_set_answer(self.conn, "past", b)
        self.store.delete(a)
        self.assertEqual(self.store.wipe(agent="wipe", hard=True)[0], 1)
        self.assertIsNone(self.store.get(a))
        self.assertNotIn("wipeprobe", digest.get(self.conn, modern["id"])["text"])
        self.assertTrue(self.store.purge(b)[0])
        self.assertIsNone(self.store.get(b))
        self.assertIsNone(digest.get(self.conn, legacy["id"]))
        self.assertEqual(sessions.af_answer_id(self.conn, "past"), "")
        final = backup.full_export(self.conn)
        serialized = json.dumps(final)
        for marker in ("wipeprobe", "purgeprobe"):
            self.assertNotIn(marker, serialized)
            self.assertNotIn(marker, mcp._t_last_progress())
        self.assertIn("keep the handoff note", mcp._t_last_progress())
        self.assertIn("surviving release milestone", mcp._t_last_progress())
        with db.transaction(self.conn):
            log_reads(self.conn, [{"id": b, "content": "purgeprobe stale read"}],
                      sid="here", agent="codex", mode="normal")
        self.assertNotIn("purgeprobe", json.dumps(backup.full_export(self.conn)))

    def test_replace_rejects_invalid_backups_without_modifying_original(self):
        self.add("existing original remains in the database")
        full = backup.full_export(self.conn)
        duplicate = deepcopy(full)
        duplicate["memories"].append(duplicate["memories"][0])
        for bad in ({"app": "OwnMem"}, dict(full, format_version=42), dict(full, trash=None),
                    dict(full, settings=[]), dict(full, digests=[{}]), dict(full, memories=[1]),
                    dict(full, memories=[{"content": "missing required fields"}]),
                    dict(full, audit=[{"ts": "test", "event": ["broken"]}]), duplicate):
            with self.subTest(bad=bad), self.assertRaises((ValueError, sqlite3.IntegrityError)):
                backup.import_bundle(self.conn, bad, replace=True)
            self.assertEqual(backup.full_export(self.conn)["memories"], full["memories"])
            self.assertEqual(backup.full_export(self.conn)["audit"], full["audit"])
        del full["format_version"]
        self.assertEqual(backup.import_bundle(self.conn, full, replace=True)["memories"], 1)
        empty = {"app": "OwnMem", "format_version": 1, "memories": [], "trash": [],
                 "digests": [], "audit": [], "sessions": [], "settings": {}}
        backup.import_bundle(self.conn, empty, replace=True)
        self.assertFalse(self.store.all_active())

    def test_export_reads_one_wal_snapshot_even_if_a_writer_moves_a_row(self):
        mid = self.add("this must appear in one collection only")
        writer = db.connect()
        self.addCleanup(writer.close)
        moved = []

        def before_statement(sql):
            if "status='trashed'" in sql:
                moved.append(MemoryStore(writer).delete(mid)[0])

        self.conn.set_trace_callback(before_statement)
        try:
            bundle = backup.full_export(self.conn)
        finally:
            self.conn.set_trace_callback(None)
        self.assertEqual(moved, [True])
        self.assertEqual([m["id"] for m in bundle["memories"]], [mid])
        self.assertEqual(bundle["trash"], [])
        self.assertEqual(self.store.get(mid)["status"], "trashed")


if __name__ == "__main__":
    unittest.main()
