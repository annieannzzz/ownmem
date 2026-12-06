# -*- coding: utf-8 -*-
"""体检修复的回归测试。

锁住历轮修掉的东西，防止以后改回去：
  1. 召回默认完整注入、预算按实际注入长度扣账、有常驻时长记忆也能破例进场
  2. 待定区：事务不丢条目、元数据（kind/project/importance/tags）原样还原
  3. 备份闭环：全量导出六张表、合并/整本还原、拒收外来备份、SQLite 快照
  4. 搜索不再被悄悄截到 30 条
  5. 判重候选走纯 BM25（常驻记忆不再无条件占位）
  6. 并发创建同一会话不炸（INSERT OR IGNORE）
  7. 网关：非对象 JSON 放行不崩、chunked 请求体不再被丢、记忆正常注入
  8. 容量淘汰永远轮不到 always
  9. 2026-11-17：场景门不再挤占相关记忆名额；并发挂链不分叉
 10. 2026-11-17 CLI：budget --reset 真的重置；mode/view 拼错报错而非静默回落；
     digest --session-end 结束且沉淀；edit 校验前置不留半更新、改写要过判重
11. 2026-11-23 接 MCode：hook payload 与 MCP 首行带 BOM 也要能解析
"""

from __future__ import annotations

import http.client
import json
import os
import sqlite3
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP = tempfile.mkdtemp(prefix="ownmem-fixes-")
os.environ["OWNMEM_HOME"] = TMP

from ownmem.core import backup, db, sessions  # noqa: E402
from ownmem.core import store as store_mod  # noqa: E402
from ownmem.core.search import rank  # noqa: E402
from ownmem.core.store import MemoryStore  # noqa: E402
from ownmem.core.text import tokenize  # noqa: E402
from ownmem.gateway import policy, proxy, recall  # noqa: E402

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, ok: bool, extra: str = "") -> None:
    (PASS if ok else FAIL).append(name)
    mark = "OK  " if ok else "FAIL"
    print(f"{mark} {name}" + (f"  → {extra}" if extra and not ok else ""))


