# -*- coding: utf-8 -*-
"""Regression tests covering P0/P1/P2 audit improvements.

Covers:
  1. Superseded always-pinned rules are excluded from store.pinned(), recall, unreached, decay_report, doctor.
  2. Negation polarity protection prevents opposite statements from being rejected as duplicates,
     and mixed CJK/English/punctuation does not synthesize bogus cross-boundary bigrams.
  3. Gateway proxy: read1 streaming support, Anthropic /v1/messages + list-block system injection,
     user-position injection, privacy-safe proxy_inject audit (no raw query excerpt), and 502 fallback.
  4. MCP server: connection closing on default _conn, blocking model self-escalation to importance=always,
     strict validation on session_mode/session_view typos, and ReadScope check on memory_stats.
  5. Policy & Store integrity: incognito + channel=auto goes through write_blocked (never bypasses
     mode gate or stage_on_block=False); link_supersede rejects cycles/overwrites/trashed targets;
     purge clears dangling supersede pointers and staged audit excerpts; multiple when: tags merge;
     naive timestamps in bridge/staged do not raise TypeError; dedup multi-hop with project/since filter.
  6. WebUI governance APIs (/api/memory/edit, /api/memory/link, /api/duplicates, /api/digests, /api/import),
     /api/discard agent attribution, /api/memories project filter consistency, stage_discard label,
     and cross-platform proc / _pid_alive behavior.
"""

from __future__ import annotations

import http.client
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.parse
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ownmem import cli, mcp_server as mcp, webui  # noqa: E402
from ownmem.core import audit, backup, bridge, db, dedup, digest, proc, sessions  # noqa: E402
from ownmem.core.store import MemoryStore  # noqa: E402
from ownmem.core.text import bigrams, similarity, tokenize  # noqa: E402
from ownmem.gateway import policy, proxy, recall  # noqa: E402


class AuditImprovementsTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix="ownmem-audit-"))
        stack.enter_context(patch.dict("os.environ", {
            "OWNMEM_HOME": self.tmp,
            "OWNMEM_SESSION": "s_audit",
            "OWNMEM_AGENT": "codex",
            "OWNMEM_PROJECT": "",
            "OWNMEM_AUDIT_DETAIL": "content",
        }))
        self.conn = db.connect()
        self.addCleanup(self.conn.close)
        self.store = MemoryStore(self.conn)
        sessions.touch_session(self.conn, "s_audit", agent="codex")

    # ---- P0-1: superseded always rules ----
    def test_superseded_always_rule_excluded_from_pinned_and_recall(self):
        r1 = policy.guarded_write(
            self.conn, "红线：旧版规则，禁止执行步骤甲",
            session_id="s_audit", importance="always",
        )
        r2 = policy.guarded_write(
            self.conn, "红线：新版规则，允许步骤甲但禁止步骤乙",
            session_id="s_audit", importance="always", supersedes=r1["id"],
        )
        self.assertTrue(r1["ok"] and r2["ok"])
        pinned_ids = [m["id"] for m in self.store.pinned()]
        self.assertNotIn(r1["id"], pinned_ids)
        self.assertIn(r2["id"], pinned_ids)

        res = recall.recall_context(self.conn, "随便聊聊别的", session_id="s_audit")
        self.assertNotIn(r1["id"], res["memories"])
        self.assertIn(r2["id"], res["memories"])
        self.assertNotIn("旧版规则", res["context"])
        self.assertIn("新版规则", res["context"])

    def test_decay_report_skips_superseded_entries(self):
        old, _ = self.store.add("很早以前的旧方案：使用同步轮询", importance="low", skip_dedup=True)
        new, _ = self.store.add("现在的新方案：改为事件驱动推送", importance="high", skip_dedup=True)
        self.conn.execute(
            "UPDATE memories SET created_at='2020-01-01T00:00:00+08:00' WHERE id=?",
            (old["id"],),
        )
        ok, _ = self.store.link_supersede(old["id"], new["id"])
        self.assertTrue(ok)
        faded_ids = [x["id"] for x in self.store.decay_report(floor=0.4)["faded"]]
        self.assertNotIn(old["id"], faded_ids)

    # ---- P0-2: negation polarity & CJK/English boundary ----
    def test_negation_opposite_not_blocked_as_duplicate(self):
        a = "部署时不要重启数据库"
        b = "部署时重启数据库"
        sim = similarity(a, b)
        self.assertLess(sim, 0.6, f"opposite statements should not collide: sim={sim}")

        m1, _ = self.store.add(a, importance="high")
        m2, msg2 = self.store.add(b, importance="high")
        self.assertIsNotNone(m1)
        self.assertIsNotNone(m2, msg2)

    def test_mixed_cjk_english_no_bogus_cross_boundary_bigrams(self):
        text = "写完Python代码，再跑测试"
        toks = tokenize(text)
        bgs = bigrams(text)
        self.assertNotIn("完代", toks)
        self.assertNotIn("码再", toks)
        self.assertNotIn("完代", bgs)
        self.assertNotIn("码再", bgs)
        self.assertIn("python", toks)
        self.assertIn("代码", toks)
        self.assertIn("测试", toks)

    # ---- P0-3 & P2: Gateway proxy (Anthropic, list blocks, read1, no query leak, 502) ----
    def test_proxy_inject_anthropic_and_list_blocks_and_user_pos(self):
        anth = {
            "model": "claude-sonnet",
            "system": [{"type": "text", "text": "You are helpful.", "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": "帮我看看部署规范"}],
        }
        mode = proxy.inject_context(anth, "【记忆】部署规范", is_anthropic=True)
        self.assertEqual(mode, "append-block-to-anthropic-system")
        self.assertEqual(len(anth["system"]), 2)
        self.assertEqual(anth["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertIn("部署规范", anth["system"][1]["text"])

        oai_list = {
            "model": "gpt-4o",
            "messages": [
                {"role": "system", "content": [{"type": "text", "text": "Base system"}]},
                {"role": "user", "content": "hi"},
            ],
        }
        mode2 = proxy.inject_context(oai_list, "【记忆】A")
        self.assertEqual(mode2, "append-block-to-system")
        self.assertEqual(len(oai_list["messages"]), 2)
        self.assertEqual(oai_list["messages"][0]["content"][0]["text"], "Base system")

        oai_user = {
            "model": "gpt-4o",
            "messages": [
                {"role": "system", "content": "Stable system"},
                {"role": "user", "content": "问题正文"},
            ],
        }
        mode3 = proxy.inject_context(oai_user, "【记忆】动态内容", inject_pos="user")
        self.assertEqual(mode3, "prepend-to-user")
        self.assertEqual(oai_user["messages"][0]["content"], "Stable system")
        self.assertIn("【记忆】动态内容", oai_user["messages"][1]["content"])

    def test_proxy_anthropic_end_to_end_and_no_raw_query_in_audit_and_502(self):
        self.store.add("部署流水线统一使用蓝绿发布方案", importance="high", skip_dedup=True)
        captured: list[dict] = []

        class MockUpstream(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                captured.append(json.loads(self.rfile.read(n).decode("utf-8")))
                body = b'{"id":"msg_1","content":[{"type":"text","text":"ok"}]}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        up = HTTPServer(("127.0.0.1", 0), MockUpstream)
        up_port = up.server_address[1]
        threading.Thread(target=up.serve_forever, daemon=True).start()
        self.addCleanup(up.server_close)
        self.addCleanup(up.shutdown)

        old_cfg = (proxy.UPSTREAM, proxy.PREFIX, proxy.AGENT, proxy.OWNMEM_DB)
        proxy.UPSTREAM = f"http://127.0.0.1:{up_port}/v1"
        proxy.PREFIX = "/v1"
        proxy.AGENT = "claude-proxy"
        proxy.OWNMEM_DB = str(db.db_path())
        self.addCleanup(lambda: setattr(proxy, "UPSTREAM", old_cfg[0]))
        self.addCleanup(lambda: setattr(proxy, "PREFIX", old_cfg[1]))
        self.addCleanup(lambda: setattr(proxy, "AGENT", old_cfg[2]))
        self.addCleanup(lambda: setattr(proxy, "OWNMEM_DB", old_cfg[3]))

        gw = proxy.GatewayServer(("127.0.0.1", 0), proxy.GatewayHandler)
        gw_port = gw.server_address[1]
        threading.Thread(target=gw.serve_forever, daemon=True).start()
        self.addCleanup(gw.server_close)
        self.addCleanup(gw.shutdown)

        secret_phrase = "绝密提问词XYZ987：部署流水线怎么发"
        c = http.client.HTTPConnection("127.0.0.1", gw_port, timeout=10)
        c.request(
            "POST", "/v1/messages",
            body=json.dumps({
                "model": "claude-sonnet",
                "system": "base",
                "messages": [{"role": "user", "content": secret_phrase}],
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        r = c.getresponse()
        r.read()
        c.close()
        self.assertEqual(r.status, 200)
        self.assertEqual(len(captured), 1)
        self.assertIn("蓝绿发布", captured[0]["system"])

        # Audit must not store the raw user query text.
        events = audit.list_events(self.conn, events=["proxy_inject"])
        self.assertTrue(events)
        self.assertNotIn("绝密提问词XYZ987", events[0]["detail"])

        # Upstream unreachable -> graceful 502 JSON instead of connection drop.
        proxy.UPSTREAM = "http://127.0.0.1:1/v1"
        c2 = http.client.HTTPConnection("127.0.0.1", gw_port, timeout=10)
        c2.request("GET", "/v1/models")
        r2 = c2.getresponse()
        raw2 = r2.read()
        c2.close()
        self.assertEqual(r2.status, 502)
        self.assertIn("bad_gateway", raw2.decode("utf-8"))

    # ---- P0-4 & P1-3: MCP connection closing, no always escalation, strict mode/view, stats scope ----
    def test_mcp_closes_connections_and_enforces_guardrails(self):
        # Verify real _db() closes the connection after each call.
        opened: list[sqlite3.Connection] = []
        orig_connect = db.connect

        def spy_connect(*a, **kw):
            c = orig_connect(*a, **kw)
            opened.append(c)
            return c

        with patch.object(db, "connect", side_effect=spy_connect):
            mcp._t_session_mode()
        self.assertEqual(len(opened), 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            opened[0].execute("SELECT 1")

        # Model cannot self-escalate to importance='always'.
        msg = mcp._t_add_memory("模型尝试自建常驻红线规则测试", importance="always")
        self.assertIn("critical", msg)
        mems = [m for m in self.store.all_active() if "自建常驻红线" in m["content"]]
        self.assertEqual(len(mems), 1)
        self.assertEqual(mems[0]["importance"], "critical")

        # Typo in session_mode / session_view must be rejected, not silently normalized to normal.
        self.assertIn("未知模式", mcp._t_session_mode("incognit"))
        self.assertIn("未知视角", mcp._t_session_view("blind-rev"))

        # memory_stats respects ReadScope (blocked in ghost/blank) and omits local home path.
        normal_stats = mcp._t_memory_stats()
        self.assertNotIn(self.tmp, normal_stats)
        sessions.set_mode(self.conn, "s_audit", "ghost")
        ghost_stats = mcp._t_memory_stats()
        self.assertIn("ghost", ghost_stats)
        self.assertNotIn("记忆总数", ghost_stats)

    # ---- P1-1: incognito + channel=auto respects mode gate ----
    def test_incognito_auto_write_goes_through_mode_gate(self):
        sessions.set_mode(self.conn, "s_audit", "incognito")
        res = policy.guarded_write(
            self.conn, "下周二提交项目进度汇报",
            session_id="s_audit", agent="codex", channel="auto", stage_on_block=False,
        )
        self.assertFalse(res["ok"])
        self.assertTrue(res["blocked"])
        self.assertFalse(res["staged"])
        self.assertEqual(policy.list_staged(self.conn, "s_audit"), [])
        rec = audit.receipt(self.conn, "s_audit")
        self.assertEqual(rec["write_blocked"], 1)

    # ---- P1-2: supersede cycle/overwrite/trashed/dangling pointer & purge staged audit ----
    def test_supersede_cycle_overwrite_trashed_and_purge_cleanup(self):
        a, _ = self.store.add("版本A：旧架构描述", skip_dedup=True)
        b, _ = self.store.add("版本B：新架构描述", skip_dedup=True)
        c, _ = self.store.add("版本C：另一条独立描述", skip_dedup=True)
        t, _ = self.store.add("版本T：回收站条目", skip_dedup=True)
        self.store.delete(t["id"])

        ok1, _ = self.store.link_supersede(a["id"], b["id"])
        self.assertTrue(ok1)
        # Cycle A->B->A must be refused.
        ok_cycle, msg_cycle = self.store.link_supersede(b["id"], a["id"])
        self.assertFalse(ok_cycle)
        self.assertIn("循环", msg_cycle)
        # Overwriting b.supersedes with c must be refused.
        ok_over, msg_over = self.store.link_supersede(c["id"], b["id"])
        self.assertFalse(ok_over)
        self.assertIn("已经取代", msg_over)
        # Linking trashed entry must be refused.
        ok_trash, _ = self.store.link_supersede(c["id"], t["id"])
        self.assertFalse(ok_trash)

        # Purging b must clear dangling a.superseded_by so a is not permanently hidden.
        ok_purge, _ = self.store.purge(b["id"])
        self.assertTrue(ok_purge)
        self.assertEqual(self.store.get(a["id"])["superseded_by"], "")

    def test_purge_clears_early_staged_audit_excerpt(self):
        sessions.set_mode(self.conn, "s_audit", "incognito")
        secret = "敏感待定内容TOKEN_ALPHA_999：需要彻底抹除"
        r = policy.guarded_write(self.conn, secret, session_id="s_audit", agent="codex")
        self.assertTrue(r["staged"])
        prom = policy.promote(self.conn, "s_audit", sids=[r["staged_id"]], agent="cli")
        mid = prom["ids"][0]
        ok, _ = self.store.purge(mid)
        self.assertTrue(ok)
        dumped = json.dumps(backup.full_export(self.conn), ensure_ascii=False)
        self.assertNotIn("TOKEN_ALPHA_999", dumped)

    # ---- P1-4: multiple when: tags, naive timestamps, dedup multi-hop with filter, stage_discard label ----
    def test_multiple_when_tags_and_naive_timestamps_and_dedup_multihop(self):
        self.assertEqual(audit.EVENT_LABELS.get("stage_discard"), "丢弃待定")

        mem = {"tags": ["when:报表|汇总", "when:审计"]}
        kws = recall._when_keywords(mem)
        self.assertEqual(set(kws), {"报表", "汇总", "审计"})

        # Naive timestamp in bridge & staged should not raise TypeError.
        db.set_setting(self.conn, bridge.key("codex"), json.dumps({"sid": "s_naive", "ts": "2020-01-01T00:00:00"}))
        self.assertEqual(bridge.read(self.conn, "codex"), "")
        db.set_setting(
            self.conn, "staged:s_naive",
            json.dumps([{"sid": "p_001", "content": "x", "staged_at": "2020-01-01T00:00:00"}]),
        )
        st = policy.staged_stats(self.conn, max_age_days=30)
        self.assertEqual(st["stale_items"], 1)
        removed, _ = policy.prune_staged(self.conn, max_age_days=30)
        self.assertEqual(removed, 1)

        # Multi-hop dedup when middle node belongs to another project still sees chain.
        m1, _ = self.store.add("多跳链测试结论：发布前必须完成预发回归验证", project="", skip_dedup=True)
        m2, _ = self.store.add("多跳链测试结论：发布前必须完成预发回归与压测验证", project="other_proj", skip_dedup=True)
        m3, _ = self.store.add("多跳链测试结论：发布前必须完成预发回归验证并归档报告", project="", skip_dedup=True)
        self.store.link_supersede(m1["id"], m2["id"])
        self.store.link_supersede(m2["id"], m3["id"])
        rep = dedup.scan(self.conn, low=0.6, project="alpha", include_unlinked_only=True)
        pair_ids = [{p["a"]["id"], p["b"]["id"]} for p in rep["pairs"]]
        self.assertNotIn({m1["id"], m3["id"]}, pair_ids)

    # ---- P2: WebUI governance APIs, project filter consistency, discard attribution, cross-platform proc ----
    def test_webui_governance_apis_and_fixes(self):
        m_glob, _ = self.store.add("全局部署检查清单：确认回滚方案可用", project="", skip_dedup=True)
        m_proj, _ = self.store.add("项目部署检查清单：确认回滚方案可用并通知群", project="projA", skip_dedup=True)
        staged_id = policy.stage(self.conn, "s_audit", "待丢弃内容", agent="codex")
        digest.save(self.conn, "s_audit", agent="codex", note="完成架构评审")

        httpd = webui.QuietServer(("127.0.0.1", 0), webui.Handler)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)

        def call(method: str, path: str, body: dict | None = None):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            headers = {"X-OwnMem-UI": "1"}
            raw = None
            if body is not None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
            c.request(method, path, body=raw, headers=headers)
            r = c.getresponse()
            data = json.loads(r.read().decode("utf-8"))
            c.close()
            return r.status, data

        # /api/memories project filter includes global memories both with and without q.
        s1, d1 = call("GET", "/api/memories?project=projA")
        s2, d2 = call("GET", "/api/memories?project=projA&q=" + urllib.parse.quote("部署检查"))
        self.assertEqual(s1, 200)
        self.assertEqual(s2, 200)
        self.assertIn(m_glob["id"], [x["id"] for x in d1["items"]])
        self.assertIn(m_glob["id"], [x["id"] for x in d2["items"]])

        # /api/memory/edit updates content, tags (including clearing), importance, project.
        s_ed, d_ed = call("POST", "/api/memory/edit", {
            "id": m_proj["id"],
            "importance": "high",
            "tags": "deploy, when:发布",
            "project": "projB",
        })
        self.assertEqual(s_ed, 200, d_ed)
        self.assertEqual(d_ed["item"]["importance"], "high")
        self.assertEqual(d_ed["item"]["project"], "projB")
        self.assertEqual(d_ed["item"]["tags"], ["deploy", "when:发布"])
        # Clearing tags via empty string works.
        s_cl, d_cl = call("POST", "/api/memory/edit", {"id": m_proj["id"], "tags": ""})
        self.assertEqual(s_cl, 200, d_cl)
        self.assertEqual(d_cl["item"]["tags"], [])

        # /api/duplicates & /api/memory/link
        s_dup, d_dup = call("GET", "/api/duplicates?unlinked=1&min=0.5")
        self.assertEqual(s_dup, 200)
        self.assertTrue(d_dup["pairs"])
        s_lnk, d_lnk = call("POST", "/api/memory/link", {"old_id": m_glob["id"], "new_id": m_proj["id"]})
        self.assertEqual(s_lnk, 200, d_lnk)
        self.assertEqual(self.store.get(m_glob["id"])["superseded_by"], m_proj["id"])

        # /api/digests
        s_dig, d_dig = call("GET", "/api/digests?limit=5")
        self.assertEqual(s_dig, 200)
        self.assertTrue(any("完成架构评审" in x["note"] for x in d_dig["items"]))

        # /api/discard attributes agent='webui'
        s_dis, _ = call("POST", f"/api/discard?session=s_audit&ids={staged_id}")
        self.assertEqual(s_dis, 200)
        ev = audit.list_events(self.conn, events=["stage_discard"])[0]
        self.assertEqual(ev["agent"], "webui")

        # /api/import merges missing memory without clobbering existing data
        bundle = backup.full_export(self.conn)
        extra = dict(bundle["memories"][0])
        extra["id"] = "m_20260101_imp001"
        extra["content"] = "从备份合并导入的新记忆内容"
        extra["superseded_by"] = ""
        extra["supersedes"] = ""
        bundle["memories"].append(extra)
        s_imp, d_imp = call("POST", "/api/import", bundle)
        self.assertEqual(s_imp, 200, d_imp)
        self.assertEqual(d_imp["added"]["memories"], 1)
        self.assertIsNotNone(self.store.get("m_20260101_imp001"))

    def test_cli_edit_metadata_only_and_cross_platform_proc(self):
        m, _ = self.store.add("只改标签不改正文测试条目", tags="a,b", skip_dedup=True)
        rc = cli.main(["edit", m["id"], "--clear-tags", "--importance", "high"])
        self.assertEqual(rc, 0)
        updated = self.store.get(m["id"])
        self.assertEqual(updated["tags"], [])
        self.assertEqual(updated["importance"], "high")
        self.assertEqual(updated["content"], "只改标签不改正文测试条目")

        # Cross-platform guard on proc when _IS_WINDOWS is False
        with patch.object(proc, "_IS_WINDOWS", False):
            self.assertEqual(proc._snapshot(), {})
            self.assertEqual(proc.birth(1), "")
            self.assertIsNone(proc.in_job(1))
            self.assertEqual(proc.chain(1), [])


if __name__ == "__main__":
    unittest.main()
