"""Synthetic recall regression set. Run with python tests/test_recall_benchmark.py."""

from contextlib import closing
from tempfile import TemporaryDirectory
from time import perf_counter

from ownmem.core import db, sessions
from ownmem.core.store import MemoryStore
from ownmem.gateway.recall import recall_context


def main() -> None:
    from pathlib import Path

    with TemporaryDirectory() as directory, closing(db.connect(Path(directory) / "bench.db")) as conn:
        store = MemoryStore(conn)

        def add(text, **kwargs):
            memory, message = store.add(text, skip_dedup=True, **kwargs)
            assert memory, message
            return memory["id"]

        alpha, beta = "fixture-alpha", "fixture-beta"
        sessions.set_project(conn, "a", alpha)
        sessions.set_project(conn, "b", beta)
        sessions.set_project(conn, "blank", alpha)
        sessions.set_mode(conn, "blank", "blank")
        sessions.set_project(conn, "blind", alpha)
        sessions.set_view(conn, "blind", "blind-review")
        deploy = add("服务迁移后使用蓝绿发布。", project=alpha, tags="alias:双环境切换|blue green deploy")
        rollback = add("演练失败后立刻恢复旧版。", project=alpha, kind="pitfall", tags="alias:联调挂了如何回退")
        review = add("审批通过后才能合并代码。", project=alpha)
        rotate = add("Secrets are rotated monthly.", project=alpha, tags="alias:credential renewal cadence")
        old = add("晨星发布窗口调整为周二。", project=alpha)
        current = add("晨星发布窗口调整为周四。", project=alpha)
        assert store.link_supersede(old, current)[0]
        other = add("服务迁移后执行紫色影子发布。", project=beta)
        cases = [
            ("精确中文", "a", "服务迁移后怎么做蓝绿发布", {deploy}),
            ("中文改写", "a", "上线如何做双环境切换", {deploy}),
            ("中文同义", "a", "联调挂了如何回退", {rollback}),
            ("中英混问", "a", "如何做 blue green deploy", {deploy}),
            ("原词", "a", "合并代码要审批吗", {review}),
            ("英文改写", "a", "credential renewal cadence", {rotate}),
            ("知识更新", "a", "晨星发布窗口", {current}),
            ("跨项目同名", "b", "服务迁移后发布", {other}),
            ("无答案", "a", "海豚雷达波长", set()),
            ("术语边界", "a", "myblue green deployable", set()),
            ("白纸", "blank", "服务迁移后怎么做蓝绿发布", set()),
            ("盲审", "blind", "联调挂了如何回退", {rollback}),
        ]

        def run(aliases):
            stats = {"positive": 0, "hits": 0, "wrong": 0, "chars": 0, "ms": []}
            misses = []
            for name, sid, prompt, expected in cases:
                start = perf_counter()
                result = recall_context(conn, prompt, session_id=sid, limit=1, log=False, use_aliases=aliases)
                stats["ms"].append((perf_counter() - start) * 1000)
                observed = set(result["memories"])
                stats["positive"] += bool(expected)
                stats["hits"] += bool(expected & observed)
                stats["wrong"] += bool(observed - expected)
                stats["chars"] += len(result["context"])
                if observed != expected:
                    misses.append(name)
            return stats, misses

        for aliases, label in ((False, "BM25"), (True, "BM25 + 手填别名")):
            stats, misses = run(aliases)
            print(f"{label} | 预算后命中 {stats['hits']}/{stats['positive']} · 错误注入 {stats['wrong']}/{len(cases)}"
                  f" · 平均 {(stats['chars']/len(cases)):.0f} 字 · 最大延迟 {max(stats['ms']):.1f} ms · 偏差 {misses}")
            # 只查漏召回不够：召回变差成「乱塞无关记忆」时 misses 可能为空。
            assert stats["wrong"] == 0, f"注入了不该出现的记忆：{stats['wrong']} 次"
            if aliases:
                assert not misses, misses


if __name__ == "__main__":
    main()
