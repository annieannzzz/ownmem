# -*- coding: utf-8 -*-
"""记忆库自动整理与 AI 维护体检（Housekeeping）。

设计原则（OwnMem 不越权底线）：
  1. 绝不自动删除或硬抹除任何记忆——自动整理只做「冷归档（archived）」，
     随时可查、随时可回温，每一步写入审计日志。
  2. 红线（always）、核心决策（critical）、踩坑账（pitfall）永不自动沉降。
  3. 语义级的合并、提炼、压缩留给 AI 或用户：本模块提供结构化体检报告
     （过时流水、同话题碎片簇、超长条目、未挂链重复、待定区积压），
     让任意接入 MCP 的 AI 随时能安全、可回退地帮用户整理记忆库。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import datetime

from . import audit, categories, db, dedup, search
from .store import MemoryStore


def _parse_ts(raw: str, fallback: datetime) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=fallback.tzinfo)
        return dt
    except (TypeError, ValueError):
        return None


def stale_archive_candidates(
    conn: sqlite3.Connection,
    *,
    days: int = 30,
    max_hits: int = 2,
    project: str = "",
    visible: Callable[[dict], bool] | None = None,
) -> list[dict]:
    """找出可安全沉降到冷归档的过时流水记忆。

    保护边界（全部满足才进入候选）：
      - status='active' 且未被取代（superseded_by=''）
      - importance 不是 always / critical
      - kind 不是 pitfall（踩坑永远留在热库防再踩）
      - 命中次数 <= max_hits（默认 2）
      - 满足其一：
          a) progress 分类或 process 过程账，创建时间超过 days 天（默认 30 天）
          b) 内容含时点锚点（deadline/截止/明天等），且创建时间超过 max(days, 45) 天
    """
    store = MemoryStore(conn)
    now = datetime.now().astimezone()
    days = max(1, int(days))
    time_anchor_days = max(days, 45)
    out: list[dict] = []
    for m in store.all_active():
        if m.get("superseded_by"):
            continue
        if project and (m.get("project") or "") not in (project, ""):
            continue
        if visible is not None and not visible(m):
            continue
        if m.get("importance") in ("always", "critical"):
            continue
        if (m.get("kind") or "conclusion") == "pitfall":
            continue
        if int(m.get("hits") or 0) > max_hits:
            continue
        created = _parse_ts(m.get("created_at") or "", now)
        if created is None:
            continue
        age_days = (now - created).total_seconds() / 86400
        reason = ""
        if (m.get("category") == "progress" or m.get("kind") == "process") and age_days >= days:
            reason = f"阶段进度/过程已满 {int(age_days)} 天且命中 {m['hits']} 次"
        elif search.has_time_anchor(m.get("content", "")) and age_days >= time_anchor_days:
            reason = f"含时点锚点且已过 {int(age_days)} 天（命中 {m['hits']} 次）"
        if reason:
            out.append({
                "id": m["id"],
                "created_at": m["created_at"],
                "age_days": int(age_days),
                "hits": int(m.get("hits") or 0),
                "importance": m.get("importance") or "normal",
                "kind": m.get("kind") or "conclusion",
                "category": m.get("category") or "uncategorized",
                "project": m.get("project") or "",
                "length": len(m.get("content") or ""),
                "reason": reason,
                "preview": (m.get("content") or "")[:90],
            })
    out.sort(key=lambda x: (-x["age_days"], x["hits"]))
    return out


def fragment_clusters(
    conn: sqlite3.Connection,
    *,
    project: str = "",
    window_hours: int = 24,
    min_size: int = 3,
    limit: int = 10,
    visible: Callable[[dict], bool] | None = None,
) -> list[dict]:
    """找出同项目短时间窗口内连续写入的碎片进度簇（建议 AI 合并并挂取代链）。"""
    store = MemoryStore(conn)
    now = datetime.now().astimezone()
    by_proj: dict[str, list[tuple[datetime, dict]]] = {}
    for m in store.all_active():
        if m.get("superseded_by"):
            continue
        if project and (m.get("project") or "") != project:
            continue
        if visible is not None and not visible(m):
            continue
        if m.get("category") != "progress" and m.get("kind") != "process":
            continue
        dt = _parse_ts(m.get("created_at") or "", now)
        if dt is None:
            continue
        by_proj.setdefault(m.get("project") or "", []).append((dt, m))

    clusters: list[dict] = []
    win_sec = max(1, int(window_hours)) * 3600
    for proj, entries in by_proj.items():
        entries.sort(key=lambda pair: pair[0])
        cur: list[tuple[datetime, dict]] = []
        for dt, m in entries:
            if not cur or (dt - cur[-1][0]).total_seconds() <= win_sec:
                cur.append((dt, m))
            else:
                if len(cur) >= min_size:
                    clusters.append(_build_cluster(proj, cur))
                cur = [(dt, m)]
        if len(cur) >= min_size:
            clusters.append(_build_cluster(proj, cur))
    clusters.sort(key=lambda c: (c["count"], c["end"]), reverse=True)
    return clusters[:max(1, int(limit))]


def _build_cluster(project: str, entries: list[tuple[datetime, dict]]) -> dict:
    return {
        "project": project,
        "count": len(entries),
        "start": entries[0][1]["created_at"][:16],
        "end": entries[-1][1]["created_at"][:16],
        "total_chars": sum(len(m.get("content") or "") for _, m in entries),
        "items": [
            {
                "id": m["id"],
                "created_at": m["created_at"][:16],
                "importance": m.get("importance") or "normal",
                "preview": (m.get("content") or "")[:70],
            }
            for _, m in entries
        ],
    }


def oversized_memories(
    conn: sqlite3.Connection,
    *,
    min_chars: int = 900,
    project: str = "",
    limit: int = 15,
    visible: Callable[[dict], bool] | None = None,
) -> list[dict]:
    """找出单条过长、容易挤占整轮召回预算的热记忆。"""
    store = MemoryStore(conn)
    out: list[dict] = []
    for m in store.all_active():
        if m.get("superseded_by"):
            continue
        if project and (m.get("project") or "") not in (project, ""):
            continue
        if visible is not None and not visible(m):
            continue
        chars = len(m.get("content") or "")
        if chars >= min_chars:
            out.append({
                "id": m["id"],
                "chars": chars,
                "importance": m.get("importance") or "normal",
                "category": m.get("category") or "uncategorized",
                "project": m.get("project") or "",
                "hits": int(m.get("hits") or 0),
                "preview": (m.get("content") or "")[:90],
            })
    out.sort(key=lambda x: x["chars"], reverse=True)
    return out[:max(1, int(limit))]


def report(
    conn: sqlite3.Connection,
    *,
    days: int = 30,
    min_chars: int = 900,
    project: str = "",
    visible: Callable[[dict], bool] | None = None,
) -> dict:
    """生成给人类和 AI 共用的结构化整理体检报告。"""
    from ..gateway import policy as policy_mod

    store = MemoryStore(conn)
    stats = store.stats()
    stale = stale_archive_candidates(conn, days=days, project=project, visible=visible)
    clusters = fragment_clusters(conn, project=project, visible=visible)
    oversized = oversized_memories(conn, min_chars=min_chars, project=project, visible=visible)
    dup_rep = dedup.scan(conn, project=project, visible=visible, include_unlinked_only=True)
    staged_items = [
        item for item in policy_mod.list_all_staged(conn)
        if (not project or (item.get("project") or "") in (project, ""))
        and (visible is None or visible(item))
    ]
    dirty_projects = [
        m["id"] for m in store.all_active()
        if (m.get("project") or "") in ("global", "全局")
        and (visible is None or visible(m))
    ]
    return {
        "stats": {
            "live_active": stats["live_active"],
            "capacity": stats["capacity"],
            "superseded": stats["superseded"],
            "archived": stats["archived"],
            "trashed": stats["trashed"],
        },
        "stale_candidates": stale,
        "fragment_clusters": clusters,
        "oversized": oversized,
        "unlinked_duplicates": dup_rep["unlinked"],
        "staged_count": len(staged_items),
        "dirty_project_ids": dirty_projects,
        "days": days,
        "min_chars": min_chars,
    }


def tidy(
    conn: sqlite3.Connection,
    *,
    days: int = 30,
    max_hits: int = 2,
    dry_run: bool = True,
    agent: str = "cli",
    session_id: str = "",
    project: str = "",
) -> dict:
    """自动整理：把安全候选的过时流水沉降到冷归档（archived），绝不删除。"""
    candidates = stale_archive_candidates(conn, days=days, max_hits=max_hits, project=project)
    if dry_run or not candidates:
        return {"dry_run": dry_run, "candidates": candidates, "archived": 0, "ids": []}
    now = audit.now()
    ids = [c["id"] for c in candidates]
    with db.transaction(conn):
        for mid in ids:
            conn.execute(
                "UPDATE memories SET status='archived', updated_at=? WHERE id=? AND status='active'",
                (now, mid),
            )
        audit.log(
            conn, "tidy", agent=agent, session_id=session_id,
            detail=f"自动整理沉降 {len(ids)} 条过时流水至冷归档（>{days}天, hits<={max_hits}）: {' '.join(ids)}"[:200],
            metadata={"archived_ids": ids, "days": days, "max_hits": max_hits, "project": project},
        )
    return {"dry_run": False, "candidates": candidates, "archived": len(ids), "ids": ids}


def render_report(rep: dict, *, limit: int = 10) -> str:
    """把整理体检报告渲染成人类与 AI 都一目了然的中文清单。"""
    s = rep["stats"]
    lines = [
        f"OwnMem 整理体检（热库有效 {s['live_active']}/{s['capacity']}｜"
        f"历史取代链 {s['superseded']}｜冷归档 {s['archived']}｜回收站 {s['trashed']}）"
    ]
    stale = rep["stale_candidates"]
    clusters = rep["fragment_clusters"]
    oversized = rep["oversized"]

    if stale:
        lines.append(f"\n1. 可安全冷沉降的过时流水（共 {len(stale)} 条，默认 >{rep['days']} 天且低命中）：")
        for item in stale[:limit]:
            cat = categories.LABELS.get(item["category"], item["category"])
            proj = f"项目={item['project']}, " if item["project"] else ""
            lines.append(
                f"   - [{item['id']}] ({cat}, {proj}{item['reason']}) {item['preview']}"
            )
        if len(stale) > limit:
            lines.append(f"   … 还有 {len(stale) - limit} 条；可用 ownmem tidy --apply 一键安全沉降，或对单条调 archive_memory。")
    else:
        lines.append("\n1. 过时流水：0 条可沉降（热库很干净）。")

    if clusters:
        lines.append(f"\n2. 同项目短时碎片簇（共 {len(clusters)} 组，建议 AI 合并提炼成 1 条定案并归档旧碎片）：")
        for c in clusters[:limit]:
            lines.append(
                f"   - 项目「{c['project'] or '全局'}」{c['start']}～{c['end']} 共 {c['count']} 条 / {c['total_chars']} 字："
            )
            for it in c["items"][:5]:
                lines.append(f"       · [{it['id']}] {it['preview']}")
            if len(c["items"]) > 5:
                lines.append(f"       … 共 {len(c['items'])} 条")
    else:
        lines.append("\n2. 碎片簇：无明显连续碎片。")

    if oversized:
        lines.append(f"\n3. 超长热记忆（≥{rep['min_chars']} 字，共 {len(oversized)} 条，易挤爆 2400 字召回预算）：")
        for item in oversized[:limit]:
            lines.append(
                f"   - [{item['id']}] ({item['chars']} 字, {item['importance']}, 命中 {item['hits']}) {item['preview']}"
            )
        lines.append("   → 建议提炼精简结论并用 supersedes 接链（原文留在历史链不丢）。")
    else:
        lines.append(f"\n3. 超长热记忆：无（均低于 {rep['min_chars']} 字）。")

    extras = []
    if rep["unlinked_duplicates"]:
        extras.append(f"未挂链疑似重复 {rep['unlinked_duplicates']} 组（调 duplicates_report 查看）")
    if rep["staged_count"]:
        extras.append(f"待定区 {rep['staged_count']} 条（ownmem staged 查看）")
    if rep["dirty_project_ids"]:
        extras.append(f"历史脏项目名 {len(rep['dirty_project_ids'])} 条：{', '.join(rep['dirty_project_ids'][:5])}")
    if extras:
        lines.append("\n4. 其他待治理项：" + "；".join(extras))
    else:
        lines.append("\n4. 其他待治理项：无。")

    lines.append(
        "\n安全整理纪律：只做 archive_memory（冷归档）或 add_memory(supersedes=...)（合并/提炼接链），"
        "绝不硬删数据，绝不动 always 红线；整理完向用户汇报动了哪些 ID。"
    )
    return "\n".join(lines)