def main() -> int:
    conn = db.connect()
    sid = sessions.new_session_id()
    sessions.set_mode(conn, sid, "normal")
    store = MemoryStore(conn)

    print(f"\n=== 体检修复回归测试（数据目录 {TMP}）===\n")

    # ---- 1. 召回：完整注入 + 账实一致 ----
    long_text = "定案结论：经过三轮讨论最终拍板，" + "细节论证" * 150 + "。尾部标记XYZEND"
    mem_long, _ = store.add(long_text, agent="test", session_id=sid, skip_dedup=True)
    r = recall.recall_context(
        conn, "定案结论 三轮讨论 拍板", session_id=sid, agent="test", log=False)
    check("长记忆默认完整注入（尾部在场）", "尾部标记XYZEND" in r["context"])
    check("预算按实际注入长度扣账（不浪费）",
          r["budget"]["used"] >= len(long_text),
          f"used={r['budget']['used']} len={len(long_text)}")

    # 有常驻记忆时，超预算的最相关长记忆仍应破例进场（旧兜底条件永远不触发）
    pin, _ = store.add("常驻红线：这条规则任何时候都要遵守。",
                       importance="always", agent="test", session_id=sid, skip_dedup=True)
    huge_text = "超长决策记录：" + "论证过程" * 600 + "。完"  # ~3000 字 > 2400 预算
    mem_huge, _ = store.add(huge_text, agent="test", session_id=sid, skip_dedup=True)
    r2 = recall.recall_context(
        conn, "超长决策记录 论证过程", session_id=sid, agent="test", log=False)
    check("有常驻记忆时超预算长记忆仍破例进场", mem_huge["id"] in r2.get("memories", []))
    check("破例注入的也是完整全文", "。完" in r2["context"])

    # 预览模式可配置：设了 recall_preview 才截断，且按截断长度扣账
    db.set_setting(conn, "recall_preview", "100")
    r3 = recall.recall_context(
        conn, "定案结论 三轮讨论 拍板", session_id=sid, agent="test", log=False)
    check("预览模式截断注入", "尾部标记XYZEND" not in r3["context"])
    check("预览模式按截断长度扣账", r3["budget"]["used"] <= 200,
          f"used={r3['budget']['used']}")
    db.set_setting(conn, "recall_preview", "")  # 还原默认（完整注入）

    # ---- 2. 待定区：元数据 + 并发 ----
    sid2 = sessions.new_session_id()
    sessions.set_mode(conn, sid2, "incognito")
    res = policy.guarded_write(
        conn, "踩坑：截图通道失效时改用无头浏览器，别反复重试。",
        session_id=sid2, agent="test", kind="pitfall",
        project="proj-x", importance="high", tags="截图",
    )
    check("隐身写入被拦并转待定", res["blocked"] and res["staged"])
    staged = policy.list_staged(conn, sid2)
    check("待定区保存了元数据",
          staged and staged[0].get("kind") == "pitfall"
          and staged[0].get("project") == "proj-x"
          and staged[0].get("importance") == "high")
    pr = policy.promote(conn, sid2, sids=[staged[0]["sid"]], agent="test")
    promoted = store.get(pr["ids"][0]) if pr["ids"] else None
    check("挑选保存还原全部元数据",
          promoted is not None and promoted["kind"] == "pitfall"
          and promoted["project"] == "proj-x" and promoted["importance"] == "high"
          and "截图" in (promoted.get("tags") or []))

    sid3 = sessions.new_session_id()
    errors: list[str] = []

    def stage_worker(n: int) -> None:
        c = db.connect()
        try:
            for i in range(15):
                policy.stage(c, sid3, f"并发条目-{n}-{i}", agent="test")
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))
        finally:
            c.close()

    threads = [threading.Thread(target=stage_worker, args=(n,)) for n in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    items = policy.list_staged(conn, sid3)
    check("并发暂存不丢条目", len(items) == 30 and not errors, f"{len(items)} 条, {errors}")
    check("并发暂存编号不重复", len({it["sid"] for it in items}) == 30)

    # ---- 3. 备份闭环 ----
    bundle = backup.full_export(conn, version="test")
    check("全量导出六张表齐全",
          all(k in bundle for k in ("memories", "trash", "audit", "sessions", "digests", "settings")))
    check("导出剔除会话级瞬态键",
          not any(k.startswith(("active_session:", "af:", "af_answer:")) for k in bundle["settings"]))

    conn2 = db.connect(Path(TMP) / "other.db")
    store2 = MemoryStore(conn2)
    store2.add("目标库原有的记忆", agent="test", session_id=sid, skip_dedup=True)
    added = backup.import_bundle(conn2, bundle)
    check("合并导入补进记忆", added["memories"] == len(bundle["memories"]))
    check("合并导入不动现有审计", added["audit"] == 0)
    added2 = backup.import_bundle(conn2, bundle, replace=True)
    check("整本还原恢复审计流水", added2["audit"] == len(bundle["audit"]))
    try:
        backup.import_bundle(conn2, {"app": "SomeoneElse"})
        rejected = False
    except ValueError:
        rejected = True
    check("拒收非 OwnMem 备份", rejected)
    conn2.close()

    snap = Path(TMP) / "snap.db"
    size = backup.backup_file(conn, snap)
    ro = sqlite3.connect(f"file:{snap}?mode=ro", uri=True)
    n_snap = ro.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
    n_live = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
    ro.close()
    check("SQLite 快照一致可读", size > 0 and n_snap == n_live)

    # ---- 4. 搜索上限 ----
    sid4 = sessions.new_session_id()
    for i in range(40):
        store.add(f"斑马鱼实验记录第{i}号：结论一致，数据见附表。",
                  agent="test", session_id=sid4, skip_dedup=True)
    hits = store.search("斑马鱼实验", limit=40)
    check("搜索不再被悄悄截到 30 条", len(hits) == 40, f"实际 {len(hits)}")

    # ---- 5. 判重候选：纯 BM25，不无条件置顶常驻 ----
    items_all = store.all_active()
    toks = tokenize("完全无关的查询词汇甲乙丙")
    weighted = rank(items_all, toks, limit=30, weighted=True)
    pure = rank(items_all, toks, limit=30, weighted=False)
    check("召回加权模式仍置顶常驻（原行为不变）",
          any(m["id"] == pin["id"] for m, _ in weighted))
    check("判重纯 BM25 模式不再让常驻占位",
          not any(m["id"] == pin["id"] for m, _ in pure))

    # ---- 6. 并发创建会话 ----
    touch_errors: list[str] = []

    def touch_worker(sx: str) -> None:
        c = db.connect()
        try:
            sessions.touch_session(c, sx, agent="test")
        except Exception as exc:  # noqa: BLE001
            touch_errors.append(repr(exc))
        finally:
            c.close()

    for k in range(8):
        sx = f"race-test-{k}"
        ts = [threading.Thread(target=touch_worker, args=(sx,)) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
    n_sess = conn.execute(
        "SELECT COUNT(*) c FROM sessions WHERE id LIKE 'race-test-%'"
    ).fetchone()["c"]
    check("并发创建同一会话不炸", not touch_errors, str(touch_errors))
    check("并发创建只留一条会话", n_sess == 8, f"实际 {n_sess}")

    # ---- 7. 网关：fail-open + chunked + 注入 ----
    received: list[bytes] = []

    class Stub(BaseHTTPRequestHandler):
        def log_message(self, *a):  # noqa: A003
            pass

        def do_POST(self):  # noqa: N802
            ln = int(self.headers.get("Content-Length") or 0)
            received.append(self.rfile.read(ln))
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    stub = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    proxy.UPSTREAM = f"http://127.0.0.1:{stub.server_address[1]}"
    proxy.PREFIX = "/v1"
    proxy.AGENT = "fixtest"
    proxy.OWNMEM_DB = str(db.db_path())
    gw = ThreadingHTTPServer(("127.0.0.1", 0), proxy.GatewayHandler)
    threading.Thread(target=gw.serve_forever, daemon=True).start()
    gport = gw.server_address[1]

    def gpost(path: str, body: bytes, headers: dict | None = None):
        c = http.client.HTTPConnection("127.0.0.1", gport, timeout=15)
        c.request("POST", path, body=body,
                  headers={"Content-Type": "application/json", "X-OwnMem-Session": sid, **(headers or {})})
        resp = c.getresponse()
        raw = resp.read()
        c.close()
        return resp.status, raw

    s, raw = gpost("/v1/chat/completions", b"[1, 2, 3]")
    check("非对象 JSON 请求放行不崩（fail-open）",
          s == 200 and json.loads(raw).get("ok") is True)

    store.add("网关测试记忆：上游必须校验 TLS 证书，密钥不落日志。",
              agent="test", session_id=sid, skip_dedup=True)
    payload = {"model": "m", "messages": [
        {"role": "user", "content": "上游 TLS 证书怎么校验"}]}
    s, raw = gpost("/v1/chat/completions", json.dumps(payload).encode("utf-8"))
    fwd = json.loads(received[-1]) if received else {}
    injected = any(
        "网关测试记忆" in (m.get("content") or "")
        for m in fwd.get("messages", [])
        if m.get("role") in ("system", "developer")
    )
    check("正常请求记忆注入成功", s == 200 and injected)

    s, raw = gpost("/v1/chat/completions", b"5\r\nhello\r\n0\r\n\r\n",
                   headers={"Transfer-Encoding": "chunked",
                            "Content-Type": "application/json"})
    check("chunked 请求体被完整解码转发（不再静默丢空）",
          s == 200 and received and received[-1] == b"hello")

    c = http.client.HTTPConnection("127.0.0.1", gport, timeout=10)
    c.request("GET", "/ownmem/health")
    resp = c.getresponse()
    health = json.loads(resp.read())
    c.close()
    check("health 端点可用", resp.status == 200 and health.get("ok") is True)

    gw.shutdown()
    gw.server_close()
    stub.shutdown()
    stub.server_close()

    # ---- 8. 容量淘汰永不碰 always（放最后：会把测试库淘汰一遍）----
    old_cap = store_mod.MAX_MEMORIES
    store_mod.MAX_MEMORIES = 6
    try:
        a, _ = store.add("容量测试常驻红线：永远不许淘汰我。",
                         importance="always", agent="test", session_id=sid, skip_dedup=True)
        got = store.get(a["id"])
        check("容量淘汰永远轮不到 always", got is not None and got["status"] == "active")
        n_always = conn.execute(
            "SELECT COUNT(*) c FROM memories WHERE importance='always' AND status='active'"
        ).fetchone()["c"]
        check("overflow 再大也不动任何常驻", n_always == 2, f"剩 {n_always} 条")
    finally:
        store_mod.MAX_MEMORIES = old_cap

    # ---- 9. 场景门不再挤占相关记忆名额（2026-11-17）----
    # 被场景门拦下的常驻记忆在 rank() 里仍拿置顶分，旧代码只给 limit
    # 补偿 pinned_ids 的数量——门一多，检索前 N 名全是被拦的常驻条目，
    # 真正相关的记忆一条都进不了候选（实测：注入 0 条相关）。
    sid9 = sessions.new_session_id()
    for i in range(9):
        store.add(f"场景规则{i}：只在报表统计话题生效",
                  importance="always", tags="when:报表|统计",
                  agent="test", session_id=sid9, skip_dedup=True)
    store.add("真红线：不得使用任何账号凭据",
              importance="always", agent="test", session_id=sid9, skip_dedup=True)
    fund_ids = []
    for i in range(3):
        m, _ = store.add(f"基金投资结论{i}：定投宽基指数",
                         agent="test", session_id=sid9, skip_dedup=True)
        fund_ids.append(m["id"])
    r9 = recall.recall_context(
        conn, "基金能买吗", session_id=sid9, agent="test", log=False)
    hit_fund = [i for i in fund_ids if i in r9.get("memories", [])]
    check("场景门关闭的常驻规则不再挤掉相关记忆", hit_fund, f"命中 {hit_fund}")
    check("场景门条目本身仍不出场", "场景规则" not in r9["context"])

    # ---- 9b. 并发挂链不分叉（2026-11-17）----
    old9, _ = store.add("并发挂链：旧结论版本甲",
                        agent="test", session_id=sid, skip_dedup=True)
    new9a, _ = store.add("并发挂链：新结论版本乙",
                         agent="test", session_id=sid, skip_dedup=True)
    new9b, _ = store.add("并发挂链：新结论版本丙",
                         agent="test", session_id=sid, skip_dedup=True)
    link_ok: list[bool] = []
    link_err: list[str] = []

    def link_worker(new_id: str) -> None:
        c = db.connect()
        try:
            ok, _msg = MemoryStore(c).link_supersede(old9["id"], new_id)
            link_ok.append(ok)
        except Exception as exc:  # noqa: BLE001
            link_err.append(repr(exc))
        finally:
            c.close()

    lts = [threading.Thread(target=link_worker, args=(new9a["id"],)),
           threading.Thread(target=link_worker, args=(new9b["id"],))]
    for t in lts:
        t.start()
    for t in lts:
        t.join()
    n_sup = conn.execute(
        "SELECT COUNT(*) c FROM memories WHERE supersedes=?", (old9["id"],)
    ).fetchone()["c"]
    check("并发挂链只成功一条", not link_err and link_ok.count(True) == 1,
          f"ok={link_ok} err={link_err}")
    check("旧条不会被两条新结论同时取代（不分叉）", n_sup == 1, f"supersedes 指针 {n_sup} 条")

    # ---- 10. CLI 行为修复（子进程级，2026-11-17）----
    import subprocess

    def run_cli(*argv: str):
        env = dict(os.environ, OWNMEM_HOME=str(TMP), PYTHONPATH=str(ROOT),
                   PYTHONUTF8="1", OWNMEM_SESSION="")
        p = subprocess.run(
            [sys.executable, "-m", "ownmem.cli", *argv],
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=120,
        )
        return p.returncode, p.stdout, p.stderr

    # budget --reset 旧代码永远执行不到（展示分支提前 return）
    rc, out, _err = run_cli("budget", "--recall", "5000")
    check("budget --recall 设置成功", rc == 0 and "5000" in out, out)
    rc, out, _err = run_cli("budget", "--reset")
    check("budget --reset 真的重置", rc == 0 and "已恢复默认预算" in out, out)
    rc, out, _err = run_cli("budget")
    check("重置后回到默认值 2400", "2400" in out, out)

    # mode 拼错必须报错：静默回落 normal 等于隐私开关形同虚设
    rc, _out, err = run_cli("mode", "incognit")
    check("mode 拼错报错退出", rc == 1 and "未知模式" in err, f"rc={rc} err={err}")
    rc, out, _err = run_cli("mode", "incognito")
    check("mode 正确拼写仍可用", rc == 0 and "incognito" in out, out)
    rc, _out, err = run_cli("view", "blnd-revew")
    check("view 拼错报错退出", rc == 1 and "未知视角" in err, f"rc={rc} err={err}")

    # digest --session-end：结束 + 沉淀（旧代码只结束不沉淀）
    sid10 = "s_digest_fix"
    env_add = dict(os.environ, OWNMEM_HOME=str(TMP), PYTHONPATH=str(ROOT),
                   PYTHONUTF8="1", OWNMEM_SESSION=sid10)
    p = subprocess.run([sys.executable, "-m", "ownmem.cli", "add", "沉淀链路测试内容"],
                       capture_output=True, text=True, encoding="utf-8",
                       env=env_add, timeout=120)
    check("digest 测试：先写入一条", p.returncode == 0, p.stderr)
    rc, out, _err = run_cli("digest", "--session-end", "--session", sid10)
    check("digest --session-end 结束且沉淀",
          rc == 0 and "已结束会话" in out and "并沉淀" in out, out)
    n_dig = conn.execute(
        "SELECT COUNT(*) c FROM session_digests WHERE session_id=?", (sid10,)
    ).fetchone()["c"]
    check("沉淀真的落了库", n_dig == 1, f"{n_dig} 条")

    # edit：校验前置不留半更新、改写要过判重
    edit_mem, _ = store.add("编辑测试：原始内容保持原样",
                            agent="test", session_id=sid, skip_dedup=True)
    twin_mem, _ = store.add("编辑孪生：与改写目标高度相似的目标条目",
                            agent="test", session_id=sid, skip_dedup=True)
    rc, out, _err = run_cli("edit", edit_mem["id"], "编辑测试：非法重要度的改写",
                            "--importance", "super-duper")
    after = store.get(edit_mem["id"])
    # argparse 的 choices（rc=2）与 cmd_edit 的前置校验（rc=1）都算拒绝，
    # 关键属性是：拒绝时一行 SQL 都没跑（无半更新）
    check("edit 非法重要度整体拒绝（无半更新）",
          rc in (1, 2) and after["content"] == "编辑测试：原始内容保持原样"
          and not after.get("updated_at"), f"rc={rc} content={after['content']!r}")
    rc, _out, err = run_cli("edit", edit_mem["id"], "编辑孪生：与改写目标高度相似的目标条目")
    check("edit 改成与别条高度相似的内容被拒",
          rc == 1 and "高度相似" in err, f"rc={rc} err={err}")
    rc, out, _err = run_cli("edit", edit_mem["id"], "编辑测试：合法的改写内容", "--importance", "high")
    after = store.get(edit_mem["id"])
    n_edit_audit = conn.execute(
        "SELECT COUNT(*) c FROM audit_log WHERE memory_id=? AND event='write'",
        (edit_mem["id"],),
    ).fetchone()["c"]
    check("edit 合法改写成功且留痕",
          rc == 0 and after["content"] == "编辑测试：合法的改写内容"
          and after["importance"] == "high" and after.get("updated_at")
          and n_edit_audit >= 1, f"rc={rc}")
    # edit --tags 按 store 口径存 JSON 数组（裸字符串会让 when: 约定失效）
    rc, out, _err = run_cli("edit", edit_mem["id"], "编辑测试：合法的改写内容",
                             "--tags", "when:报表|统计")
    after = store.get(edit_mem["id"])
    check("edit --tags 存成 JSON 数组", isinstance(after.get("tags"), list)
          and "when:报表|统计" in (after.get("tags") or []), repr(after.get("tags")))

    # ---- 11. BOM 容忍（2026-11-23：接 MCode 时踩到）----
    # Windows 上 PowerShell 管道、部分编码器会在 JSON 前塞 U+FEFF，
    # 而 str.strip() 不吃它——hook 场景整段 JSON 被当 prompt 去检索，
    # MCP 场景整行被丢掉（服务端只留一句「忽略非 JSON 输入」）。
    from ownmem.cli import _read_hook_payload
    from ownmem.core.text import strip_bom

    check("strip_bom 去掉 BOM", strip_bom('\ufeff{"a":1}') == '{"a":1}')
    check("strip_bom 不误伤正常文本", strip_bom('  {"a":1}  ') == '{"a":1}')
    payload_bom = _read_hook_payload('\ufeff{"session_id":"s_bom","prompt":"实验室安全考试"}')
    check("hook payload 带 BOM 仍解析成 dict",
          payload_bom.get("session_id") == "s_bom"
          and payload_bom.get("prompt") == "实验室安全考试", repr(payload_bom))

    p_bom = subprocess.run(
        [sys.executable, "-m", "ownmem.cli", "recall", "--hook", "claude", "--agent", "test"],
        input='\ufeff{"session_id":"s_bom_cli","prompt":"实验室安全考试"}',
        capture_output=True, text=True, encoding="utf-8",
        env=dict(os.environ, OWNMEM_HOME=str(TMP), PYTHONPATH=str(ROOT), PYTHONUTF8="1"),
        timeout=120,
    )
    try:
        obj_bom = json.loads(p_bom.stdout)
        ok_bom_cli = (p_bom.returncode == 0
                      and obj_bom["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit")
    except (json.JSONDecodeError, KeyError, TypeError):
        obj_bom, ok_bom_cli = {}, False
    check("recall 钩子吃 BOM payload 正常输出", ok_bom_cli,
          (p_bom.stdout or "")[:200] + "|" + (p_bom.stderr or "")[:200])

    p_mcp = subprocess.run(
        [sys.executable, "-m", "ownmem.mcp_server"],
        input=('\ufeff{"jsonrpc":"2.0","id":1,"method":"initialize","params":'
               '{"protocolVersion":"2024-11-05","capabilities":{},'
               '"clientInfo":{"name":"t","version":"1"}}}\n'),
        capture_output=True, text=True, encoding="utf-8",
        env=dict(os.environ, OWNMEM_HOME=str(TMP), PYTHONPATH=str(ROOT), PYTHONUTF8="1"),
        timeout=120,
    )
    check("MCP stdio 吃 BOM 首行有应答",
          '"result"' in (p_mcp.stdout or "") and "忽略非 JSON" not in (p_mcp.stderr or ""),
          ((p_mcp.stdout or "")[:200] + "|" + (p_mcp.stderr or "")[:200]))

    # ---- 12. retag：改项目归属要带审计，常驻规则默认不动（2026-11-23）----
    m_retag, _ = store.add("归属测试条目：需要被改到某个项目去",
                           agent="test", session_id=sid, skip_dedup=True)
    m_always, _ = store.add("归属测试常驻条目：一条总是必须在场的规则",
                            importance="always", agent="test", session_id=sid, skip_dedup=True)
    rc, out, _err = run_cli("retag", m_retag["id"], m_always["id"],
                            "--project", "测试项目", "--agent", "test")
    after_r = store.get(m_retag["id"])
    after_a = store.get(m_always["id"])
    n_audit = conn.execute(
        "SELECT COUNT(*) c FROM audit_log WHERE event='retag'"
    ).fetchone()["c"]
    check("retag 改了普通条目的归属",
          rc == 0 and (after_r.get("project") or "") == "测试项目", f"rc={rc} out={out}")
    check("retag 留了审计痕迹", n_audit >= 1, f"{n_audit} 条")
    check("retag 默认不动常驻规则（红线不被悄悄降级）",
          (after_a.get("project") or "") == "" and after_a.get("importance") == "always",
          f"project={after_a.get('project')!r}")
    rc, out, _err = run_cli("retag", m_retag["id"], "--global", "--agent", "test")
    check("retag --global 能退回全局",
          rc == 0 and (store.get(m_retag["id"]).get("project") or "") == "", out)
    rc, _out, err = run_cli("retag", m_retag["id"], "--agent", "test")
    check("retag 不给目标项目时拒绝执行（别把「没写」当成「退回全局」）",
          rc == 1 and ("--project" in err or "--global" in err), f"rc={rc} err={err}")

    # ---- 13. 改写「取代了旧条」的现行版本，不再被它自己取代的旧条挡回（2026-11-23）----
    body13 = "结论正文XYZ：甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉戌亥"
    m_old13, _ = store.add(body13, agent="test", session_id=sid, skip_dedup=True)
    m_new13, _ = store.add("现行版本：结论正文XYZ 已按最新口径更新", agent="test",
                           session_id=sid, skip_dedup=True)
    ok_link, link_msg = store.link_supersede(m_old13["id"], m_new13["id"])
    check("新条挂上了取代链（前置条件）",
          ok_link and (store.get(m_old13["id"]).get("superseded_by") or "") == m_new13["id"],
          link_msg)
    ok13, msg13 = store.update(m_new13["id"], content=body13)
    check("改写「取代了旧条」的那条不会再被旧条挡回",
          ok13, msg13)
    # 反向守护：闸门只对「自己取代的旧条」开口子，跟别人撞车仍要拦
    m_oth13, _ = store.add("完全另一件事的内容：xyzzy无关内容", agent="test",
                          session_id=sid, skip_dedup=True)
    ok13b, msg13b = store.update(m_oth13["id"], content=body13)
    check("跟无关条目撞车时仍然拒绝改写（别把闸门整体放松）",
          (not ok13b) and "高度相似" in msg13b, msg13b)

    # ---- 14. discard 留一笔「发生过丢弃」的账，但不记内容（2026-11-23）----
    #     起因：promote 有审计、discard 完全没有，discard 成了全库唯一不留账的
    #     写操作，「用户丢弃过什么」永远查不到，对不上「每一步都有账」。
    sid14 = sessions.new_session_id()
    sessions.set_mode(conn, sid14, "incognito")
    secret14 = "待丢弃的私密内容：这是一段不该进审计台的原文 abcdefghij"
    policy.guarded_write(conn, secret14, session_id=sid14, agent="test", kind="conclusion")
    st14 = policy.list_staged(conn, sid14)
    check("待定区里有待丢弃条目", bool(st14), str(len(st14)))
    if st14:
        sid_item = st14[0]["sid"]
        n_discard = policy.discard(conn, sid14, sids=[sid_item], agent="test")
        check("discard 确实删掉了", n_discard == 1, f"n={n_discard}")
        check("discard 后待定区为空", not policy.list_staged(conn, sid14))
        row = conn.execute(
            "SELECT detail FROM audit_log WHERE event='stage_discard' ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        check("discard 留了审计痕迹", row is not None, "audit_log 里没有 stage_discard")
        check("discard 的审计不记内容原文",
              row is not None and secret14 not in row["detail"]
              and "abcdefghij" not in row["detail"],
              row["detail"] if row else "")

    # ---- 15. 改写的审计必须带**旧内容**（2026-11-23）----
    #     起因：cmd_edit 的 detail 只记新内容（「改写内容｜<新内容>」），
    #     而 retag / supersede 都是「旧｜新」。改写是「新事实覆盖旧事实」，
    #     旧的那半句消失了才是最该留的一笔——只记新内容 = 回头查不到改前什么样。
    m15, _ = store.add("改写前的样子：这是要被覆盖掉的旧正文 abcdefghij",
                       agent="test", session_id=sid, skip_dedup=True)
    rc, out, _err = run_cli("edit", m15["id"], "改写后的样子：这是新正文 klmnopqrst")
    row15 = conn.execute(
        "SELECT detail FROM audit_log WHERE memory_id=? AND event='write' ORDER BY seq DESC LIMIT 1",
        (m15["id"],),
    ).fetchone()
    check("改写留痕里带旧内容",
          row15 is not None and "abcdefghij" in row15["detail"], row15["detail"] if row15 else "")
    check("改写留痕里同时带新内容",
          row15 is not None and "klmnopqrst" in row15["detail"], row15["detail"] if row15 else "")
    # 底层 API 同样要留账（它过去一个字都不记）
    m15b, _ = store.add("底层改写前的样子：旧正文 zyxwvutsrq",
                        agent="test", session_id=sid, skip_dedup=True)
    ok15b, msg15b = store.update(
        m15b["id"],
        content="另一条完全不同的命题：论据甲乙丙丁戊己庚，结论与上一条毫无重叠之处。",
        agent="test", session_id=sid,
    )
    check("底层 store.update 确实改写成功", ok15b, msg15b)
    row15b = conn.execute(
        "SELECT detail FROM audit_log WHERE memory_id=? AND event='write' ORDER BY seq DESC LIMIT 1",
        (m15b["id"],),
    ).fetchone()
    check("底层 store.update 也留账且带旧内容",
          row15b is not None and "zyxwvutsrq" in row15b["detail"]
          and "论据甲乙丙丁戊己庚" in row15b["detail"],
          row15b["detail"] if row15b else "（没有审计记录）")

    print(f"\n=== 结果：{len(PASS)} 通过，{len(FAIL)} 失败 ===")
    if FAIL:
        for f in FAIL:
            print("  失败项：" + f)
    print(f"（测试数据目录 {TMP}，可安全删除）")
    return 1 if FAIL else 0


def test_suite() -> None:
    import subprocess
    r = subprocess.run(
        [sys.executable, __file__],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    assert r.returncode == 0, (r.stdout + "\n" + r.stderr)[-2000:]


if __name__ == "__main__":
    raise SystemExit(main())
