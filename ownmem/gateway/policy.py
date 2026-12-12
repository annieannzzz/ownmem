# -*- coding: utf-8 -*-
"""写入闸门 + 挑选保存。

隐身模式的拦截点在这里：agent 以为写成功了，实际被闸门拦下并留下审计记录。
会话结束后用户可以在「挑选保存」里把想要的部分白名单式留下——
先拦后选，比「默认全存、事后删」的体验和信任都好。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import datetime, timedelta
from uuid import uuid4

from ..core import audit, categories, db, sessions
from ..core import triage
from ..core.store import MemoryStore


class _SupersedeRollback(Exception):
    """内部控制流：取代挂链失败时回滚刚写入的新条目，避免留下孤儿记忆。"""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _guarded_write(
    conn: sqlite3.Connection,
    content: str,
    *,
    session_id: str,
    agent: str = "unknown",
    importance: str = "normal",
    tags: str = "",
    source: str = "",
    kind: str = "conclusion",
    project: str = "",
    supersedes: str = "",
    force: bool = False,
    stage_on_block: bool = True,
    channel: str = "explicit",
    dedup_visible: Callable[[dict], bool] | None = None,
    evidence: str = "",
    effective_on: str = "",
    category: str = "",
) -> dict:
    """带闸门的写入。隐身/双断模式下拦截，并记录 write_blocked 审计。

    拦截时把内容转入待定区（``stage_on_block``，默认开），用户可在会话末
    白名单式挑回来——「先拦后选」要成立，这一步必须在闸门里，
    不能靠每个调用方自觉去调 stage()。以前只有 MCP 入口做了这件事，
    CLI 的 ``ownmem add`` 被拦后就只留一条审计摘录，事后根本捞不回来。

    例外是 ghost 模式：它的承诺是彻底断开，不是「暂缓」，
    所以连待定区都不放——说了不留就得真不留。

    force=True 仅供用户显式操作（CLI / 挑选保存）绕过闸门。

    channel="auto" 表示这条来自自动提炼（hook / agent 顺手记），走质量闸门：
    明确的寒暄、提问、中间过程会被丢掉，存疑的落待定区而不是长期记忆。
    顾虑很简单——召回侧的注意力是定额的，写入侧不设门槛就等于给未来收税。
    """
    mode = sessions.get_mode(conn, session_id)
    store = MemoryStore(conn)
    # 项目归属只解析一次：暂存与正式写入用同一本账，挑选保存时才不会串项目
    resolved_project = project or sessions.get_project(conn, session_id)
    category_source = "explicit"
    if category == "auto":
        category = ""
    if not category and supersedes and (previous := store.get(supersedes)) and (
        dedup_visible is None or dedup_visible(previous)
    ):
        category = previous["category"]
        category_source = "superseded"
    allowed = sessions.get_categories(conn, session_id)
    if not category:
        category = categories.infer(content, kind=kind, importance=importance) if mode != "ghost" or force else "uncategorized"
        category_source = "inferred" if category != "uncategorized" else "unresolved"
        if category == "uncategorized" and len(allowed) == 1:
            category, category_source = allowed[0], "session"

    # 模式闸门必须先于质量闸门执行：在 incognito / ghost 下，一切写入都必须
    # 走模式拦截、记 write_blocked 并遵守 stage_on_block，不能被 channel="auto"
    # 提前转去 write_triage_stage 绕过回执统计或绕过 stage_on_block=False。
    if not force and not sessions.can_write(conn, session_id):
        kept_note = "不留存内容" if mode == "ghost" else (
            "并按当前设置留存内容摘录"
            if audit.detail_mode() == "content" else "仅留存内容指纹（不含原文）"
        )
        with db.transaction(conn):
            staged_id = ""
            if (stage_on_block and mode != "ghost" and isinstance(category, str) and category in categories.LABELS
                    and (not allowed or category in allowed) and (content or "").strip()):
                staged_id = stage(
                    conn, session_id, content, agent=agent, kind=kind,
                    project=resolved_project, importance=importance, tags=tags,
                    evidence=evidence, effective_on=effective_on,
                    category=category,
                )
            audit.log(
                conn, "write_blocked", agent=agent, session_id=session_id,
                staged_id=staged_id, mode=mode,
            )
        if staged_id:
            tail = f"内容已转入待定区 {staged_id}，会话末可挑选保存（不挑即弃）。"
        elif mode == "ghost":
            tail = "双断模式连待定区也不留存。"
        elif allowed and category not in allowed:
            tail = "请指定当前会话范围内的分类后再暂存。"
        else:
            tail = ""
        return {
            "ok": False, "blocked": True, "mode": mode, "id": "",
            "staged_id": staged_id, "staged": bool(staged_id),
            **({"category": category} if staged_id else {}),
            "message": (
                f"已拦截：当前会话处于 {mode} 模式，这条内容不会进入长期记忆。"
                f"{tail}（审计流水已记录拦截动作{('，' + kept_note) if staged_id else ''}）"
            ),
        }

    if not force and allowed and category not in allowed:
        return {"ok": False, "blocked": False, "mode": mode, "id": "",
                "message": "请指定当前会话范围内的写入分类。"}
    try:
        categories.validate(category)
    except ValueError as exc:
        return {"ok": False, "blocked": False, "mode": mode, "id": "", "message": str(exc)}

    # 允许写入时，auto 通道走质量闸门：丢弃寒暄/提问，存疑的落待定区
    if channel == "auto" and not triage.should_bypass(content, importance):
        verdict, why = triage.triage(content)
        if verdict == triage.REJECT:
            audit.log(
                conn, "write_triage_reject", agent=agent, session_id=session_id,
                detail=why, mode=mode,
            )
            return {
                "ok": False, "blocked": False, "mode": mode, "id": "",
                "staged": False, "verdict": verdict,
                "message": f"未记录（质量闸门）：{why}。原文：{content[:40]}",
            }
        if verdict == triage.STAGE:
            with db.transaction(conn):
                staged_id = stage(
                    conn, session_id, content, agent=agent, kind=kind,
                    project=resolved_project, importance=importance, tags=tags,
                    evidence=evidence, effective_on=effective_on,
                    category=category,
                )
                audit.log(conn, "write_triage_stage", agent=agent, session_id=session_id,
                          staged_id=staged_id, detail=why, mode=mode)
            return {
                "ok": False, "blocked": False, "mode": mode, "id": "",
                "staged": True, "staged_id": staged_id, "verdict": verdict, "category": category,
                "message": (
                    f"未进长期记忆（质量闸门）：{why}。"
                    f"已转入待定区 {staged_id}（{categories.LABELS[category]}），会话末可以挑选保留。"
                ),
            }

    # 取代校验 + 写入 + 挂链 + 审计必须同事务原子成立：
    # 若并发挂链失败则回滚新写入，绝不留下孤儿平行记忆。
    try:
        with db.transaction(conn):
            if supersedes:
                old = store.get(supersedes)
                if not old or old.get("status") != "active":
                    return {
                        "ok": False, "blocked": False, "mode": mode,
                        "id": "", "message": f"找不到可被取代的活跃记忆 {supersedes}。",
                    }
                if dedup_visible is not None and not dedup_visible(old):
                    return {
                        "ok": False, "blocked": False, "mode": mode,
                        "id": "", "message": "要取代的记忆不在当前可读范围内。",
                    }
                if old.get("superseded_by"):
                    if dedup_visible is not None:
                        return {"ok": False, "blocked": False, "mode": mode, "id": "",
                                "message": "要取代的记忆已有后继版本，请先查看可见的取代链。"}
                    return {
                        "ok": False, "blocked": False, "mode": mode, "id": "",
                        "message": (
                            f"{supersedes} 已经被 {old['superseded_by']} 取代过了。"
                            f"要再改一次，请取代 {old['superseded_by']}（接在最新那版后面）。"
                        ),
                    }

            mem, msg = store.add(
                content,
                importance=importance,
                tags=tags,
                source=source or agent,
                agent=agent,
                session_id=session_id,
                kind=kind,
                # 未显式指定项目时继承会话归属：写入方不必每句都带项目，
                # 但记忆必须归到正确的那本账里，否则项目隔离形同虚设。
                project=resolved_project,
                supersedes=supersedes,
                # 取代必须绕开判重：新结论和旧结论往往只差几个字（「2400 字」→「可配置」），
                # 相似度轻松过 60% 阈值。判重一挡，取代功能就等于不存在——
                # 而用户已经明说「这条取代那条」，重复风险由取代链本身承担。
                skip_dedup=bool(supersedes),
                dedup_visible=dedup_visible,
                evidence=evidence,
                effective_on=effective_on,
                category=category,
                match_uncategorized=category_source == "inferred" and not allowed,
            )
            if mem is None:
                # 撞上已有踩坑账 = 这个坑又被踩了一次。信息已被吸收（复发计数 +1），
                # 所以这不是失败；调用方按 ok=True 处理，否则 agent 会以为没记住而反复重试。
                rec = store.last_recurrence
                if rec:
                    return {
                        "ok": True, "blocked": False, "mode": mode, "id": rec["id"],
                        "recurrence": rec, "message": msg,
                    }
                return {"ok": False, "blocked": False, "mode": mode, "id": "", "message": msg}

            if supersedes:
                ok_link, note = store.link_supersede(supersedes, mem["id"], agent=agent, session_id=session_id)
                if not ok_link:
                    raise _SupersedeRollback(note)
                msg = f"{msg}；{note}"

            audit.log(
                conn, "write", agent=agent, session_id=session_id,
                memory_id=mem["id"], detail=audit.detail(content, 120), mode=mode,
                metadata={"category": category, "category_source": category_source},
            )
    except _SupersedeRollback as rb:
        return {"ok": False, "blocked": False, "mode": mode, "id": "", "message": rb.message}
    label = categories.LABELS[category]
    return {"ok": True, "blocked": False, "mode": mode, "id": mem["id"], "category": category,
            "category_source": category_source, "message": f"{msg} 分类：{label}。"}


def guarded_write(
    conn: sqlite3.Connection,
    content: str,
    *,
    session_id: str,
    agent: str = "unknown",
    importance: str = "normal",
    tags: str = "",
    source: str = "",
    kind: str = "conclusion",
    project: str = "",
    supersedes: str = "",
    force: bool = False,
    stage_on_block: bool = True,
    channel: str = "explicit",
    dedup_visible: Callable[[dict], bool] | None = None,
    evidence: str = "",
    effective_on: str = "",
    category: str = "",
) -> dict:
    """带闸门的写入（对外入口）。

    整个「读模式 → 判定 → 暂存/写入」包在同一个写事务里：否则在判定与写入
    之间，另一个进程（CLI / 审计台）把会话切到 incognito/ghost 也拦不住这次
    写入——对「拦截是可查的账」的隐私工具，这是实质违约。BEGIN IMMEDIATE
    与 set_mode 的写串行化，TOCTOU 窗口随之关闭。
    """
    with db.transaction(conn):
        return _guarded_write(
            conn, content, session_id=session_id, agent=agent, importance=importance,
            tags=tags, source=source, kind=kind, project=project, supersedes=supersedes,
            force=force, stage_on_block=stage_on_block, channel=channel,
            dedup_visible=dedup_visible, evidence=evidence, effective_on=effective_on,
            category=category,
        )


# ---------------------------------------------------------------------------
# 挑选保存（Promote）
# ---------------------------------------------------------------------------
def stage(
    conn: sqlite3.Connection,
    session_id: str,
    content: str,
    *,
    agent: str = "unknown",
    kind: str = "conclusion",
    project: str = "",
    importance: str = "normal",
    tags: str = "",
    evidence: str = "",
    effective_on: str = "",
    category: str = "uncategorized",
) -> str:
    """把一条内容放进「待定区」——隐身会话里 agent 想记的东西先存这儿。

    元数据（kind/project/importance/tags）随条目一起暂存：挑选保存时
    原样还原，否则踩坑账挑回来变成普通结论、项目归属丢失，等于白拦一场。
    读-改-写包在事务里：两个 hook 进程同时暂存不会互相覆盖丢条目。
    """
    with db.transaction(conn):
        items = _load_staged(conn, session_id)
        sid = f"p_{uuid4().hex[:16]}"
        items.append({
            "sid": sid,
            "content": (content or "").strip(),
            "agent": agent,
            "kind": kind,
            "category": categories.validate(category),
            "project": project,
            "importance": importance,
            "tags": tags,
            "evidence": evidence,
            "effective_on": effective_on,
            "staged_at": audit.now(),
        })
        db.set_setting(conn, f"staged:{session_id}", json.dumps(items, ensure_ascii=False))
        # 待定区本身也是一处落盘，必须在账本留痕
        audit.log(
            conn, "stage", agent=agent, session_id=session_id,
            staged_id=sid, detail=audit.detail(content, 120),
        )
    return sid


def _load_staged(conn: sqlite3.Connection, session_id: str) -> list[dict]:
    raw = db.get_setting(conn, f"staged:{session_id}", "[]")
    try:
        items = json.loads(raw)
        if isinstance(items, list):
            return [item for item in items if isinstance(item, dict) and isinstance(item.get("sid"), str)]
    except json.JSONDecodeError:
        pass
    return []


def _remove_staged(conn: sqlite3.Connection, session_id: str, items: list[dict], keep: list[dict]) -> None:
    """Remove staged payloads and scrub their audit copies in the same transaction."""
    kept_ids = {item["sid"] for item in keep}
    removed = [item for item in items if item["sid"] not in kept_ids]
    conn.executemany(
        "UPDATE audit_log SET detail='' WHERE session_id=? AND staged_id=? "
        "AND event IN ('stage','write_blocked','write_triage_stage')",
        ((session_id, item["sid"]) for item in removed),
    )
    if keep:
        db.set_setting(conn, f"staged:{session_id}", json.dumps(keep, ensure_ascii=False))
    else:
        conn.execute("DELETE FROM settings WHERE key=?", (f"staged:{session_id}",))


def list_staged(conn: sqlite3.Connection, session_id: str) -> list[dict]:
    return _load_staged(conn, session_id)


def list_all_staged(conn: sqlite3.Connection) -> list[dict]:
    """跨会话一次取全待定区。

    审计台原来逐会话调 list_staged（200 会话 = 200 次查询），
    这里改成对 settings 表一条 LIKE 查询拿全量，条目自带 session_id。
    每条仍按 _load_staged 的同一套规则校验：settings 可被导入或外部改写，
    一条坏 JSON 不该让整个待定区页面 500。
    """
    out: list[dict] = []
    rows = conn.execute(
        "SELECT key, value FROM settings WHERE key LIKE 'staged:%'"
    ).fetchall()
    for row in rows:
        try:
            items = json.loads(row["value"])
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(items, list):
            continue
        sid = row["key"].split(":", 1)[1]
        for it in items:
            if not isinstance(it, dict) or not isinstance(it.get("sid"), str):
                continue
            item = dict(it)
            item["session_id"] = sid
            out.append(item)
    return out


def promote(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    sids: list[str] | None = None,
    contents: list[str] | None = None,
    agent: str = "unknown",
    importance: str = "normal",
    category: str = "",
) -> dict:
    """把待定区里被勾选的内容真正写入长期记忆（白名单式）。

    两种用法：
      - sids=["p_001"]      挑选待定区里的条目（元数据原样还原）
      - contents=["原文"]   直接保存一段裸文本（不经过待定区）

    读-改-写包在事务里：与并发的 stage() 互不覆盖。
    """
    store = MemoryStore(conn)
    with db.transaction(conn):
        staged = _load_staged(conn, session_id)
        # (原文, 元数据)：待定区条目带着当初的 kind/project/importance/tags，
        # 裸文本没有元数据，用调用方给的默认值。
        entries: list[tuple[str, dict]] = [(t, {}) for t in (contents or [])]
        drop_sids: set[str] = set()

        if sids:
            by_sid = {s["sid"]: s for s in staged}
            for sid in sids:
                item = by_sid.get(sid)
                if item:
                    entries.append((item.get("content") or "", item))

        if not entries:
            return {"saved": 0, "kept": len(staged), "message": "没有选中任何内容，待定区保持不变。"}

        saved_ids, skipped = [], []
        for text, meta in entries:
            mem, msg = store.add(
                text,
                importance=meta.get("importance") or importance,
                tags=meta.get("tags", ""),
                source=agent,
                agent=agent,
                session_id=session_id,
                kind=meta.get("kind") or "conclusion",
                project=meta.get("project", ""),
                evidence=meta.get("evidence", ""),
                effective_on=meta.get("effective_on", ""),
                category=category or meta.get("category") or categories.infer(text, kind=meta.get("kind", "conclusion"),
                                                                           importance=meta.get("importance", importance)),
            )
            if mem:
                saved_ids.append(mem["id"])
                if meta:
                    drop_sids.add(meta["sid"])
                audit.log(
                    conn, "promote", agent=agent, session_id=session_id,
                    memory_id=mem["id"], detail=audit.detail(text, 120),
                )
            else:
                skipped.append(msg)
                if meta and store.last_recurrence:
                    drop_sids.add(meta["sid"])

        # 只移除被点名的 sid——按内容移除会误删同文的其他待定条目
        remaining = [s for s in staged if s["sid"] not in drop_sids]
        if drop_sids:
            _remove_staged(conn, session_id, staged, remaining)

    return {
        "saved": len(saved_ids),
        "ids": saved_ids,
        "kept": len(remaining),
        "skipped": skipped,
        "message": f"已保存 {len(saved_ids)} 条，待定区还剩 {len(remaining)} 条。",
    }


def discard(conn: sqlite3.Connection, session_id: str, *, sids: list[str], agent: str = "") -> int:
    """丢弃待定条目；丢弃事件只记条目数与编号，不新增正文摘录。"""
    with db.transaction(conn):
        staged = _load_staged(conn, session_id)
        drop = {s["sid"] for s in staged} & set(sids)
        if not drop:
            return 0
        remaining = [s for s in staged if s["sid"] not in drop]
        _remove_staged(conn, session_id, staged, remaining)
        n = len(staged) - len(remaining)
        audit.log(
            conn, "stage_discard", agent=agent or "unknown", session_id=session_id,
            detail=f"丢弃 {n} 条待定条目（编号 {'、'.join(sorted(drop))}），不记内容",
        )
    return n


# ---------------------------------------------------------------------------
# 待定区的回收
# ---------------------------------------------------------------------------
STAGED_PREFIX = "staged:"
# 待定区是会话级暂存，不是长期存储：超过这个天数还没被处理就清掉
DEFAULT_STAGED_MAX_AGE_DAYS = 30


def _staged_keys(conn: sqlite3.Connection) -> list[str]:
    """所有待定区条目的设置键。"""
    return [r["key"] for r in conn.execute(
        "SELECT key FROM settings WHERE key LIKE ?", (STAGED_PREFIX + "%",)
    ).fetchall()]


def prune_staged(conn: sqlite3.Connection, max_age_days: int = DEFAULT_STAGED_MAX_AGE_DAYS) -> tuple[int, int]:
    """清掉超龄的待定区残留，返回 (清理条目数, 清理会话数)。

    为什么需要它：待定区存的是「用户明确没同意留下的东西」。会话结束了、
    用户也没回来挑，这些内容就会永久躺在本地库里——一个隐私产品不该这样。
    条目级判断：一个会话里新条目和旧条目分开算，不误伤还在有效期内的。
    """
    cutoff = datetime.now().astimezone() - timedelta(days=max(0, int(max_age_days)))
    removed_items = 0
    removed_keys = 0
    with db.transaction(conn):
        for key in _staged_keys(conn):
            session_id = key[len(STAGED_PREFIX):]
            items = _load_staged(conn, session_id)
            keep: list[dict] = []
            for it in items:
                raw_ts = str(it.get("staged_at") or "")
                try:
                    if raw_ts:
                        ts = datetime.fromisoformat(raw_ts)
                        if ts.tzinfo is None:
                            ts = ts.replace(tzinfo=cutoff.tzinfo)
                        if ts >= cutoff:
                            keep.append(it)
                            continue
                except (ValueError, TypeError):
                    pass  # 时间戳坏掉，按超龄处理
            if len(keep) == len(items):
                continue
            removed_items += len(items) - len(keep)
            _remove_staged(conn, session_id, items, keep)
            audit.log(conn, "stage_expire", session_id=session_id, detail=f"过期清理 {len(items)-len(keep)} 条待定记忆")
            if not keep:
                removed_keys += 1
    return removed_items, removed_keys


def staged_stats(conn: sqlite3.Connection, max_age_days: int = DEFAULT_STAGED_MAX_AGE_DAYS) -> dict:
    """待定区概况（只读，给 doctor 用）：多少会话有暂存、多少条已超龄。"""
    cutoff = datetime.now().astimezone() - timedelta(days=max(0, int(max_age_days)))
    sessions_with = 0
    total = 0
    stale = 0
    for key in _staged_keys(conn):
        items = _load_staged(conn, key[len(STAGED_PREFIX):])
        if not items:
            continue
        sessions_with += 1
        total += len(items)
        for it in items:
            raw_ts = str(it.get("staged_at") or "")
            try:
                if not raw_ts:
                    stale += 1
                else:
                    ts = datetime.fromisoformat(raw_ts)
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=cutoff.tzinfo)
                    if ts < cutoff:
                        stale += 1
            except (ValueError, TypeError):
                stale += 1
    return {"sessions": sessions_with, "items": total, "stale_items": stale, "max_age_days": max_age_days}


def discard_staged_by_agent(conn: sqlite3.Connection, agent: str) -> int:
    """抹除某个 agent 时，把它留在待定区的内容一并清掉。

    wipe 的承诺是「把某段过去删干净」，而待定区也是一处落盘——
    只清 memories 和审计摘录、漏掉待定区，等于承诺没兑现。
    """
    if not (agent or "").strip():
        return 0
    removed = 0
    with db.transaction(conn):
        for key in _staged_keys(conn):
            session_id = key[len(STAGED_PREFIX):]
            items = _load_staged(conn, session_id)
            keep = [it for it in items if str(it.get("agent", "") or "") != agent]
            if len(keep) == len(items):
                continue
            removed += len(items) - len(keep)
            _remove_staged(conn, session_id, items, keep)
    return removed
