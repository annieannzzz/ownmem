# -*- coding: utf-8 -*-
"""存量重复体检：把「已经写进去的、长得差不多的记忆」摆到一张桌上。

与 find_duplicate 的分工
-----------------------
- `store.find_duplicate` 是**写入闸门**：只问「这条新的能不能进」，靠 BM25
  收敛候选求快，管的是入口。
- `dedup.scan` 是**离线体检**：全库两两配对、求全不漏，只在人主动跑
  `ownmem duplicates` / `doctor` 时执行，管的是历史欠账。

为什么必须单独做这一层：写入判重只在「写入那一瞬间」生效。绕过闸门的历史
数据（批量导入、直接改库、旧版本留下的平行条目），以及结论被推翻却没挂
取代链的情况，都不会被写入闸门追溯。判重再准，也管不了已经躺在库里的东西，
更管不了两条并存了三个月、谁都不记得当初为什么写第二遍的情况。

性能：text.similarity() 每次都重新分词，203 条两两扫要 9.15 秒；这里把每条
的 bigram / 显著性 token 集合预计算一次，之后只对集合做交集，实测 0.18 秒，
数值与原 similarity 逐位一致（回归见 tests/test_dedup.py）。快是必要的——
慢到要等十秒的体检，人就不会跑第二次。

立场：**只报告，不自动改**。「这两条像不像」算法能算，「该留哪条」只有人能定。
取代链刻意不删旧条，报告也刻意不替人合并。
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
import time
from collections import defaultdict

from .store import MemoryStore
from .text import bigrams, dice_coef, has_negation, overlap_ratio, polarity_factor, sig_tokens

# 判重阈值与写入闸门保持同一个数：体检报出来的「疑似重复」，
# 应该是「现在再写一遍会被拦下」的那些，否则两个口径会互相打架。
LOW_SIM = 0.6

# 预览长度，与 store.PREVIEW_LEN 一致（不 import 那个常量，避免语义耦合）
PREVIEW_LEN = 200

_TOPIC_RE = re.compile(r"^[【\[]([^】\]]{2,40})[】\]]")
# 标题里的「·2026-11-14」「｜最终版」「（第二次修正）」这类尾巴要剥掉，
# 否则同一件事的每一版都会被当成一个新主题，聚集就失去意义。
_TAIL_RE = re.compile(r"[·｜|\-—(（].*$")


def _topic_key(content: str) -> str:
    m = _TOPIC_RE.match(content or "")
    if not m:
        return ""
    key = _TAIL_RE.sub("", m.group(1)).strip()
    return key[:24]


def _reaches(start_id: str, target_id: str, by_id: dict, max_depth: int = 64) -> bool:
    """从 start_id 沿取代链（旧条 → 新条，走 superseded_by）能不能走到 target_id。"""
    cur = start_id
    seen: set[str] = set()
    for _ in range(max_depth):
        if not cur or cur in seen:
            return False
        seen.add(cur)
        m = by_id.get(cur)
        if not m:
            return False
        nxt = (m.get("superseded_by") or "").strip()
        if not nxt:
            return False
        if nxt == target_id:
            return True
        cur = nxt
    return False


def _linked(a: dict, b: dict, by_id: dict | None = None) -> bool:
    """两条之间是否已挂取代链（任一方向，含多跳链）。

    必须顺着链走，不能只看直接指针：一条多跳链（v1→v2→v3）里，v1 和 v3
    并不直接相连，但它们确实在同一条链上。只看直接指针会把它们误报成
    「★ 无关联·真冗余」——照着建议去 ownmem link，又会被「被取代过的旧条
    不能被取代一次」挡回来，最后只剩一条假警报让人白忙一场。
    """
    if bool(
        (a.get("superseded_by") == b["id"])
        or (b.get("superseded_by") == a["id"])
        or (a.get("supersedes") == b["id"])
        or (b.get("supersedes") == a["id"])
    ):
        return True
    if not by_id:
        return False
    return _reaches(a["id"], b["id"], by_id) or _reaches(b["id"], a["id"], by_id)


def _advice(sim: float, linked: bool, older: dict, newer: dict) -> str:
    if linked:
        return "已挂取代链：召回侧会自动过滤旧条，属于设计内的证据保留，无需处理。"
    if sim >= 0.90:
        return (
            f"几乎同一条：后者 {newer['id']} 已把前者 {older['id']} 整段覆盖。"
            f"建议 ownmem link {older['id']} {newer['id']} 挂链（不删数据、可追溯）；"
            f"若只是想修正措辞，用 ownmem edit {older['id']} 就地改写。"
        )
    if sim >= 0.75:
        return (
            f"高度重叠：先确认 {newer['id']} 是否已覆盖 {older['id']} 的结论；"
            f"是则 ownmem link {older['id']} {newer['id']}，"
            f"若两条讲的是同一件事的不同侧面，保留即可。"
        )
    return "同主题相近：人工看一眼，多半是同一件事的不同阶段；确有取代关系再挂链。"


def scan(
    conn: sqlite3.Connection,
    *,
    low: float = LOW_SIM,
    since: str = "",
    project: str = "",
    include_unlinked_only: bool = False,
    visible: Callable[[dict], bool] | None = None,
) -> dict:
    """扫全库，返回相似度 >= low 的可疑配对。纯读，不改任何数据。

    since: 只看该日期（含）之后写入的条目，例如 "2026-11-01"。
    project: 只看该项目 + 全局记忆；空 = 不限项目。
    include_unlinked_only: 为 True 时过滤掉已挂取代链的配对（doctor 用）。
    """
    t0 = time.time()
    all_items = MemoryStore(conn).all_active()
    # 取代链的多跳判重必须基于全库：若中间节点因 since/project 被滤掉，
    # 链两端会误判成断链（假冗余）。
    if visible is not None:
        all_items = [m for m in all_items if visible(m)]
    by_id = {m["id"]: m for m in all_items}
    items = all_items
    if since:
        items = [m for m in items if (m.get("created_at") or "")[:10] >= since]
    if project:
        items = [m for m in items if (m.get("project") or "") in (project, "")]

    # 预计算一次分词与极性，之后 20k 次配对只是集合交集，与 text.similarity 逐位一致。
    big = [bigrams(m.get("content", "")) for m in items]
    sig = [sig_tokens(m.get("content", "")) for m in items]
    neg = [has_negation(m.get("content", "")) for m in items]

    pairs: list[dict] = []
    n = len(items)
    for i in range(n):
        for j in range(i + 1, n):
            a, b = items[i], items[j]
            if a["category"] != b["category"]:
                continue
            r = overlap_ratio(big[i], big[j])
            d = dice_coef(sig[i], sig[j])
            s = max(r, d) * polarity_factor(neg[i], neg[j])
            if s < low:
                continue
            linked = _linked(a, b, by_id)
            if include_unlinked_only and linked:
                continue
            # 时间靠后的当「新条」；同一天则按 id 稳定排序，别让输出抖动。
            older, newer = (a, b) if (a.get("created_at") or "", a["id"]) <= (
                b.get("created_at") or "", b["id"]
            ) else (b, a)
            pairs.append({
                "sim": round(s, 4),
                "a": a,
                "b": b,
                "older": older,
                "newer": newer,
                "linked": linked,
                "advice": _advice(s, linked, older, newer),
            })
    pairs.sort(key=lambda p: -p["sim"])

    # 并查集：把互相相似的条目连成「重复簇」，一簇一起裁决比逐对看省事。
    parent = list(range(n))
    index = {m["id"]: i for i, m in enumerate(items)}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x: int, y: int) -> None:
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[max(rx, ry)] = min(rx, ry)

    touched: set[int] = set()
    for p in pairs:
        ia, ib = index[p["a"]["id"]], index[p["b"]["id"]]
        union(ia, ib)
        touched.update((ia, ib))
    clusters: dict[int, list[dict]] = defaultdict(list)
    for i in sorted(touched):
        clusters[find(i)].append(items[i])
    cluster_list = sorted(
        [v for v in clusters.values() if len(v) > 1],
        key=lambda c: -len(c),
    )

    return {
        "scanned": n,
        "candidate_pairs": n * (n - 1) // 2,
        "pairs": pairs,
        "clusters": cluster_list,
        "unlinked": sum(1 for p in pairs if not p["linked"]),
        "low": low,
        "since": since,
        "elapsed": round(time.time() - t0, 3),
    }


def topic_report(items: list[dict]) -> dict:
    """语义级冗余的粗看：同主题聚了多少条、哪天一口气写了很多条、超长条目。

    字面相似度抓不到「同一件事的第 1/2/3 次最终版」——它们措辞差别很大，
    但主题一致、日期扎堆。这里只做可查，不替人压缩（压缩要读全文，判断权在人）。
    """
    groups: dict[str, list[dict]] = defaultdict(list)
    for m in items:
        key = _topic_key(m.get("content", ""))
        if key:
            groups[key].append(m)
    topic_groups = sorted(
        [
            {"topic": k, "items": v, "count": len(v),
             "days": len({(x.get("created_at") or "")[:10] for x in v})}
            for k, v in groups.items() if len(v) >= 2
        ],
        key=lambda g: (-g["count"], -g["days"]),
    )

    by_day: dict[str, int] = defaultdict(int)
    for m in items:
        d = (m.get("created_at") or "")[:10]
        if d:
            by_day[d] += 1
    bursts = sorted(
        [{"day": d, "count": c} for d, c in by_day.items() if c >= 5],
        key=lambda x: x["day"],
    )

    longies = sorted(
        [
            {"id": m["id"], "chars": len(m.get("content", "")),
             "importance": m.get("importance", "normal"),
             "preview": m.get("content", "")[:48]}
            for m in items if len(m.get("content", "")) > PREVIEW_LEN
        ],
        key=lambda x: -x["chars"],
    )
    return {"topics": topic_groups, "bursts": bursts,
            "long_items": longies, "total_chars": sum(len(m.get("content", "")) for m in items)}


def render(rep: dict, *, full: bool = False) -> str:
    low = rep["low"]
    lines = [
        f"存量重复体检：扫了 {rep['scanned']} 条活跃记忆、{rep['candidate_pairs']} 个配对"
        f"（{rep['elapsed']}s），相似度 ≥{low:.2f} 的可疑对 {len(rep['pairs'])} 组，"
        f"其中未挂取代链 {rep['unlinked']} 组。"
    ]
    if rep.get("since"):
        lines[0] += f"（仅看 {rep['since']} 之后写入）"
    if not rep["pairs"]:
        lines.append("没有发现近似重复，账本是干净的。")
        return "\n".join(lines)
    lines.append("只报告、不自动改：判断权留给人。裁决入口见每组末尾。")
    for idx, p in enumerate(rep["pairs"], 1):
        a, b = p["a"], p["b"]
        tag = "已挂取代链" if p["linked"] else "★ 无关联·真冗余"
        lines.append("")
        lines.append(f"{idx}. 相似度 {p['sim']:.0%} ｜ {tag}")
        for m in (a, b):
            mark = "旧" if m["id"] == p["older"]["id"] else "新"
            body = m.get("content", "")
            if not full:
                body = body[:PREVIEW_LEN] + ("…" if len(body) > PREVIEW_LEN else "")
            lines.append(
                f"   [{mark}] {m['id']} ({m.get('importance')}/{m.get('kind')}, "
                f"{(m.get('created_at') or '')[:10]}，hits {m.get('hits', 0)}) {body}"
            )
        lines.append(f"   → {p['advice']}")
    if rep["clusters"]:
        lines.append("")
        lines.append(f"重复簇 {len(rep['clusters'])} 个（簇内条目互相相似，建议一起裁决）：")
        for c in rep["clusters"][:8]:
            lines.append("   " + "、".join(m["id"] for m in c))
    return "\n".join(lines)


def render_topics(rep: dict) -> str:
    lines = ["语义级冗余（同主题/同日扎堆/超长条目）——只列现象，不替你压缩："]
    if rep["topics"]:
        lines.append("")
        lines.append(f"同主题聚集 {len(rep['topics'])} 组：")
        for g in rep["topics"][:12]:
            lines.append(
                f"   {g['count']} 条 / 跨 {g['days']} 天 ｜ {g['topic']}"
                f"　（{'、'.join(m['id'] for m in g['items'][:4])}"
                f"{'…' if g['count'] > 4 else ''}）"
            )
    if rep["bursts"]:
        lines.append("")
        lines.append("单日写入 ≥5 条（多半是同一件事反复修订）：")
        for b in rep["bursts"]:
            lines.append(f"   {b['day']}　{b['count']} 条")
    if rep["long_items"]:
        lines.append("")
        lines.append(
            f"超 {PREVIEW_LEN} 字的 {len(rep['long_items'])} 条"
            f"（库里共 {rep['total_chars']} 字）："
        )
        for x in rep["long_items"][:6]:
            lines.append(f"   {x['chars']} 字 [{x['importance']}] {x['id']} {x['preview']}…")
        lines.append("   → ownmem edit <id> \"压缩后的内容\" 就地改写，别新增平行副本。")
    if len(lines) == 1:
        lines.append("没有发现同主题扎堆或超长条目。")
    return "\n".join(lines)
