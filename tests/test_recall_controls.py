"""End-to-end regressions for session identity, erasure and recall receipts."""

import json
import os
from contextlib import ExitStack
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import Mock, patch

from ownmem import mcp_server
from ownmem.core import audit, backup, bridge, db, digest, sessions
from ownmem.core.store import MemoryStore
from ownmem.gateway import policy, proxy, recall


class RecallControlsTests(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.directory = Path(stack.enter_context(TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, {"OWNMEM_HOME": str(self.directory), "OWNMEM_SESSION": "",
                                                "OWNMEM_AGENT": "claude-code", "OWNMEM_CLIENT_ID": "",
                                                "OWNMEM_SESSION_BINDING": "hook", "OWNMEM_PROJECT": "",
                                                "OWNMEM_AUDIT_DETAIL": "content", "PYTHONUTF8": "1"}))
        self.conn = db.connect()
        self.addCleanup(self.conn.close)
        self.store = MemoryStore(self.conn)

    def add(self, text, **kwargs):
        memory, message = self.store.add(text, skip_dedup=True, **kwargs)
        self.assertIsNotNone(memory, message)
        return memory["id"]

    def test_terminal_demo_runs_a_handoff_in_a_separate_database(self):
        command = [sys.executable, "-m", "ownmem.cli", "demo", "--terminal"]
        result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=120, check=True)
        self.assertIn("Claude Code → OwnMem → Codex", result.stdout)
        self.assertIn("用普通用户账号跑预发回归", result.stdout)
        self.assertIn("1 turn · 3 memories · 0 writes", result.stdout)
        self.assertFalse(audit.list_events(self.conn))

    def test_two_hook_clients_never_share_project_or_mode(self):
        for sid, project, mode in (("chat-a", "alpha", "ghost"), ("chat-b", "beta", "normal")):
            sessions.set_project(self.conn, sid, project)
            sessions.set_mode(self.conn, sid, mode)
            payload = json.dumps({"session_id": sid, "prompt": "same opener"})
            env = dict(os.environ, OWNMEM_CLIENT_ID=sid)
            req = subprocess.run([sys.executable, "-m", "ownmem.cli", "recall", "--hook", "claude"],
                                 input=payload, env=env, text=True, capture_output=True, timeout=120, check=True)
            self.assertEqual(json.loads(req.stdout)["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        with patch.dict(os.environ, {"OWNMEM_CLIENT_ID": "chat-a"}):
            self.assertIn("ghost", mcp_server._t_add_memory("Only chat A said this."))
        with patch.dict(os.environ, {"OWNMEM_CLIENT_ID": "chat-b"}):
            self.assertIn("已保存", mcp_server._t_add_memory("Only chat B said this."))
        self.assertEqual([(m["session_id"], m["project"]) for m in self.store.all_active()], [("chat-b", "beta")])
        bridge.write(self.conn, "claude-code", "chat-b", client="chat-a")
        with patch.dict(os.environ, {"OWNMEM_CLIENT_ID": "chat-a"}):
            with self.assertRaisesRegex(bridge.SessionBindingError, "暂停"):
                mcp_server._t_add_memory("Ambiguous host must not write.")
        bridge.write(self.conn, "claude-code", "chat-b")
        with patch("ownmem.core.proc.chat_host", return_value=""):
            with self.assertRaises(bridge.SessionBindingError):
                mcp_server._t_recall("same opener")

    def test_gateway_late_failure_reverts_request_and_ledger(self):
        mid = self.add("gateway fixture marker", importance="always")
        handler = object.__new__(proxy.GatewayHandler)
        handler.headers = {"X-OwnMem-Session": "synthetic-gateway"}
        handler.path = "/v1/responses"
        handler._guard = Mock(return_value=True)
        raw = b'{ "model":"test", "input":"fixture" }'
        handler._read_body = Mock(return_value=raw)
        handler._pass = Mock()
        handler.log_message = Mock()
        real_log = audit.log

        def fail_final_audit(conn, event, **kwargs):
            if event == "proxy_inject":
                raise RuntimeError("injected audit failure")
            return real_log(conn, event, **kwargs)

        with patch.object(proxy, "OWNMEM_DB", str(db.db_path())), patch.object(audit, "log", side_effect=fail_final_audit):
            handler.do_POST()
        handler._pass.assert_called_once_with("POST", raw)
        self.assertEqual(self.store.get(mid)["hits"], 0)
        self.assertFalse(audit.list_events(self.conn, session_id="synthetic-gateway"))
        self.assertIsNone(self.conn.execute("SELECT 1 FROM sessions WHERE id='synthetic-gateway'").fetchone())

    def test_gateway_responses_continuity_requires_stable_identity(self):
        handler = object.__new__(proxy.GatewayHandler)
        handler.path = "/v1/responses"
        handler.headers = {}
        first = {"input": "prompt", "conversation": "conv_a"}
        second = {"input": "new text", "conversation": {"id": "conv_a"}, "previous_response_id": "resp_a"}
        self.assertEqual(handler._session_id(first), handler._session_id(second))
        self.assertNotEqual(handler._session_id(first), handler._session_id({**first, "conversation": "conv_b"}))
        self.assertEqual(handler._session_id({"input": "prompt", "previous_response_id": "unknown"}), "")
        with patch.object(proxy, "AGENT", "codex"):
            handler.headers = {"thread-id": "chat-a", "session-id": "parent-chat"}
            self.assertEqual(handler._session_id(second), "chat-a")

    def test_staged_drop_and_expiry_scrub_only_selected_copies(self):
        sessions.set_mode(self.conn, "private", "incognito")
        def stage(text):
            return policy.guarded_write(self.conn, text, session_id="private")["staged_id"]

        first = stage("discard marker alpha")
        same = stage("discard marker alpha")
        self.assertEqual(policy.discard(self.conn, "private", sids=[first]), 1)
        self.assertFalse(any(row["detail"] for row in audit.list_events(self.conn) if row["staged_id"] == first))
        self.assertTrue(any(row["detail"] for row in audit.list_events(self.conn) if row["staged_id"] == same))
        self.assertEqual(policy.prune_staged(self.conn, max_age_days=0), (1, 1))
        new = stage("new private candidate")
        self.assertNotIn(new, (first, same))
        export = backup.full_export(self.conn)
        self.assertNotIn("discard marker alpha", json.dumps(export, ensure_ascii=False))
        self.assertTrue(digest.save(self.conn, "private", note="should never persist")["skipped"])
        self.assertFalse(digest.latest(self.conn))

    def test_preview_has_no_persistent_effect_and_turns_count_by_request(self):
        sessions.touch_session(self.conn, "chat")
        self.conn.execute("UPDATE sessions SET updated_at='2001-01-01' WHERE id='chat'")
        ids = [self.add("synthetic mandatory rule " + str(i), importance="always") for i in range(3)]
        before = backup.full_export(self.conn)
        query = "query text should not be stored"
        preview = recall.recall_context(self.conn, query, session_id="chat", log=False)
        after = backup.full_export(self.conn)
        self.assertEqual({**before, "exported_at": ""}, {**after, "exported_at": ""})
        self.assertEqual(set(preview["memories"]), set(ids))
        result = recall.recall_context(self.conn, query, session_id="chat", channel="hook")
        with patch.dict(os.environ, {"OWNMEM_SESSION": "chat"}):
            mcp_server._t_search_memory("synthetic")
        receipt = audit.receipt(self.conn, "chat")
        self.assertEqual(receipt["injection_turns"], 1)
        self.assertEqual(receipt["mcp_queries"], 1)
        self.assertEqual(receipt["distinct_memories_read"], 3)
        turn = audit.list_recall_turns(self.conn, session_id="chat")[0]
        self.assertEqual(turn["metadata"]["chars"], len(result["context"]))
        self.assertEqual(len(turn["metadata"]["included"]), 3)
        self.assertNotIn(query, json.dumps(turn))

    def test_evidence_historical_versions_and_hard_erasure(self):
        sessions.set_project(self.conn, "origin", "alpha")
        evidence = self.add("Synthetic source evidence for a release", project="alpha")
        old = self.add("Release window is early", project="alpha", effective_on="2020-01-01")
        change = policy.guarded_write(self.conn, "Release window is late", session_id="origin", supersedes=old,
                                      effective_on="9999-01-01", evidence=evidence)
        self.assertTrue(change["ok"], change)
        new = change["id"]
        self.assertEqual(self.store.as_of(new, "2025-03-01")["id"], old)
        self.assertEqual(self.store.as_of(new, "9999-12-01")["id"], new)
        self.assertEqual(self.store.get(new)["evidence_ids"], [evidence])
        self.assertEqual(self.store.search("release window", project="alpha")[0][0]["id"], old)
        digest.save(self.conn, "origin", note="Scheduled release change")
        scheduled = digest.latest(self.conn, project="alpha", for_recall=True)
        self.assertIn("Scheduled release change", scheduled["text"])
        self.assertNotIn("Release window is late", scheduled["text"])
        foreign, _ = self.store.add("Foreign entry", project="beta", evidence=evidence)
        self.assertIsNone(foreign)
        recall.recall_context(self.conn, "synthetic source evidence", session_id="origin")
        self.assertTrue(self.store.purge(evidence)[0])
        self.assertEqual(self.store.get(new)["evidence_ids"], [])
        self.assertNotIn(evidence, json.dumps(audit.list_recall_turns(self.conn)))

    def test_old_db_removes_unlinked_staged_excerpts_but_preserves_audit(self):
        import sqlite3

        path = self.directory / "legacy.db"
        old_schema = db.SCHEMA.replace("    turn_id     TEXT NOT NULL DEFAULT '',\n", "").replace(
            "    staged_id   TEXT NOT NULL DEFAULT '',\n", "").replace("    metadata    TEXT NOT NULL DEFAULT '{}'\n", "")
        old_schema = old_schema.replace("    mode        TEXT NOT NULL DEFAULT '',\n);", "    mode        TEXT NOT NULL DEFAULT ''\n);")
        old = sqlite3.connect(path)
        old.executescript(old_schema + "PRAGMA user_version=4;")
        old.execute("INSERT INTO audit_log(ts,event,detail) VALUES ('today','stage','already discarded marker')")
        old.execute("INSERT INTO audit_log(ts,event,detail) VALUES ('today','write','persistent marker')")
        old.commit()
        old.close()
        migrated = db.connect(path)
        self.addCleanup(migrated.close)
        self.assertEqual([(e["event"], e["detail"]) for e in reversed(audit.list_events(migrated))],
                         [("stage", ""), ("write", "persistent marker")])


if __name__ == "__main__":
    main()
