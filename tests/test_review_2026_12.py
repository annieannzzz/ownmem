# -*- coding: utf-8 -*-
"""OwnMem 2026-12 代码审查的回归测试：锁住本轮修掉的 bug。

覆盖：
  1. add/update 的项目名归一（global/全局 == 全局）
  2. 满库恢复不会再把自己淘汰回回收站
  3. 踩坑复发记在取代链的链头，而不是已作废的旧条
  4. 容量淘汰不先丢取代链历史
  5. 嵌套事务用 SAVEPOINT：内层失败只回滚内层
  6. 更高 schema 版本的库拒绝打开，且不被降级写回
  7. link_supersede 的审计记录操作者
  8. MCP 读取事件让会话不再被判成「第一轮」
  9. 待定区里的坏数据不会让整页 500

跑法：python tests/test_review_2026_12.py
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ownmem.core import db  # noqa: E402
from ownmem.core import store as store_mod  # noqa: E402
from ownmem.core.store import MemoryStore  # noqa: E402
from ownmem.gateway import policy  # noqa: E402
from ownmem.gateway import recall as recall_mod  # noqa: E402

PASS, FAIL = [], []


def check(name: str, ok: bool, detail: str = "") -> None:
    if ok:
        PASS.append(name)
        print(f"OK   {name}")
    else:
        FAIL.append(f"{name}｜{detail}")
        print(f"FAIL {name}｜{detail}")


def main() -> int:
    PASS.clear()
    FAIL.clear()
    old_home = os.environ.get("OWNMEM_HOME")
    tmp = tempfile.mkdtemp(prefix="ownmem-review-")
    os.environ["OWNMEM_HOME"] = tmp
    try:
        return _run(tmp)
    finally:
        if old_home is None:
            os.environ.pop("OWNMEM_HOME", None)
        else:
            os.environ["OWNMEM_HOME"] = old_home


def _run(tmp: str) -> int:
    conn = db.connect()
    store = MemoryStore(conn)

    # ---- 1. 项目名归一 ----
    mem, _ = store.add("项目归一测试：global 应等于全局 abc", project="global")
    check("add(project=global) 归一为全局", mem is not None and mem["project"] == "",
          (mem or {}).get("project"))
    mem2, _ = store.add("另一段完全不同的内容：香蕉苹果梨 42 号实验")
    check("测试前置：第二条写入成功", mem2 is not None)
    if mem2:
        store.update(mem2["id"], project="全局")
        check("update(project=全局) 归一为全局", store.get(mem2["id"])["project"] == "")

    # ---- 2. 满库恢复不被自己再淘汰 ----
    # 容量用「当前条数 + 偏移」算，别用绝对值：库里还有前面测试写入的条目。
    original_cap = store_mod.MAX_MEMORIES
    target, _ = store.add("恢复目标：一条旧的低优先记忆 qqq", importance="low")
    store.delete(target["id"])
    base = conn.execute("SELECT COUNT(*) c FROM memories WHERE status='active'").fetchone()["c"]
    store_mod.MAX_MEMORIES = base + 3
    try:
        for i in range(3):
            store.add(f"占位条目 {i}：高优先内容 zzz{i}", importance="high")
        ok_restore, msg = store.restore(target["id"])
        restored = store.get(target["id"])
        check("满库恢复后条目仍是 active（不会被立刻再淘汰）",
              ok_restore and restored["status"] == "active", f"{msg} status={restored['status']}")
    finally:
        store_mod.MAX_MEMORIES = original_cap

    # ---- 3. 踩坑复发记在链头 ----
    old, _ = store.add("踩坑：某路径 A 会失败，原因若干 www", kind="pitfall")
    new, _ = store.add(
        "踩坑：某路径 A 会失败（v2 更新版，补充了更长的说明以免与旧条一模一样）"
        "，原因若干 www，并附上修法 yyy",
        kind="pitfall", skip_dedup=True,
    )
    store.link_supersede(old["id"], new["id"], agent="review-test")
    same, msg = store.add("踩坑：某路径 A 会失败，原因若干 www", kind="pitfall")
    old_row, new_row = store.get(old["id"]), store.get(new["id"])
    check("踩坑复发记在链头而不是已作废旧条",
          same is None and int(new_row["recurred"]) == 1 and int(old_row["recurred"]) == 0,
          f"old={old_row['recurred']} new={new_row['recurred']} msg={msg}")

    # ---- 4. 容量淘汰不先丢取代链历史 ----
    base = conn.execute("SELECT COUNT(*) c FROM memories WHERE status='active'").fetchone()["c"]
    store_mod.MAX_MEMORIES = base + 2
    try:
        hist, _ = store.add("历史条目 A：将被取代，内容唯一 aaa", importance="low")
        succ, _ = store.add("新版本 B：取代 A，内容唯一 bbb", importance="high")
        store.link_supersede(hist["id"], succ["id"], agent="review-test")
        store.add("新写入 C：迫使容量淘汰，内容唯一 ccc", importance="high")
        check("容量淘汰不先丢取代链历史", store.get(hist["id"])["status"] == "active",
              store.get(hist["id"])["status"])
    finally:
        store_mod.MAX_MEMORIES = original_cap

    # ---- 5. 嵌套事务 = SAVEPOINT ----
    with db.transaction(conn):
        db.set_setting(conn, "sp_outer", "1")
        try:
            with db.transaction(conn):
                db.set_setting(conn, "sp_inner", "1")
                raise RuntimeError("boom")
        except RuntimeError:
            pass
        db.set_setting(conn, "sp_after", "1")
    check("内层事务失败只回滚内层，外层照常提交",
          db.get_setting(conn, "sp_inner") == ""
          and db.get_setting(conn, "sp_outer") == "1"
          and db.get_setting(conn, "sp_after") == "1",
          f"inner={db.get_setting(conn, 'sp_inner')!r}")

    # ---- 6. 版本更高的库拒绝打开，也不降级 ----
    future = Path(tmp) / "future.db"
    raw = sqlite3.connect(str(future))
    raw.execute("PRAGMA user_version = 999")
    raw.close()
    raised = False
    try:
        db.connect(future)
    except RuntimeError:
        raised = True
    probe = sqlite3.connect(str(future))
    version = probe.execute("PRAGMA user_version").fetchone()[0]
    probe.close()
    check("更高版本的库拒绝打开且版本号不被写回", raised and version == 999, f"raised={raised} v={version}")

    # ---- 7. link 审计带操作者 ----
    row = conn.execute(
        "SELECT agent FROM audit_log WHERE event='supersede' ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    check("link_supersede 审计记录操作者", row is not None and row["agent"] == "review-test",
          row["agent"] if row else "no row")

    # ---- 8. MCP 读取事件让会话不再算第一轮 ----
    sid = "s_review_mcp"
    conn.execute(
        "INSERT INTO sessions(id,agent,mode,started_at,updated_at) VALUES(?,?,?,?,?)",
        (sid, "codex", "normal", "2026-12-09T00:00:00", "2026-12-09T00:00:00"),
    )
    first_before = recall_mod._is_first_turn(conn, sid)
    conn.execute(
        "INSERT INTO audit_log(ts,event,session_id,turn_id) VALUES('2026-12-09T01:00:00','mcp_read',?,'t1')",
        (sid,),
    )
    check("MCP 读取后不再算第一轮",
          first_before and not recall_mod._is_first_turn(conn, sid))

    # ---- 9. 待定区坏数据不炸 ----
    db.set_setting(conn, "staged:s_bad", '{"not": "a list"}')
    db.set_setting(conn, "staged:s_bad2",
                   '[{"sid":"p_1","content":"ok"}, "junk", {"no":"sid"}]')
    items = policy.list_all_staged(conn)
    check("坏待定区数据被过滤而不是让整页 500",
          len(items) == 1 and items[0]["sid"] == "p_1", str(items))

    conn.close()
    print(f"\n=== 结果：{len(PASS)} 通过，{len(FAIL)} 失败 ===")
    return 1 if FAIL else 0


def test_review_2026_12() -> None:
    assert main() == 0


if __name__ == "__main__":
    raise SystemExit(main())
