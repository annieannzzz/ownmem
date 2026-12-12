# -*- coding: utf-8 -*-
"""存量重复体检与判重候选修复的回归测试（临时数据目录，不污染真实记忆）。

覆盖：
  1. dedup.scan 的预计算分词方案与 text.similarity 数值逐位一致
  2. 判重候选必须包含「已被取代」的旧条（2026-11-15 实测漏判修复）
  3. 规模 > DEDUP_SCAN_LIMIT 时，改写过的旧结论仍能拦下新写入
  4. scan 能找出重复对、正确标注取代链、只报告不写库
  5. topic_report 能识别同一件事的多轮修订
  6. ownmem link 挂链后，配对自动从「真冗余」变成「已挂取代链」
  7. 多跳取代链上不相邻的两点也算「已挂链」（2026-11-23 实测假警报修复）
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP = tempfile.mkdtemp(prefix="ownmem-dedup-test-")
os.environ["OWNMEM_HOME"] = TMP

from ownmem.core import db, dedup  # noqa: E402
from ownmem.core.store import MemoryStore  # noqa: E402
from ownmem.core.text import similarity  # noqa: E402

PASS, FAIL = [], []


def check(name: str, cond: bool, extra: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"{'OK' if cond else 'FAIL'} {name}" + (f"  → {extra}" if extra and not cond else ""))


def main() -> int:
    conn = db.connect()
    store = MemoryStore(conn)
    print(f"\n=== 判重 / 存量重复体检回归（数据目录 {TMP}）===\n")

    # 背景语料：把库撑过 DEDUP_SCAN_LIMIT(60)，强制 find_duplicate 走 BM25 候选路径。
    # 用 skip_dedup 是为了让这些互不相同的语料不受彼此干扰。
    for i in range(70):
        store.add(
            f"独立背景语料编号 {i}：关于第 {i} 号实验装置的标定流程与读数记录，"
            f"涉及温度补偿系数 {i * 7}、采样间隔与仪器编号 {i * 13}，与其余条目无关。",
            importance="normal", agent="probe", skip_dedup=True,
        )

    old_text = (
        "项目部署必须走灰度发布，先放百分之五流量观察两小时再全量，"
        "回滚脚本要提前备好并在预发环境演练一次。"
    )
    rewritten = (
        "项目部署必须走灰度发布，先放 5% 流量观察两小时再全量，"
        "回滚脚本要提前备好，并且要在预发环境演练一次。"
    )
    unrelated = "团队每周三下午开例会，会议纪要当天发到群里，缺席的人要提前请假。"

    old, _ = store.add(old_text, importance="high", agent="probe", skip_dedup=True)
    new, _ = store.add(unrelated, importance="high", agent="probe", skip_dedup=True)
    check("背景语料 + 两条测试记忆写入成功", old is not None and new is not None)

    # 2. 修复前的失败场景：旧条被取代后，rank 默认把它从候选里排除。
    ok, msg = store.link_supersede(old["id"], new["id"])
    check("测试前置：旧条已挂取代链", ok, msg)

    dup, sim = store.find_duplicate(rewritten)
    check(
        "判重候选包含已被取代的旧条（修复点）",
        dup is not None and dup["id"] == old["id"] and sim >= 0.6,
        f"best={dup['id'] if dup else None}, sim={sim:.3f}",
    )

    # 3. 真到写入时也要拦得住，而不只是 find_duplicate 能查到。
    before = store.count_active()
    blocked, why = store.add(rewritten, importance="high", agent="probe")
    check("改写过的旧结论被写入闸门拦下", blocked is None and "高度相似" in why, why)
    check("被拦下后没有新增条目", store.count_active() == before)

    # 4. 体检：两条相似但无关的语料（绕过闸门造出来），scan 必须找得到。
    x, _ = store.add(
        "甲方案的结算口径是每月最后一天按净额对账，遇节假日顺延到下一个工作日。",
        importance="high", agent="probe", skip_dedup=True,
    )
    y, _ = store.add(
        "甲方案的结算口径是每月最后一天按净额对账，遇节假日则顺延到下一个工作日。",
        importance="high", agent="probe", skip_dedup=True,
    )
    count_before = store.count_active()
    rep = dedup.scan(conn, low=0.6)
    hit = [p for p in rep["pairs"] if {p["a"]["id"], p["b"]["id"]} == {x["id"], y["id"]}]
    check("scan 找出人为制造的重复对", len(hit) == 1, str(len(hit)))
    check("scan 纯读，不改变库里条数", store.count_active() == count_before)
    check("数值与原 similarity 逐位一致",
          all(abs(p["sim"] - similarity(p["a"]["content"], p["b"]["content"])) < 1e-4
              for p in rep["pairs"]))
    check("预计算方案耗时可接受（<2s）", rep["elapsed"] < 2.0, f"{rep['elapsed']}s")

    # 5. 挂链前后，linked 标注与 --unlinked 过滤都要对。
    if hit:
        check("未挂链时标为真冗余", hit[0]["linked"] is False)
        ok2, _ = store.link_supersede(x["id"], y["id"])
        rep2 = dedup.scan(conn, low=0.6)
        hit2 = [p for p in rep2["pairs"]
                if {p["a"]["id"], p["b"]["id"]} == {x["id"], y["id"]}]
        check("link 后自动标成已挂取代链", ok2 and hit2 and hit2[0]["linked"] is True)
        rep3 = dedup.scan(conn, low=0.6, include_unlinked_only=True)
        check("--unlinked 过滤掉已挂链的配对",
              all({p["a"]["id"], p["b"]["id"]} != {x["id"], y["id"]}
                  for p in rep3["pairs"]))

    # 6. 语义级冗余：同一件事的多轮修订，字面差别很大也能聚到一起。
    for tail in ("第一次修正", "第二次修正", "最终版"):
        store.add(
            f"【甲方案·{tail}】结算日报的字段顺序和导出格式又调了一遍，"
            "评审意见是金额列要放在最前面。",
            importance="high", agent="probe", skip_dedup=True,
        )
    topics = dedup.topic_report(store.all_active())
    check("topic_report 聚出同主题多轮修订",
          any(g["topic"] == "甲方案" and g["count"] >= 3 for g in topics["topics"]),
          str([(g["topic"], g["count"]) for g in topics["topics"]]))

    # 7. 多跳链（2026-11-23 实测修复点）：v1 与 v3 之间隔着 v2，不直接相连，
    #    但同在一条取代链上。只看直接指针会把它们误报成「★ 无关联·真冗余」，
    #    照着建议去 link 又会被「旧条不能再被取代一次」挡回来——假警报。
    c1, _ = store.add("【乙方案·第一轮】结算口径改成按净额对账，节假日顺延到下一个工作日。",
                      importance="high", agent="probe", skip_dedup=True)
    c2, _ = store.add("【乙方案·第二轮】结算口径改成按净额对账，节假日顺延到下一个工作日。",
                      importance="high", agent="probe", skip_dedup=True)
    c3, _ = store.add("【乙方案·第三轮】结算口径改成按净额对账，节假日顺延到下一个工作日。",
                      importance="high", agent="probe", skip_dedup=True)
    store.link_supersede(c1["id"], c2["id"])
    store.link_supersede(c2["id"], c3["id"])
    rep4 = dedup.scan(conn, low=0.6)
    hit13 = [p for p in rep4["pairs"]
             if {p["a"]["id"], p["b"]["id"]} == {c1["id"], c3["id"]}]
    check("多跳链两端的配对被认成已挂链（修复点）",
          bool(hit13) and hit13[0]["linked"] is True, str(hit13[:1]))
    rep5 = dedup.scan(conn, low=0.6, include_unlinked_only=True)
    check("多跳链两端不再出现在 --unlinked 清单里",
          all({p["a"]["id"], p["b"]["id"]} != {c1["id"], c3["id"]}
              for p in rep5["pairs"]))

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
