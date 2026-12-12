# -*- coding: utf-8 -*-
"""记忆仓库：增删改查、判重、容量淘汰、回收站、抹除。

这一层是纯能力层，不做策略判断——「该不该写」由 gateway 决定。
"""

from __future__ import annotations

import json
import os
import random
import sqlite3
from collections.abc import Callable
import string
from datetime import date, datetime

from . import audit, categories, db, search
from .text import normalize, similarity, tokenize

MAX_MEMORIES = int(os.environ.get("OWNMEM_MAX_MEMORIES", "2000"))
EVICT_GRACE_DAYS = int(os.environ.get("OWNMEM_EVICT_GRACE_DAYS", "14"))
DUP_THRESHOLD = float(os.environ.get("OWNMEM_DUP_THRESHOLD", "0.6"))
MAX_CONTENT = int(os.environ.get("OWNMEM_MAX_CONTENT", "5000"))
PREVIEW_LEN = 200

# 判重规模阈值：库里超过这么多条时，模糊相似度只对 BM25 召回的候选做，
# 不再全表扫。全表扫是 O(N)，写入因此变成 O(N²)（实测灌 500 条要 12.6s）。
DEDUP_SCAN_LIMIT = int(os.environ.get("OWNMEM_DEDUP_SCAN_LIMIT", "60"))
DEDUP_CANDIDATES = int(os.environ.get("OWNMEM_DEDUP_CANDIDATES", "30"))

VALID_IMPORTANCE = ("always", "critical", "high", "normal", "low")

# 三本账（v2 §2）：结论 / 过程 / 踩坑。
# 默认 conclusion 是对旧数据的兜底——历史记忆绝大多数是定下来的规则与事实，
# 把它们默认当结论账，升级前后召回结果完全一致。
VALID_KINDS = ("conclusion", "process", "pitfall")
KIND_LABELS = {"conclusion": "结论", "process": "过程", "pitfall": "踩坑"}


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _normalize_project(name: str | None) -> str:
    """项目名归一：global/全局 等价于空串（全局），并统一去空白。

    add / update / CLI 必须用同一份规则：否则 --project global 写进去的是字面量
    'global'，全局会话看得到、具名项目里却看不到（它不等于 ''）。
    """
    value = (name or "").strip()
    return "" if value in ("global", "全局") else value


def _new_id() -> str:
    suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
    return "m_" + datetime.now().strftime("%Y%m%d") + "_" + suffix


def _effective_date(raw: str) -> str:
    if not raw:
        return ""
    try:
        value = date.fromisoformat(raw.strip()).isoformat()
        if value == raw.strip():
            return value
    except (AttributeError, ValueError):
        pass
    raise ValueError("生效日期必须是有效的 YYYY-MM-DD 日期。")


def _row_to_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    for key, fallback in (("tags", []), ("recurred_agents", []), ("evidence_ids", [])):
        try:
            val = json.loads(d.get(key) or json.dumps(fallback))
            d[key] = val if isinstance(val, list) else fallback
        except (json.JSONDecodeError, TypeError):
            d[key] = fallback
    return d


