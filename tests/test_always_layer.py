# -*- coding: utf-8 -*-
"""常驻层（importance='always'）端到端测试。

起因是一次真实事故：重要度在 rank() 里被当作 BM25 分数的**乘数**
（`total = s * importance * ...`），而在此之前有 `if s <= 0: continue`。
结果是——用户聊「这个基金能买吗」时，「电脑维护红线」因为词面零重叠被直接
过滤掉，标 critical 也救不回来，因为 1.6 × 0 依然是 0。

常驻层要解决的是「可见性」，不是「排名」：
    always 档 = 每次会话都必须在场的规则（红线 / 口径 / 身份）
    其余档位 = 与当前话题相关的线索，仍按 BM25 竞争

本文件锁住这个语义不被后续改动悄悄破坏。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP = tempfile.mkdtemp(prefix="ownmem-always-")
os.environ["OWNMEM_HOME"] = TMP

from ownmem.core import db, sessions  # noqa: E402
from ownmem.core.search import ALWAYS_PIN_SCORE  # noqa: E402
from ownmem.core.store import PREVIEW_LEN, MemoryStore  # noqa: E402
from ownmem.gateway import recall  # noqa: E402
from ownmem.gateway.recall import ALWAYS_HEADER, RELATED_HEADER  # noqa: E402

PASS, FAIL = [], []


def check(name: str, cond: bool, extra: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    mark = "OK" if cond else "FAIL"
    print(f"{mark} {name}" + (f"  → {extra}" if extra and not cond else ""))


# 五句真实口吻的提问，全部**不出现**红线里的任何关键词（这是测试的关键）
QUERIES = [
    "帮我看看这段代码为什么报错",
    "给我推荐个周末能去的地方",
    "我导让我下周交个东西，怎么安排",
    "这个基金现在能买吗",
    "帮我写个短视频标题",
]

PINNED = [
    # 刻意保持「超过 PREVIEW_LEN(200)」的长度：真实规则常常就是这样，
    # 且恰恰是最容易被截掉的尾巴上挂着最该执行的那半句。
    ("生产变更红线：上线前必须在预发环境跑完回归，数据库变更一律先备份再执行——"
     "schema 迁移 / 索引重建 / 批量刷数，不备份不动手。原话「一次误操作要花十倍时间补回来」。"
     "回滚方案要在变更前写好并演练一次，不允许「出问题再看」；变更窗口之外禁止任何人直接改生产配置；"
     "涉及资金和客户数据的改动必须双人复核。平台机制坑：某些面板里的「删除」只是逻辑标记，"
     "磁盘空间不会立刻释放，要配套执行清理任务才真正生效。"
     "⚠️ 最后这条最容易被截掉：单批次处理超过 50 张表会触发人工确认，不能靠拆小批次绕过。"),
    "数据合规红线：不得把生产环境的客户数据复制到本地或测试库；需要样例数据时一律现造合成稿，"
    "并显式标注「演示数据为合成」，绝不能夹真实记录，否则等于虚假披露。",
    "报表口径：金额一律按含税净额统计，不认未税金额记号——严格按财务制度里「以结算单为准」的定义作答。",
    "协作方式：方向选择必须先评审（路线取舍、要不要加预算）；方案定了之后实现细节自行决定并一次做完。",
]


def main() -> int:
    conn = db.connect()
    sid = sessions.new_session_id()
    sessions.set_mode(conn, sid, "normal")
    store = MemoryStore(conn)

    print(f"\n=== OwnMem 常驻层测试（数据目录 {TMP}）===\n")

    # 1. always 档可写入
    for content in PINNED:
        mem, msg = store.add(content, importance="always", agent="test", session_id=sid)
        check("常驻记忆写入成功", mem is not None, msg)

    # 2. 话题记忆：用来验证两段之间没有互相挤占
    topic_mem, _ = store.add(
        "团队在推进季度复盘文档，方向是交付流程盘点",
        importance="normal", agent="test", session_id=sid,
    )
    check("话题记忆写入成功", topic_mem is not None)

    # 一条与第 4 节测试 query 真正相关的话题记忆（否则相关段本就该为空，
    # 那验证的就不是「两段共存」而是「相关段缺席」了）
    xhs_mem, _ = store.add(
        "短视频标题偏好「问题—解法」结构，纯合成的演示语料，不含任何真实账号指标",
        importance="high", agent="test", session_id=sid,
    )
    check("短视频话题记忆写入成功", xhs_mem is not None)

    # 再塞一条会触发付费/预算话题的记忆，覆盖另一种常驻红线场景
    store.add(
        "他对预算敏感，付费服务须先提醒成本；优先免费或本地方案",
        importance="normal", agent="test", session_id=sid,
    )

    check("pinned() 能取到全部常驻记忆", len(store.pinned()) == len(PINNED),
          f"pinned={len(store.pinned())}")

    # 3. 核心命题：任何话题下，常驻规则都必须在场
    print("\n--- 逐 query 验证常驻规则在场率 ---")
    all_in = True
    for q in QUERIES:
        res = recall.recall_context(conn, q, session_id=sid, agent="test")
        ctx = res["context"]
        missing = [p[:12] for p in PINNED if p[:12] not in ctx]
        if missing:
            all_in = False
        check(f"常驻规则全在场：{q}", not missing, f"缺 {missing}")
    check("任意话题下常驻规则 100% 在场", all_in)

    # 4. 两个区段必须分开标注，否则模型会一律当作背景资料
    res = recall.recall_context(conn, "帮我写个短视频标题", session_id=sid, agent="test")
    check("上下文含常驻段标题", ALWAYS_HEADER in res["context"])
    check("上下文含相关段标题", RELATED_HEADER in res["context"])
    check("常驻段排在相关段之前",
          ALWAYS_HEADER in res["context"] and RELATED_HEADER in res["context"]
          and res["context"].index(ALWAYS_HEADER) < res["context"].index(RELATED_HEADER))

    parts_by_header = res["context"].split(RELATED_HEADER)
    always_part = parts_by_header[0]
    related_part = parts_by_header[1] if len(parts_by_header) > 1 else ""
    check("常驻记忆未污染相关段",
          all(p[:12] not in related_part for p in PINNED if p[:12] in always_part))

    # 6. 话题记忆不会因为常驻层存在而消失
    check("相关记忆仍能进入相关段", "短视频标题偏好" in related_part, related_part[:160])

    # 7. 预算仍受控，不会把上下文撑爆
    check("总注入不超预算上限",
          len(res["context"]) <= recall.DEFAULT_ALWAYS_BUDGET + recall.DEFAULT_CHAR_BUDGET + 400,
          f"ctx={len(res['context'])}")

    # 8. 隐身/白纸模式优先于常驻层——用户的隐私开关必须压过一切
    sessions.set_mode(conn, sid, "blank")
    res_blank = recall.recall_context(conn, PINNED[0], session_id=sid, agent="test")
    check("白纸模式下常驻层同样被拦截", res_blank["blocked"] and res_blank["context"] == "",
          json.dumps(res_blank, ensure_ascii=False)[:160])
    sessions.set_mode(conn, sid, "normal")

    # 9. 容量沉降不能动常驻记忆（且超限沉降进冷归档 archived，不再进回收站）
    always_ids = {m["id"] for m in store.pinned()}
    from ownmem.core import store as store_mod
    old_cap = store_mod.MAX_MEMORIES
    base_live = conn.execute(
        "SELECT COUNT(*) c FROM memories WHERE status='active' AND superseded_by=''"
    ).fetchone()["c"]
    store_mod.MAX_MEMORIES = base_live + 15
    try:
        for filler in range(25):
            store.add(f"填充记忆第 {filler} 号，用于把容量顶到上限触发冷沉降路径",
                      importance="low", agent="test", session_id=sid, skip_dedup=True)
    finally:
        store_mod.MAX_MEMORIES = old_cap
    check("确实触发了容量冷沉降路径",
          conn.execute("SELECT COUNT(*) c FROM memories WHERE status='archived'").fetchone()["c"] > 0)
    still_pin = {m["id"] for m in store.pinned()}
    check("容量沉降后常驻记忆一条未丢", always_ids <= still_pin,
          f"丢 {always_ids - still_pin}")

    # 10. always 档在 rank() 里确实拿到置顶分
    hits = store.search("完全不相干的查询词阿克琉斯之踵", limit=20, count_hits=False)
    pinned_scores = [s for m, s in hits if m["importance"] == "always"]
    check("常驻记忆检索即置顶", bool(pinned_scores) and min(pinned_scores) >= ALWAYS_PIN_SCORE,
          f"scores={pinned_scores[:3]}")

    # 11. 常驻规则必须**完整**渲染，不接受 PREVIEW_LEN 截断
    #     截断会把红线最要命的后半句切掉（例如「单批次超过 50 张表会触发人工确认」），
    #     那等于没注入。
    long_pins = [p for p in PINNED if len(p) > PREVIEW_LEN]
    check("存在长于 PREVIEW_LEN 的常驻记忆用于校验截断", bool(long_pins))
    res_full = recall.recall_context(conn, "随便聊点别的", session_id=sid, agent="test")
    always_seg = res_full["context"].split(RELATED_HEADER)[0]
    cut = [p for p in long_pins if p not in always_seg]
    check("常驻规则完整渲染未被截断", not cut, f"被截断 {len(cut)} 条")
    check("常驻段不含预览省略号", "…（共" not in always_seg, always_seg[-120:])

    # 12. 脏时间戳不得让整次召回崩溃
    #     直接 SQL 写入不带时区的时间（第三方通道/早期数据就是这样），
    #     naive 与 aware 相减曾抛 TypeError，导致**所有记忆都注入不了**。
    conn.execute(
        "INSERT INTO memories(id,content,importance,tags,source,agent,session_id,"
        "created_at,updated_at,hits,status) VALUES(?,?,'high','[]','probe','probe','',"
        "'2026-10-30 12:00:00','',0,'active')",
        ("naive_ts_test", "这条记忆的时间戳故意不带时区，用来验证召回不会整体崩溃"),
    )
    conn.commit()
    ok = True
    err = ""
    try:
        r2 = recall.recall_context(conn, "帮我查一下上次那条不带时区的测试记忆",
                                   session_id=sid, agent="test")
        ok = r2["hits"] >= 1
    except Exception as exc:  # noqa: BLE001
        ok, err = False, f"{type(exc).__name__}: {exc}"
    check("naive 时间戳不拖垮召回", ok, err)

    # 13. 场景门命中多条时，**无条件红线必须留在常驻段**（2026-11-23 修）
    #     起因：常驻段原来用 `break` 截断预算，循环直接终止 → 排在后面的常驻条目
    #     连场景门都没检查就漏进「相关记忆」段，被套上「仅供参考」= 红线被降级。
    #     实测：场景门命中 3 条时 always_budget(2800) 被撑满，
    #     沉淀纪律与记忆统一宪法双双掉进相关段。
    RED_A = "无条件红线甲：系统相关一律不碰，不删不改不移，这是硬要求。"
    RED_B = "无条件红线乙：涉及账号凭据一律不碰，任何需要登录的方案全部否决。"
    GATE_H = "场景规则高数：判分口径是趋于无穷一律判「不存在」，不认无穷大记号。"
    GATE_P = "场景规则物理：实验报告用滨医七段式，误差用平均绝对误差加相对误差。"
    for c in (RED_A, RED_B):
        store.add(c, importance="always", agent="test", session_id=sid)
    g_h, _ = store.add(GATE_H, importance="always", agent="test", session_id=sid,
                       tags="when:高数|作业")
    g_p, _ = store.add(GATE_P, importance="always", agent="test", session_id=sid,
                       tags="when:物理|实验")

    def _split(ctx: str) -> tuple[str, str]:
        parts = ctx.split(RELATED_HEADER)
        return parts[0], (parts[1] if len(parts) > 1 else "")

    res_gate = recall.recall_context(conn, "高数作业和物理实验一起看", session_id=sid, agent="test")
    a_part, r_part = _split(res_gate["context"])
    check("场景门命中时无条件红线仍在常驻段",
          RED_A in a_part and RED_B in a_part, a_part[-160:])
    check("命中的场景规则进入常驻段",
          GATE_H in a_part and GATE_P in a_part, a_part[-200:])

    res_nog = recall.recall_context(conn, "今天天气不错", session_id=sid, agent="test")
    a2, r2 = _split(res_nog["context"])
    check("场景门未命中：规则不在常驻段", GATE_H not in a2 and GATE_P not in a2)
    check("场景门未命中：规则也不许降级进相关段",
          GATE_H not in r2 and GATE_P not in r2, r2[:160])

    # 场景额度不够时装不下的是「场景规则」，不是红线：装不下就本轮不存在，
    # 绝不降级成「仅供参考」；无条件红线照旧在场。
    old_budget = db.get_setting(conn, "always_budget")
    db.set_setting(conn, "always_budget", "1")
    res_tight = recall.recall_context(conn, "高数作业和物理实验一起看", session_id=sid, agent="test")
    a3, r3 = _split(res_tight["context"])
    check("场景额度用尽：场景规则被丢弃而不是降级",
          GATE_H not in a3 and GATE_H not in r3 and GATE_P not in a3 and GATE_P not in r3,
          f"a3={a3[-120:]} r3={r3[:120]}")
    check("场景额度用尽：无条件红线照旧在场",
          RED_A in a3 and RED_B in a3, a3[-160:])
    if old_budget:
        db.set_setting(conn, "always_budget", old_budget)
    else:
        conn.execute("DELETE FROM settings WHERE key='always_budget'")
        conn.commit()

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