class MemoryStore:
    """记忆仓库。所有方法都通过同一个 sqlite 连接操作。"""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        # 上一次 add() 若命中「已有踩坑账」，不新增条目而是累加复发计数；
        # 这里留下这次复发的明细，供调用方渲染（ok=False 但信息其实已被吸收）
        self.last_recurrence: dict | None = None

    # ---------------- 读 ----------------
    def all_active(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM memories WHERE status='active' ORDER BY created_at"
        ).fetchall()
        return [_row_to_dict(r) for r in rows]

    def pinned(self) -> list[dict]:
        """常驻记忆（importance='always'，且未被取代作废）。

        不走 BM25：它的语义是「每次会话都必须在场」，不是「与当前话题相关」。
        用检索去捞常驻规则，等于让红线取决于用户这句话碰巧用了什么词。
        已被 supersede 作废的旧红线必须排除，否则新旧两条红线会同时注入互相打架。
        """
        where, args = self._active_where(importance="always", include_superseded=False)
        rows = self.conn.execute("SELECT * FROM memories" + where + " ORDER BY created_at", args).fetchall()
        return [_row_to_dict(r) for r in rows]

    def get(self, memory_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
        return _row_to_dict(row) if row else None

    def capacity(self) -> int:
        """热库活跃容量上限：settings['max_memories'] > 模块级 MAX_MEMORIES（默认 2000）。"""
        raw = db.get_setting(self.conn, "max_memories", "")
        if raw:
            try:
                val = int(str(raw).strip())
                if val >= 1:
                    return val
            except (TypeError, ValueError):
                pass
        return MAX_MEMORIES

    def search(
        self,
        query: str,
        limit: int = 8,
        *,
        source: str = "",
        agent: str = "",
        project: str = "",
        kind: str = "",
        category: str = "",
        count_hits: bool = True,
        include_superseded: bool = False,
        include_archived: bool = False,
        visible: Callable[[dict], bool] | None = None,
        use_aliases: bool = True,
        matched_aliases: set[str] | None = None,
    ) -> list[tuple[dict, float]]:
        tokens = tokenize(query)
        if not tokens:
            return []
        where, args = self._active_where(
            kind=kind, project=project, category=category, include_archived=include_archived,
        )
        items = [_row_to_dict(row) for row in self.conn.execute(
            "SELECT * FROM memories" + where + " ORDER BY created_at", args
        )]
        if visible is not None:
            items = [m for m in items if visible(m)]
        eligible_ids = None
        if not include_superseded:
            if any(item["effective_on"] or item["superseded_by"] for item in items):
                where, args = self._active_where(
                    kind=kind, project=project, category=category,
                    include_superseded=False, include_archived=include_archived,
                )
                eligible_ids = {row[0] for row in self.conn.execute("SELECT id FROM memories" + where, args)}
        top = search.rank(items, tokens, limit, include_superseded=True,
                          source=source, agent=agent, eligible_ids=eligible_ids,
                          alias_query=query if use_aliases else "", matched_aliases=matched_aliases)
        if count_hits and top:
            self.bump_hits([mem["id"] for mem, _ in top])
        return top

    def bump_hits(self, memory_ids: list[str]) -> None:
        """命中计数。调用方应在确认条目真正被使用后再计数，避免虚高。"""
        if not memory_ids:
            return
        with db.transaction(self.conn):
            self.conn.executemany(
                "UPDATE memories SET hits=hits+1 WHERE id=?",
                [(mid,) for mid in memory_ids],
            )

    def _active_where(
        self,
        *,
        agent: str = "",
        source: str = "",
        importance: str = "",
        kind: str = "",
        category: str = "",
        project: str = "",
        include_global: bool = True,
        include_superseded: bool = True,
        include_archived: bool = False,
    ) -> tuple[str, list]:
        """列表与计数共用的筛选片段——两边条件必须字面一致，
        否则「显示 20 条 / 共 3 条」这种自相矛盾的数字迟早出现。"""
        sql = " WHERE status IN ('active', 'archived')" if include_archived else " WHERE status='active'"
        args: list = []
        if not include_superseded:
            # 列表默认能看到作废条目（它是有用的历史），只有「当作现状来用」的
            # 场景（召回、按相关度检索）才需要把它们挡掉。
            today = date.today().isoformat()
            sql += (" AND (effective_on='' OR effective_on<=?) AND (superseded_by='' OR EXISTS ("
                    "SELECT 1 FROM memories successor WHERE successor.id=memories.superseded_by "
                    "AND successor.effective_on>?))")
            args.extend((today, today))
        if agent:
            sql += " AND agent=?"
            args.append(agent)
        if source:
            sql += " AND source=?"
            args.append(source)
        if importance:
            sql += " AND importance=?"
            args.append(importance)
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        if category:
            sql += " AND category=?"
            args.append(categories.validate(category))
        if project:
            if include_global:
                sql += " AND (project=? OR project='')"
            else:
                sql += " AND project=?"
            args.append(project)
        return sql, args

    def list_active(
        self,
        *,
        agent: str = "",
        source: str = "",
        importance: str = "",
        kind: str = "",
        category: str = "",
        project: str = "",
        include_global: bool = True,
        include_superseded: bool = True,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        where, args = self._active_where(
            agent=agent, source=source, importance=importance, kind=kind,
            project=project, include_global=include_global, category=category,
            include_superseded=include_superseded,
        )
        sql = "SELECT * FROM memories" + where + " ORDER BY created_at DESC LIMIT ? OFFSET ?"
        args += [max(1, int(limit)), max(0, int(offset))]
        return [_row_to_dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def count_active(
        self,
        *,
        agent: str = "",
        source: str = "",
        importance: str = "",
        kind: str = "",
        category: str = "",
        project: str = "",
        include_global: bool = True,
        include_superseded: bool = True,
    ) -> int:
        where, args = self._active_where(
            agent=agent, source=source, importance=importance, kind=kind,
            project=project, include_global=include_global, category=category,
            include_superseded=include_superseded,
        )
        row = self.conn.execute("SELECT COUNT(*) c FROM memories" + where, args).fetchone()
        return row["c"] if row else 0

    def list_archived(
        self,
        limit: int = 50,
        offset: int = 0,
        *,
        project: str = "",
        category: str = "",
    ) -> list[dict]:
        sql = "SELECT * FROM memories WHERE status='archived'"
        args: list = []
        if project:
            sql += " AND (project=? OR project='')"
            args.append(project)
        if category:
            sql += " AND category=?"
            args.append(categories.validate(category))
        sql += " ORDER BY updated_at DESC, created_at DESC LIMIT ? OFFSET ?"
        args += [max(1, int(limit)), max(0, int(offset))]
        return [_row_to_dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def count_archived(self, *, project: str = "", category: str = "") -> int:
        sql = "SELECT COUNT(*) c FROM memories WHERE status='archived'"
        args: list = []
        if project:
            sql += " AND (project=? OR project='')"
            args.append(project)
        if category:
            sql += " AND category=?"
            args.append(categories.validate(category))
        row = self.conn.execute(sql, args).fetchone()
        return row["c"] if row else 0

    def list_trash(self, limit: int = 50) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM memories WHERE status='trashed' ORDER BY updated_at DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        return [_row_to_dict(r) for r in rows]

    # ---------------- 写 ----------------
    def find_duplicate(
        self,
        content: str,
        *,
        exclude_id: str = "",
        exclude_ids: tuple[str, ...] = (),
        visible: Callable[[dict], bool] | None = None,
    ) -> tuple[dict | None, float]:
        """返回最相似的一条及其相似度。

        两条路径：
          · 归一化后全等 —— 便宜（字符串比较），全表扫一遍也不心疼
          · 模糊相似度   —— 贵（bigram + Dice），库大了先让 BM25 收敛候选集，
                            否则每次写入都是一次全表扫描（实测 500 条约 25ms/条）

        exclude_id / exclude_ids：这些条目不参与判重。改写路径用它排除
        「被改写这条自己取代掉的旧条」——旧条已被它归档、不再注入，
        两者内容相似本来就是改写的目的，拿旧条当拦路虎等于「这条永远改不动」。
        """
        items = self.all_active()
        if visible is not None:
            items = [it for it in items if visible(it)]
        skip = set(exclude_ids)
        if exclude_id:
            skip.add(exclude_id)
        if skip:
            items = [it for it in items if it["id"] not in skip]
        if not items:
            return None, 0.0

        norm = normalize(content)
        for it in items:
            if normalize(it.get("content", "")) == norm:
                return it, 1.0

        candidates = items
        if len(items) > DEDUP_SCAN_LIMIT:
            tokens = tokenize(content)
            # 判重必须看**全部**活跃记忆，包括已被取代的旧结论。
            # rank() 默认 include_superseded=False 是召回侧的正确行为（作废的
            # 结论不该继续冒充现状），但判重问的是「库里有没有长得像的」，
            # 不是「哪条该注入」。沿用默认值会让所有被取代的旧条整体隐身，
            # 重写一条与它们相近的内容就被放行，于是继续堆平行记忆。
            # 实测：203 条库上 20/20 旧条进不了候选，4 对 0.70–0.79 的高相似
            # 条目被漏判；打开后 4/4 重新进候选。
            # weighted=False 同理：候选要按「词面有多像」选，不能按召回加权——
            # 否则又旧又低重要度的真重复被时近性/重要度压出候选，而 always
            # 常驻条无条件置顶、白占席位（零相关也占），两头都在漏判。
            ranked = search.rank(
                items, tokens, limit=DEDUP_CANDIDATES,
                include_superseded=True, weighted=False,
            )
            candidates = [m for m, _ in ranked]
            if not candidates:
                return None, 0.0
            # 补齐：全等检查已过，这里只需保证最高相似度的那条在候选里。
            # BM25 用词频倒排召回，对「换措辞的同义重述」通常能进候选——
            # 它共享实体词；纯虚词构成的短句例外，那种内容判不判重都不重要。

        best, best_sim = None, 0.0
        for it in candidates:
            s = similarity(content, it.get("content", ""))
            if s > best_sim:
                best, best_sim = it, s
        return best, best_sim

    def add(
        self,
        content: str,
        *,
        importance: str = "normal",
        tags: str = "",
        source: str = "unknown",
        agent: str = "unknown",
        session_id: str = "",
        kind: str = "conclusion",
        project: str = "",
        skip_dedup: bool = False,
        supersedes: str = "",
        dedup_visible: Callable[[dict], bool] | None = None,
        evidence: str = "",
        effective_on: str = "",
        category: str = "uncategorized",
        match_uncategorized: bool = False,
    ) -> tuple[dict | None, str]:
        """返回 (记忆, 说明)。判重命中时记忆为 None。

        kind: 三本账（conclusion/process/pitfall），默认结论账。
        project: 项目归属，''=全局（任何项目都能召回）。
        supersedes: 这条新记忆推翻了哪条旧记忆（写入后自动挂取代链）。
        """
        self.last_recurrence = None
        content = (content or "").strip()
        if not content:
            return None, "内容为空，未保存。"
        if len(content) > MAX_CONTENT:
            return None, f"内容过长（{len(content)} 字），上限 {MAX_CONTENT} 字。"
        project = _normalize_project(project)
        if len(project) > 64:
            return None, "项目名过长（上限 64 字）。"
        try:
            category = categories.validate(category)
            evidence_ids = self._evidence_ids(evidence, project, visible=dedup_visible)
            effective_on = _effective_date(effective_on)
        except ValueError as exc:
            return None, str(exc)
        if importance not in VALID_IMPORTANCE:
            importance = "normal"
        if kind not in VALID_KINDS:
            kind = "conclusion"
        if not skip_dedup:
            dup, sim = self.find_duplicate(content, visible=lambda item: (
                (item["category"] == category or (match_uncategorized and item["category"] == "uncategorized"))
                and item["project"] == project
                and (dedup_visible is None or dedup_visible(item))))
            if dup is not None and sim >= DUP_THRESHOLD:
                # 撞上的是一条**踩坑账**：这不是「重复写入」，是「这个坑又被踩了」。
                # 新增一条平行记录毫无价值——两条一模一样的坑只会稀释注意力，
                # 真正该记录的是复发次数和「谁栽过」。
                if (dup.get("kind") or "conclusion") == "pitfall":
                    # 判重有意包含已被取代的旧条（否则改写过的新版会被旧版挡回）。
                    # 但复发计数必须记在链头（当前版本）上：加在不再注入的旧条上，
                    # 这个信号就从召回里消失了。
                    seen = {dup["id"]}
                    while dup.get("superseded_by") and dup["superseded_by"] not in seen:
                        nxt = self.get(dup["superseded_by"])
                        if not nxt:
                            break
                        seen.add(nxt["id"])
                        dup = nxt
                    n, agents = self.record_recurrence(dup, agent=agent, session_id=session_id)
                    self.last_recurrence = {"id": dup["id"], "recurred": n, "agents": agents}
                    return None, (
                        f"这个坑已经记过了（id={dup['id']}），本次计为第 {n} 次复发"
                        f"（栽过的：{'/'.join(agents) or agent}）。未新增重复条目。"
                        f"原记录：{dup['content'][:60]}{'…' if len(dup['content']) > 60 else ''}"
                    )
                note = "（该条已被取代，你可能在推翻自己后来的结论）" if dup.get("superseded_by") else ""
                return None, (
                    f"已存在高度相似记忆（id={dup['id']}，相似度 {sim:.0%}）{note}："
                    f"{dup['content'][:60]}{'…' if len(dup['content']) > 60 else ''}"
                )

        entry = {
            "id": _new_id(),
            "content": content,
            "importance": importance,
            "tags": json.dumps(
                [t.strip() for t in (tags or "").split(",") if t.strip()], ensure_ascii=False
            ),
            "source": (source or "unknown").strip() or "unknown",
            "agent": (agent or "unknown").strip() or "unknown",
            "session_id": session_id or "",
            "kind": kind,
            "project": project,
            "category": category,
            "supersedes": (supersedes or "").strip(),
            "evidence_ids": json.dumps(evidence_ids),
            "effective_on": effective_on,
            "created_at": _now(),
            "updated_at": "",
        }
        self.conn.execute(
            "INSERT INTO memories(id, content, importance, tags, source, agent, session_id, "
            "kind, project, category, supersedes, evidence_ids, effective_on, created_at, updated_at, hits, status) "
            "VALUES(:id,:content,:importance,:tags,:source,:agent,:session_id,"
            ":kind,:project,:category,:supersedes,:evidence_ids,:effective_on,:created_at,:updated_at,0,'active')",
            entry,
        )
        # 永远排除刚写入的这条：满库时绝不允许「写入即被自己淘汰」
        self._enforce_capacity(exclude_ids={entry["id"]})
        saved = self.get(entry["id"])
        msg = f"已保存记忆 {entry['id']}（importance={importance}, kind={kind}）"
        if not supersedes and (category == "progress" or kind == "process"):
            related = self.find_recent_progress(
                content, project=project, exclude_id=entry["id"], visible=dedup_visible,
            )
            if related:
                ids = ", ".join(r["id"] for r in related[:2])
                msg += f"（💡 同项目近期有相近进度 {ids}，若本次是延续更新可用 supersedes 接链减少碎片）"
        return saved, msg

    def find_recent_progress(
        self,
        content: str,
        *,
        project: str = "",
        hours: int = 4,
        exclude_id: str = "",
        min_sim: float = 0.25,
        visible: Callable[[dict], bool] | None = None,
    ) -> list[dict]:
        """找出同项目近几小时内词面相近的进度/过程条目，用于温和提示接取代链。"""
        now = datetime.now().astimezone()
        rows = self.conn.execute(
            "SELECT * FROM memories WHERE status='active' AND superseded_by='' "
            "AND project=? AND (category='progress' OR kind='process') "
            "ORDER BY created_at DESC LIMIT 30",
            (project,),
        ).fetchall()
        matched: list[tuple[float, dict]] = []
        for r in rows:
            item = _row_to_dict(r)
            if item["id"] == exclude_id:
                continue
            if visible is not None and not visible(item):
                continue
            try:
                created = datetime.fromisoformat(item["created_at"])
                if created.tzinfo is None:
                    created = created.replace(tzinfo=now.tzinfo)
                if (now - created).total_seconds() > hours * 3600:
                    continue
            except (KeyError, ValueError, TypeError):
                continue
            s = similarity(content, item.get("content", ""))
            if s >= min_sim:
                matched.append((s, item))
        matched.sort(key=lambda x: x[0], reverse=True)
        return [item for _, item in matched]

    def _evidence_ids(self, raw: str, project: str, *, target: str = "",
                      visible: Callable[[dict], bool] | None = None) -> list[str]:
        if not isinstance(raw, str):
            raise ValueError("来源记忆 ID 必须是逗号分隔的字符串。")
        ids = list(dict.fromkeys(part.strip() for part in raw.split(",") if part.strip()))
        if len(ids) > 20:
            raise ValueError("最多关联 20 条来源记忆。")
        for mid in ids:
            item = self.get(mid)
            if (mid == target or not item or item["status"] != "active" or item["project"] not in ("", project)
                    or (visible is not None and not visible(item))):
                raise ValueError("来源必须是本项目或全局的可读活跃记忆。")
        return ids

    def record_recurrence(
        self, mem: dict, *, agent: str = "unknown", session_id: str = ""
    ) -> tuple[int, list[str]]:
        """记一次「同一个坑又踩了」。返回 (累计复发数, 栽过的 agent 列表)。

        只对踩坑账有意义，别的账本重复写入交给判重去挡。
        在事务内重读最新行，防止两个并发写入互相覆盖复发计数与 agent 名单。
        """
        who = (agent or "unknown").strip() or "unknown"
        with db.transaction(self.conn):
            fresh = self.get(mem["id"]) or mem
            agents = [a for a in (fresh.get("recurred_agents") or []) if str(a).strip()]
            # 原始作者也算「栽过」——第一版是谁写的，本身就是这条坑最重要的归属信息。
            # 只在第一次复发时补上，之后靠下面的去重逻辑保持名单干净。
            for w in (fresh.get("agent") or "", agent or ""):
                w = str(w).strip()
                if w and w.lower() not in {a.lower() for a in agents}:
                    agents.append(w)
            n = int(fresh.get("recurred") or 0) + 1
            self.conn.execute(
                "UPDATE memories SET recurred=?, recurred_agents=?, last_recurred_at=? WHERE id=?",
                (n, json.dumps(agents, ensure_ascii=False), _now(), fresh["id"]),
            )
            audit.log(
                self.conn, "recur",
                agent=who, session_id=session_id, memory_id=fresh["id"],
                detail=f"第 {n} 次复发（栽过：{'/'.join(agents)}）｜{audit.detail(fresh.get('content', ''), 80)}",
            )
        return n, agents

    def update(
        self,
        memory_id: str,
        *,
        content: str | None = None,
        importance: str | None = None,
        tags: str | None = None,
        project: str | None = None,
        evidence: str | None = None,
        effective_on: str | None = None,
        category: str | None = None,
        force_always_retag: bool = False,
        agent: str = "unknown",
        session_id: str = "",
    ) -> tuple[bool, str]:
        """就地改写记忆（校验前置、判重、事务原子更新与审计）。

        tags/project 传 None 表示不改，传空串 "" 表示清空（退回无标签/全局）。
        """
        target = self.get(memory_id)
        if not target:
            return False, f"未找到 id={memory_id} 的记忆。"
        if target.get("status") != "active":
            return False, f"记忆 {memory_id} 当前在回收站，请先恢复后再编辑。"
        try:
            target_category = target["category"] if category is None else categories.validate(category)
        except ValueError as exc:
            return False, str(exc)
        old_content = target.get("content") or ""
        old_project = (target.get("project") or "").strip()
        old_imp = target.get("importance") or "normal"
        target_project = old_project if project is None else _normalize_project(project)

        sets: list[str] = []
        args: list = []
        fields: list[str] = []
        new_content: str | None = None
        new_project: str | None = None

        if content is not None:
            cleaned = content.strip()
            if not cleaned:
                return False, "新内容为空，未改动。"
            if len(cleaned) > MAX_CONTENT:
                return False, f"内容过长（{len(cleaned)} 字），上限 {MAX_CONTENT} 字。"
            if cleaned != old_content:
                # 排除「被这条自己取代掉的旧条」：它们已被这条归档、不再注入，
                # 改写后与旧条相似是改写的本意，不是重复。
                older = self.chain(memory_id).get("older") or []
                dup, sim = self.find_duplicate(
                    cleaned,
                    exclude_id=memory_id,
                    exclude_ids=tuple(o["id"] for o in older),
                    visible=lambda item: item["category"] == target_category and item["project"] == target_project,
                )
                if dup is not None and sim >= DUP_THRESHOLD:
                    return False, f"与其他记忆高度相似（id={dup['id']}，相似度 {sim:.0%}），未更新。"
                sets.append("content=?")
                args.append(cleaned)
                fields.append("内容")
                new_content = cleaned

        if importance is not None and importance != "":
            if importance not in VALID_IMPORTANCE:
                return False, f"无效重要度 '{importance}'，只能是 {VALID_IMPORTANCE}。"
            if importance != old_imp:
                sets.append("importance=?")
                args.append(importance)
                fields.append("重要度")

        if tags is not None:
            parsed_tags = [t.strip() for t in tags.split(",") if t.strip()]
            if parsed_tags != (target.get("tags") or []):
                sets.append("tags=?")
                args.append(json.dumps(parsed_tags, ensure_ascii=False))
                fields.append("标签")

        if project is not None:
            proj = target_project
            if len(proj) > 64:
                return False, "项目名过长（上限 64 字）。"
            if proj != old_project:
                eff_imp = importance if (importance is not None and importance != "") else old_imp
                if eff_imp == "always" and not force_always_retag:
                    return False, "常驻规则（always）修改项目归属等于在其他项目降级红线，需显式强制确认。"
                sets.append("project=?")
                args.append(proj)
                fields.append("项目")
                new_project = proj

        try:
            if evidence is not None or (new_project is not None and target["evidence_ids"]):
                ids = self._evidence_ids(evidence if evidence is not None else ",".join(target["evidence_ids"]),
                                         old_project if new_project is None else new_project, target=memory_id)
                if ids != target["evidence_ids"]:
                    sets.append("evidence_ids=?")
                    args.append(json.dumps(ids))
                    fields.append("来源引用")
            if effective_on is not None:
                day = _effective_date(effective_on)
                if day != target["effective_on"]:
                    prior = self.get(target["supersedes"]) if target["supersedes"] else None
                    successor = self.get(target["superseded_by"]) if target["superseded_by"] else None
                    lower = (prior["effective_on"] or prior["created_at"][:10]) if prior else ""
                    upper = (successor["effective_on"] or successor["created_at"][:10]) if successor else ""
                    effective_day = day or target["created_at"][:10]
                    if ((lower and effective_day < lower) or (upper and effective_day > upper)):
                        return False, "生效日期必须介于前后版本之间。"
                    sets.append("effective_on=?")
                    args.append(day)
                    fields.append("生效日期")
        except ValueError as exc:
            return False, str(exc)

        if target_category != target["category"]:
            sets.append("category=?")
            args.append(target_category)
            fields.append("分类")

        if not sets:
            return True, "没有任何改动。"

        sets.append("updated_at=?")
        new_updated = _now()
        args.append(new_updated)
        args.append(memory_id)
        # 乐观锁：目标行在事务外被读过，若另一个进程（WebUI/CLI）已改过它，
        # updated_at 就对不上，这次更新整体放弃而不是盲覆盖。
        args.append(target.get("updated_at") or "")
        with db.transaction(self.conn):
            cur = self.conn.execute(
                f"UPDATE memories SET {', '.join(sets)} WHERE id=? AND updated_at=?", args
            )
            if not cur.rowcount:
                return False, "这条记忆刚被另一个进程改过（并发冲突），请刷新后重试。"
            if target_category != target["category"]:
                audit.log(self.conn, "categorize", agent=agent, session_id=session_id, memory_id=memory_id,
                          detail=f"{categories.LABELS.get(target['category'], target['category'])} → {categories.LABELS[target_category]}")
                if fields == ["分类"]:
                    return True, f"已将 {memory_id} 归入「{categories.LABELS[target_category]}」。"
            # 改写也要留账，且必须带**旧内容**：改写是「新事实覆盖旧事实」，
            # 旧的那半句消失了才是最该留的一笔（与 retag / supersede 同一口径）。
            if new_project is not None and fields == ["项目"]:
                audit.log(
                    self.conn, "retag", agent=agent, session_id=session_id, memory_id=memory_id,
                    detail=audit.detail(f"{old_project or '全局'} → {new_project or '全局'}", 120),
                )
            else:
                parts = [f"改写{'/'.join(fields)}"]
                if new_content is not None:
                    parts.append(f"旧：{old_content[:60]}")
                    parts.append(f"新：{new_content[:100]}")
                if new_project is not None:
                    parts.append(f"项目：{old_project or '全局'}→{new_project or '全局'}")
                audit.log(
                    self.conn, "write", agent=agent, session_id=session_id, memory_id=memory_id,
                    detail=audit.detail("｜".join(parts), 200),
                )
        return True, f"已更新记忆 {memory_id}（{'/'.join(fields)}）。"

    def categorize(self, ids: list[str], category: str, *, agent: str = "cli") -> int:
        category = categories.validate(category)
        changed = 0
        with db.transaction(self.conn):
            for mid in dict.fromkeys(ids):
                memory = self.get(mid)
                if not memory or memory["status"] != "active":
                    raise ValueError(f"找不到活跃记忆 {mid}。")
                if memory["category"] != category:
                    ok, message = self.update(mid, category=category, agent=agent)
                    if not ok:
                        raise ValueError(message)
                    changed += 1
        return changed

    def category_counts(self) -> dict[str, int]:
        counts = dict.fromkeys(categories.LABELS, 0)
        counts.update((row["category"], row["n"]) for row in self.conn.execute(
            "SELECT category,COUNT(*) AS n FROM memories WHERE status='active' GROUP BY category"))
        return counts

    def link_supersede(self, old_id: str, new_id: str, *, agent: str = "unknown",
                       session_id: str = "") -> tuple[bool, str]:
        """把 old 标记成「已被 new 取代」。

        刻意不删、不撤下旧条：结论被推翻的证据链本身就是记忆的一部分——
        「曾经以为是 A，后来改成 B，因为……」。真删了，下次还会有人（或
        另一个 agent）重新提出 A，而你没有任何依据说它已经被否过。
        召回侧默认过滤 superseded_by 非空的条目，所以作废的结论不会
        继续冒充现状；要考古时用 search --superseded。
        """
        if old_id == new_id:
            return False, "不能用自己取代自己。"
        with db.transaction(self.conn):
            old = self.get(old_id)
            new = self.get(new_id)
            if not old:
                return False, f"未找到被取代的记忆 {old_id}。"
            if not new:
                return False, f"未找到新记忆 {new_id}。"
            if old["category"] != new["category"]:
                return False, "请先把两条记忆归到同一分类，再挂取代链。"
            if new["effective_on"] and new["effective_on"] < (old["effective_on"] or old["created_at"][:10]):
                return False, "新版本的生效日期必须在旧版本生效之后或当天。"
            if old.get("status") != "active":
                return False, f"{old_id} 不在活跃状态（已在回收站），不能挂取代链。"
            if new.get("status") != "active":
                return False, f"{new_id} 不在活跃状态（已在回收站），不能作为取代者。"
            if old.get("superseded_by"):
                return False, (
                    f"{old_id} 已经被 {old['superseded_by']} 取代过了；"
                    f"若要再改一次，请取代 {old['superseded_by']} 这一版。"
                )
            if new.get("supersedes") and new.get("supersedes") != old_id:
                return False, (
                    f"{new_id} 已经取代了 {new['supersedes']}，不能覆盖原有取代关系。"
                )
            # 防成环：若 new 已在 old 的历史链上（或 old 已在 new 的后继链上），
            # 挂链会制造闭环，导致链上所有记忆同时在召回里消失。
            old_chain = self.chain(old_id, max_hops=64)
            if any(m["id"] == new_id for m in old_chain["older"]):
                return False, f"不能形成循环取代链（{new_id} 已是 {old_id} 的前驱版本）。"
            new_chain = self.chain(new_id, max_hops=64)
            if any(m["id"] == old_id for m in new_chain["newer"]):
                return False, f"不能形成循环取代链（{old_id} 已是 {new_id} 的后继版本）。"

            cur = self.conn.execute(
                "UPDATE memories SET superseded_by=?, updated_at=? "
                "WHERE id=? AND superseded_by='' AND status='active'",
                (new_id, _now(), old_id),
            )
            if not cur.rowcount:
                return False, (
                    f"{old_id} 刚被并发操作挂过了链（本次未执行，避免分叉）。"
                    f"请用 chain {old_id} 查看最新那一版，沿链尾继续。"
                )
            self.conn.execute("UPDATE memories SET supersedes=? WHERE id=?", (old_id, new_id))
            audit.log(
                self.conn, "supersede", agent=agent, session_id=session_id, memory_id=old_id,
                detail=f"{old_id} 被 {new_id} 取代｜旧：{audit.detail(old.get('content', ''), 60)}"
                       f"｜新：{audit.detail(new.get('content', ''), 60)}",
            )
        return True, f"已把 {old_id} 标记为被 {new_id} 取代（旧条保留可查，不再注入）。"

    def chain(self, memory_id: str, *, max_hops: int = 20) -> dict:
        """沿取代链往两头追。返回 {"current": 记忆, "older": [...], "newer": [...]}。

        older 是「这条推翻了谁」，newer 是「这条又被谁推翻了」。
        带跳数上限：链是被写坏的（手工改库、循环取代）也不能把进程拖死。
        """
        cur = self.get(memory_id)
        if not cur:
            return {"current": None, "older": [], "newer": []}
        older: list[dict] = []
        seen = {memory_id}
        nxt = cur.get("supersedes") or ""
        while nxt and nxt not in seen and len(older) < max_hops:
            seen.add(nxt)
            item = self.get(nxt)
            if not item:
                break
            older.append(item)
            nxt = item.get("supersedes") or ""
        newer: list[dict] = []
        nxt = cur.get("superseded_by") or ""
        while nxt and nxt not in seen and len(newer) < max_hops:
            seen.add(nxt)
            item = self.get(nxt)
            if not item:
                break
            newer.append(item)
            nxt = item.get("superseded_by") or ""
        return {"current": cur, "older": older, "newer": newer}

    def as_of(self, memory_id: str, day: str) -> dict | None:
        """Return the newest linked decision that had taken effect on the given local date."""
        day = _effective_date(day)
        if not day:
            raise ValueError("请指定要查询的日期（YYYY-MM-DD）。")
        chain = self.chain(memory_id)
        if not chain["current"]:
            return None
        versions = [*reversed(chain["older"]), chain["current"], *chain["newer"]]
        return next((item for item in reversed(versions) if (item["effective_on"] or item["created_at"][:10]) <= day), None)

    def archive(
        self, memory_id: str, *, agent: str = "unknown", session_id: str = "", reason: str = "",
    ) -> tuple[bool, str]:
        """把热记忆安全移入冷归档（不删除、不进回收站，随时可查回/回温）。"""
        with db.transaction(self.conn):
            mem = self.get(memory_id)
            if not mem:
                return False, f"未找到 id={memory_id} 的记忆。"
            if mem["status"] == "archived":
                return False, f"记忆 {memory_id} 已在冷归档中。"
            if mem["status"] != "active":
                return False, f"记忆 {memory_id} 当前状态为 {mem['status']}，不可归档。"
            if mem.get("importance") == "always":
                return False, f"常驻红线 {memory_id}（importance=always）不允许冷归档。"
            self.conn.execute(
                "UPDATE memories SET status='archived', updated_at=? WHERE id=?", (_now(), memory_id)
            )
            note = f"｜原因：{reason.strip()[:120]}" if (reason or "").strip() else ""
            audit.log(
                self.conn, "archive", agent=agent, session_id=session_id, memory_id=memory_id,
                detail=f"移入冷归档{note}｜{audit.detail(mem.get('content', ''), 80)}",
            )
        return True, f"已将 {memory_id} 移入冷归档（不占热库配额，搜索冷库随时可查，可用 unarchive 回温）。"

    def unarchive(
        self, memory_id: str, *, agent: str = "unknown", session_id: str = "",
    ) -> tuple[bool, str]:
        """把冷归档记忆回温到热库。"""
        with db.transaction(self.conn):
            mem = self.get(memory_id)
            if not mem or mem["status"] != "archived":
                return False, f"冷归档中未找到 id={memory_id}。"
            self.conn.execute(
                "UPDATE memories SET status='active', updated_at=? WHERE id=?", (_now(), memory_id)
            )
            self._enforce_capacity(exclude_ids={memory_id})
            audit.log(
                self.conn, "unarchive", agent=agent, session_id=session_id, memory_id=memory_id,
                detail=f"从冷归档回温至热库｜{audit.detail(mem.get('content', ''), 80)}",
            )
        return True, f"已将 {memory_id} 从冷归档回温至热库。"

    def delete(self, memory_id: str, *, reason: str = "manual") -> tuple[bool, str]:
        if not self.get(memory_id):
            return False, f"未找到 id={memory_id} 的记忆。"
        self.conn.execute(
            "UPDATE memories SET status='trashed', updated_at=? WHERE id=?", (_now(), memory_id)
        )
        return True, f"已删除 {memory_id}（进入回收站，可用 restore 找回）。"

    def restore(self, memory_id: str) -> tuple[bool, str]:
        row = self.conn.execute(
            "SELECT * FROM memories WHERE id=? AND status IN ('trashed', 'archived')", (memory_id,)
        ).fetchone()
        if not row:
            return False, f"回收站或冷归档中未找到 id={memory_id}。"
        self.conn.execute(
            "UPDATE memories SET status='active', updated_at=? WHERE id=?", (_now(), memory_id)
        )
        # 排除刚恢复的这条：不排除的话，它（旧、命中 0）恰好是最先被重新沉降的，
        # 函数却会返回「已恢复」。
        self._enforce_capacity(exclude_ids={memory_id})
        src = "冷归档" if row["status"] == "archived" else "回收站"
        return True, f"已从{src}恢复记忆 {memory_id}。"

    def wipe(self, *, agent: str = "", source: str = "", hard: bool = False) -> tuple[int, str]:
        """抹除某个来源/agent 的全部记忆——「把某段过去删干净」。

        hard=False 进回收站（可恢复）；hard=True 连同回收站与派生内容一起删除。
        """
        if not agent and not source:
            return 0, "必须指定 agent 或 source。"
        filters = [] if hard else ["status IN ('active', 'archived')"]
        args: list = []
        if agent:
            filters.append("agent=?")
            args.append(agent)
        if source:
            filters.append("source=?")
            args.append(source)
        where = "WHERE " + " AND ".join(filters)
        if hard:
            nested = self.conn.in_transaction
            with db.transaction(self.conn):
                ids = {r["id"] for r in self.conn.execute(f"SELECT id FROM memories {where}", args)}
                if not ids:
                    return 0, "没有匹配的记忆。"
                cleared, digests = self._erase(ids)
                audit.log(
                    self.conn, "purge",
                    detail=f"hard wipe agent={agent} source={source} n={len(ids)}",
                )
                self._log_erasure(cleared, digests)
            if not nested:
                try:
                    self.conn.execute("VACUUM")
                except sqlite3.OperationalError:
                    # 别的进程（hook/MCP/审计台）还持有读事务时会锁库。
                    # 删除与审计已经提交，VACUUM 只是回收磁盘空间，失败不该中断收尾。
                    return len(ids), (
                        f"已彻底删除 {len(ids)} 条记忆（不可恢复）。"
                        "（VACUUM 未执行：数据库正被其它进程占用，空间暂未回收）"
                    )
            return len(ids), f"已彻底删除 {len(ids)} 条记忆（不可恢复）。"
        n = self.conn.execute(
            f"UPDATE memories SET status='trashed', updated_at=? {where}", [_now()] + args
        ).rowcount
        if not n:
            return 0, "没有匹配的活跃记忆。"
        return n, f"已抹除 {n} 条记忆（可恢复）。"

    def _erase(self, ids: set[str]) -> tuple[int, int]:
        from . import digest

        digests = digest.forget_memories(self.conn, ids)
        # 在物理删除前收集被删记忆的正文摘录，用来同步清理早期无 memory_id 的
        # 待定区审计（stage / write_triage_stage）里残留的内容碎片。
        staged_needles: dict[str, set[str]] = {}
        for mid in ids:
            row = self.conn.execute(
                "SELECT session_id, content FROM memories WHERE id=?", (mid,),
            ).fetchone()
            if row and row["content"]:
                sid = row["session_id"] or ""
                c = row["content"].strip()
                needles = {c[:80], c[:120], audit.detail(c, 80), audit.detail(c, 120)}
                staged_needles.setdefault(sid, set()).update(n for n in needles if n)

        # Older supersede events include both excerpts but index only the old ID.
        related = []
        for row in self.conn.execute("SELECT seq, memory_id, detail FROM audit_log "
                                     "WHERE event='supersede' AND detail<>''"):
            prefix = f"{row['memory_id']} 被 "
            new_id, sep, _ = row["detail"].removeprefix(prefix).partition(" 取代｜旧：")
            if row["detail"].startswith(prefix) and sep and new_id in ids and row["memory_id"] not in ids:
                related.append((row["seq"],))
        if staged_needles:
            for row in self.conn.execute(
                "SELECT seq, session_id, detail FROM audit_log "
                "WHERE event IN ('stage','write_triage_stage','write_blocked') "
                "AND memory_id='' AND detail<>''"
            ):
                needles = staged_needles.get(row["session_id"] or "") or set()
                if any(n in row["detail"] for n in needles):
                    related.append((row["seq"],))
        cleared = self.conn.executemany("UPDATE audit_log SET detail='' WHERE seq=?", related).rowcount
        self.conn.executemany(
            "DELETE FROM settings WHERE key IN (?, ?)",
            ((row[0], "af:" + row[0].partition(":")[2]) for row in self.conn.execute(
                "SELECT key, value FROM settings WHERE key GLOB 'af_answer:*'"
            ).fetchall() if row[1] in ids),
        )
        params = [(mid,) for mid in ids]
        cleared += self.conn.executemany(
            "UPDATE audit_log SET detail='' WHERE memory_id=? AND detail<>''", params,
        ).rowcount
        # 清理悬空取代链指针：被删掉的条目不应继续让前驱永久处于「已作废」状态。
        self.conn.executemany("UPDATE memories SET superseded_by='' WHERE superseded_by=?", params)
        self.conn.executemany("UPDATE memories SET supersedes='' WHERE supersedes=?", params)
        for row in self.conn.execute("SELECT * FROM memories WHERE evidence_ids<>'[]'").fetchall():
            item = _row_to_dict(row)
            retained = [mid for mid in item["evidence_ids"] if mid not in ids]
            if retained != item["evidence_ids"]:
                self.conn.execute("UPDATE memories SET evidence_ids=? WHERE id=?", (json.dumps(retained), item["id"]))
        audit.forget_turn_items(self.conn, ids)
        for row in self.conn.execute("SELECT key, value FROM settings WHERE key GLOB 'staged:*'").fetchall():
            try:
                staged = json.loads(row["value"])
            except ValueError:
                continue
            if not isinstance(staged, list):
                continue
            changed = False
            for item in staged:
                if isinstance(item, dict) and isinstance(item.get("evidence"), str):
                    retained = ",".join(mid for mid in item["evidence"].split(",") if mid.strip() not in ids)
                    if retained != item["evidence"]:
                        item["evidence"] = retained
                        changed = True
            if changed:
                db.set_setting(self.conn, row["key"], json.dumps(staged, ensure_ascii=False))
        self.conn.executemany("DELETE FROM memories WHERE id=?", params)
        return cleared, digests

    def _log_erasure(self, cleared: int, digests: int, memory_id: str = "", agent: str = "unknown") -> None:
        if cleared or digests:
            audit.log(
                self.conn, "redacted", agent=agent, memory_id=memory_id,
                detail=f"清空 {cleared} 条审计详情，重建或清除 {digests} 份沉淀，不可恢复",
            )

    def purge(self, memory_id: str, *, agent: str = "unknown") -> tuple[bool, str]:
        """彻底删除单条记忆及其派生内容，不可恢复。"""
        with db.transaction(self.conn):
            if not self.get(memory_id):
                return False, f"未找到 id={memory_id} 的记忆。"
            cleared, digests = self._erase({memory_id})
            audit.log(self.conn, "purge", agent=agent, memory_id=memory_id, detail="彻底删除单条记忆")
            self._log_erasure(cleared, digests, memory_id, agent=agent)
        return True, f"已彻底删除 {memory_id}（不可恢复）。"

    def _enforce_capacity(self, *, exclude_ids: set[str] | None = None) -> int:
        """热库超容量时自动沉降到冷归档（archived），绝不扔进回收站。

        三条保护边界：
          1. 已被取代的历史条目（superseded_by!=''）不占热库配额、也不被沉降，
             保留完整证据链且不再挤走活记忆。
          2. always 常驻红线永不沉降，exclude_ids（刚写入/刚恢复的条目）永不自杀。
          3. 近 EVICT_GRACE_DAYS 天（默认 14 天）新写入的记忆优先受保护，
             沉降顺序：非新写 → 低重要度 → 少命中 → 更旧。
        """
        cap = self.capacity()
        total = self.conn.execute(
            "SELECT COUNT(*) c FROM memories WHERE status='active' AND superseded_by=''"
        ).fetchone()["c"]
        if total <= cap:
            return 0
        overflow = total - cap
        evicted = 0
        evicted_ids: list[str] = []
        excluded = exclude_ids or set()
        order = {
            "always": -1,
            "critical": 0, "high": 1, "normal": 2, "low": 3,
        }
        now = datetime.now().astimezone()

        def _is_fresh(created_raw: str) -> bool:
            if EVICT_GRACE_DAYS <= 0:
                return False
            try:
                created = datetime.fromisoformat(created_raw)
                if created.tzinfo is None:
                    created = created.replace(tzinfo=now.tzinfo)
                return (now - created).total_seconds() < EVICT_GRACE_DAYS * 86400
            except (TypeError, ValueError):
                return False

        rows = self.conn.execute(
            "SELECT id, importance, hits, created_at FROM memories "
            "WHERE status='active' AND superseded_by=''"
        ).fetchall()
        ranked = sorted(
            rows,
            key=lambda r: (
                _is_fresh(r["created_at"]),
                -order.get(r["importance"], 9),
                r["hits"],
                r["created_at"],
            ),
        )
        for r in ranked:
            if evicted >= overflow:
                break
            if r["id"] in excluded:
                continue
            if r["importance"] == "always":
                continue
            self.conn.execute(
                "UPDATE memories SET status='archived', updated_at=? WHERE id=?", (_now(), r["id"])
            )
            evicted += 1
            evicted_ids.append(r["id"])
        if evicted_ids:
            # 容量沉降是「系统自动把热记忆移入冷归档」，必须留账
            audit.log(
                self.conn, "evict",
                detail=f"热库沉降 {evicted} 条至冷归档: {' '.join(evicted_ids)}"[:200],
            )
        return evicted

    def promote_repeated(self, *, min_hits: int = 5, min_sessions: int = 3, dry_run: bool = False) -> dict:
        """晋级：反复被用到的「过程账」升格为「结论账」（v2 §3.7）。

        为什么是过程账先晋级：过程账记的是「当时怎么想的」，本来只在特定场合
        有用；但如果它被三个以上不同会话反复命中，说明它已经不是过程，而是
        这个人稳定依赖的结论——只是当初写的时候还不知道。

        阈值刻意保守（≥5 次召回 + ≥3 个不同会话）。放宽到 2 次就会把偶然
        重提的中间稿当成定论，那比不晋级更糟：错误的东西一旦挂上「结论」的
        名义，后面所有 agent 都会照着它做。

        只升不降、不删除——降级和遗忘交给时间衰减，改 kind 是「承认它的地位
        变了」，不是清理动作。
        """
        rows = self.conn.execute(
            "SELECT m.id, m.content, m.hits FROM memories m "
            "WHERE m.status='active' AND m.kind='process' AND m.superseded_by='' "
            "  AND m.hits >= ?",
            (max(1, int(min_hits)),),
        ).fetchall()
        promoted: list[dict] = []
        for r in rows:
            n_sessions = self.conn.execute(
                "SELECT COUNT(DISTINCT session_id) c FROM audit_log "
                "WHERE memory_id=? AND event IN ('recall','mcp_read') AND session_id<>''",
                (r["id"],),
            ).fetchone()["c"]
            if n_sessions < min_sessions:
                continue
            promoted.append({"id": r["id"], "hits": r["hits"], "sessions": n_sessions,
                             "content": r["content"]})
            if dry_run:
                continue
            self.conn.execute(
                "UPDATE memories SET kind='conclusion', updated_at=? WHERE id=?",
                (_now(), r["id"]),
            )
            audit.log(
                self.conn, "kind_promote", memory_id=r["id"],
                detail=f"过程账晋级为结论账（召回 {r['hits']} 次 / {n_sessions} 个会话）"
                       f"｜{audit.detail(r['content'], 80)}",
            )
        return {"candidates": promoted, "promoted": 0 if dry_run else len(promoted)}

    def decay_report(self, *, floor: float = 0.4) -> dict:
        """衰减体检：哪些记忆已经掉到分数地板附近（= 事实上快被忘了）。

        只报告不处理。遗忘该不该发生要人拍板——算法偷偷决定「这条不重要」，
        和它偷偷删掉一样危险。
        """
        from . import search as search_mod

        now = datetime.now().astimezone()
        faded: list[dict] = []
        for m in self.all_active():
            if m.get("superseded_by"):
                continue
            try:
                created = datetime.fromisoformat(m["created_at"])
                if created.tzinfo is None:
                    created = created.replace(tzinfo=now.tzinfo)
                age = max(0.0, (now - created).total_seconds() / 86400)
            except (KeyError, ValueError, TypeError):
                continue
            level = m.get("importance", "normal")
            if level in ("always", "critical"):
                continue
            half = (
                search_mod.EPHEMERAL_HALF_LIFE
                if search_mod.has_time_anchor(m.get("content", ""))
                else search_mod.FACTUAL_HALF_LIFE
            ) * search_mod.IMPORTANCE_DECAY.get(level, 1.0)
            recency = max(0.35, 1.0 - age / half)
            if recency <= floor + 0.05:
                faded.append({
                    "id": m["id"], "recency": round(recency, 2),
                    "age_days": int(age), "importance": level,
                    "kind": m.get("kind") or "conclusion",
                    "content": m.get("content", ""),
                })
        faded.sort(key=lambda x: x["recency"])
        return {"floor": floor, "faded": faded}

    # ---------------- 统计 ----------------
    def stats(self) -> dict:
        active = self.conn.execute(
            "SELECT COUNT(*) c FROM memories WHERE status='active'"
        ).fetchone()["c"]
        archived = self.conn.execute(
            "SELECT COUNT(*) c FROM memories WHERE status='archived'"
        ).fetchone()["c"]
        trashed = self.conn.execute(
            "SELECT COUNT(*) c FROM memories WHERE status='trashed'"
        ).fetchone()["c"]
        by_imp = {
            r["importance"]: r["n"]
            for r in self.conn.execute(
                "SELECT importance, COUNT(*) n FROM memories WHERE status='active' GROUP BY importance"
            ).fetchall()
        }
        by_agent = {
            r["agent"]: r["n"]
            for r in self.conn.execute(
                "SELECT agent, COUNT(*) n FROM memories WHERE status='active' GROUP BY agent"
            ).fetchall()
        }
        by_kind = {
            r["kind"]: r["n"]
            for r in self.conn.execute(
                "SELECT kind, COUNT(*) n FROM memories WHERE status='active' GROUP BY kind"
            ).fetchall()
        }
        superseded = self.conn.execute(
            "SELECT COUNT(*) c FROM memories WHERE status='active' AND superseded_by<>''"
        ).fetchone()["c"]
        recurred = self.conn.execute(
            "SELECT COUNT(*) c, COALESCE(SUM(recurred), 0) s FROM memories "
            "WHERE status='active' AND kind='pitfall' AND recurred>0"
        ).fetchone()
        return {
            "active": active,
            "live_active": max(0, active - superseded),
            "capacity": self.capacity(),
            "archived": archived,
            "trashed": trashed,
            "by_importance": by_imp,
            "by_agent": by_agent,
            "by_kind": by_kind,
            "superseded": superseded,
            "recurring_pitfalls": recurred["c"],
            "recurrence_total": recurred["s"],
            "home": str(db.home_dir()),
        }


def open_store(conn: sqlite3.Connection | None = None) -> tuple[sqlite3.Connection, MemoryStore]:
    c = conn or db.connect()
    return c, MemoryStore(c)


def format_hits(
    top: list[tuple[dict, float]], preview: bool = True, preview_len: int = PREVIEW_LEN,
    *, show_successor: bool = True,
) -> str:
    """把检索结果渲染成给 agent 看的文本。

    preview_len：截断长度（默认 PREVIEW_LEN）。注入侧按它扣预算，
    渲染与扣账必须用同一个数，否则「付全文的钱、给预览的货」。
    """
    if not top:
        return "没有找到相关记忆。"
    lines = [f"找到 {len(top)} 条相关记忆："]
    for mem, sc in top:
        text = mem["content"]
        if preview and len(text) > preview_len:
            text = text[:preview_len] + f"…（共 {len(text)} 字）"
        # 类型只在非默认值时显式标注：结论账占绝大多数，人人都标一遍等于噪音
        kind = mem.get("kind") or "conclusion"
        kind_note = f"类型={KIND_LABELS.get(kind, kind)}, " if kind != "conclusion" else ""
        extra = ""
        if kind == "pitfall" and int(mem.get("recurred") or 0) > 0:
            agents = mem.get("recurred_agents") or []
            who = "/".join(agents) if isinstance(agents, list) else str(agents)
            extra = f"⚠️ 已复发 {mem['recurred']} 次（栽过：{who}）, "
        if mem.get("status") == "archived":
            extra += "🧊 冷归档, "
        if mem.get("superseded_by") and show_successor:
            extra += f"⛔ 已被 {mem['superseded_by']} 取代（仅存档）, "
        if mem.get("category") in categories.LABELS and mem["category"] != "uncategorized":
            extra += f"分类={categories.LABELS[mem['category']]}, "
        lines.append(
            f"- [{mem['id']}] ({mem.get('created_at', '?')[:10]}, "
            f"{kind_note}{extra}"
            f"重要度={mem.get('importance', 'normal')}, "
            f"来自={mem.get('agent', 'unknown')}, "
            f"相关分={sc:.2f}) {text}"
        )
    return "\n".join(lines)
