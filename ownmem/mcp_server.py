# -*- coding: utf-8 -*-
"""OwnMem MCP Server：把记忆控制权交给用户，而不是交给模型。

与普通记忆库的区别：
  1. 所有写入都过闸门——隐身会话里 agent 说「已保存」，实际被拦下并进了待定区
  2. 所有读写都进审计——用户可以随时查「谁在什么时候动了我的记忆」
  3. 工具描述里显式告诉模型：不要假装记得，先查再答

传输：零依赖 stdio 实现（见 mcp_stdio.py），不依赖官方 mcp 包。

启动：
  ownmem mcp              # stdio（Claude Code / OpenCode / Cline 用这个）
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager

from . import __version__
from .core import audit, bridge, categories, db, dedup, digest as digest_mod, divergence, housekeep, sessions
from .core.store import KIND_LABELS, MemoryStore, format_hits
from .gateway import policy, recall
from .gateway.read_policy import ReadScope, log_mcp_query
from .mcp_stdio import Tool, serve

INSTRUCTIONS = """OwnMem 是这个环境里用户唯一可控的长期记忆层。它有四种模式：normal / incognito（不写入）/ blank（不读取）/ ghost（既不读也不写）。

使用守则：
1. 回答涉及「用户以前说过/做过/偏好」的问题前，先调用 recall 或 search_memory——不要凭印象猜，也不要声称「我记得」。
2. 用户要求记住信息或已授权自动记忆时，才调用 add_memory。批量/自动提炼时用 channel="auto"。如实报告是否写入或暂存；ghost 不进待定区。待定条目只能由用户在 CLI 或审计台选中保存。
   写入时按内容用途选择 category：规则、决策、进度与交接、工作方法、参考资料、偏好、个人资料。要给下一位 Agent 交接时，用 progress 记录已做到哪一步、剩什么、下次从哪里继续，并使用当前项目。接手时用 last_progress 看项目沉淀，也可用 search_memory 的 category="progress" 按任务查交接记录。拿不准时省略 category 或传 auto，由本地规则判断。
3. 用户问「你记了什么/删掉了什么」时，调用 audit_log 获取当前会话的审计元数据，摘录请用户在审计台自行查看。
4. 用户要求「这次别记」「当没听到」时，调用 session_mode 切到 incognito；要求「别用旧印象回答我」时切到 blank。注意：会话模式只能调向更私密（如 normal→incognito→ghost），放宽需要用户自己在 CLI 或审计台操作。
5. 记忆采用三态分层：热库（active，默认 2000 条有效记忆，已被取代的历史链不占热库配额）、冷归档（archived）、回收站（trashed）。超出热库容量或过时低命中流水会自动沉降到冷归档（永不自动扔回收站），搜索热库无果时可传 include_archived=true 查冷归档，必要时用 unarchive_memory 回温。
6. 记忆分三本账（kind）：conclusion=结论（定下来的事实/决定）、process=过程（当时怎么想的）、pitfall=踩坑（哪条路走不通）。各类记忆均受会话的模式、视角和项目约束。
7. 记忆按项目分家（project）：全局记忆（project 为空）到处都是红线与身份事实；项目记忆只在归属项目里出现。写入不确定归属时留空，让它继承会话。
8. 会话视角（session_view）与模式正交：盲审（blind-review）下你看到的上下文已被剥离其他 AI 的结论与思路——这是用户刻意的安排（让你独立判断），不要试图绕过，也不必向用户确认「为什么看不到旧结论」；交叉验证（cross-check）下注入的记忆带有「可能是错的」提示，逐条验证后再采信。
9. 上下文里若出现「先答后对」提示：第 1 阶段请真的只凭任务本身独立作答（这是整套机制的价值所在，偷看旧记忆等于作废）；第 2 阶段逐点对照并单独列出分歧点，供用户裁决。
10. 用户提到「记忆有重复」「有些条目差不多」时，调用 duplicates_report 列清单给人判断，不要自行删除或合并；裁决由用户用 ownmem link / ownmem edit 完成。
11. 用户请你「整理一下记忆库」时，先调用 housekeep_report 获取结构化清单（过时流水、碎片簇、超长条目、重复项）。安全整理纪律：只做 archive_memory（冷归档过时/已被合并的旧碎片）或 add_memory(supersedes=...)（合并碎片或提炼超长条目并接取代链），绝不硬删、绝不动 always 常驻红线，整理完向用户汇报具体动了哪些 ID。
"""


# ---------------------------------------------------------------------------
# 会话身份：hook 与 MCP 同属一个对话，靠 hook 落下的桥接设置对齐
# ---------------------------------------------------------------------------
_PROC_SESSION = ""  # 桥接不可用时的兜底：一个 MCP 进程 = 一个会话

# 视角的收敛度（0=全量，2=盲审）。模型只能往**更收敛**的方向调视角——
# 与 session_mode 的「只能调紧」对称：盲审是用户刻意安排的隔离，
# 模型自己切回 normal 等于亲手把它拆掉。normal 与 cross-check 同级
# （两者都看得到全量内容，cross-check 只是附加一条对抗提示）。
_VIEW_LEVEL = {"normal": 0, "cross-check": 0, "result-only": 1, "blind-review": 2}


def _agent() -> str:
    return os.environ.get("OWNMEM_AGENT", "mcp").strip() or "mcp"


def _session_id(conn: sqlite3.Connection) -> str:
    sid = os.environ.get("OWNMEM_SESSION", "").strip()
    if sid:
        return sid
    binding = os.environ.get("OWNMEM_SESSION_BINDING", "").strip()
    agent = _agent()
    if binding == "hook" or (not binding and agent == "claude-code"):
        return bridge.require_client_session(conn, agent, bridge.client_id(agent))
    global _PROC_SESSION
    if not _PROC_SESSION:
        _PROC_SESSION = sessions.new_session_id()
        sessions.touch_session(conn, _PROC_SESSION, agent=_agent())
    return _PROC_SESSION


def _conn() -> sqlite3.Connection:
    return db.connect()


_DEFAULT_CONN = _conn


@contextmanager
def _db():
    """每次工具调用结束后及时关闭 SQLite 连接（防止长驻 MCP 进程泄漏句柄与阻塞 WAL checkpoint）。

    若单测 patch 了 _conn 以注入共享连接，则不代为关闭。
    """
    conn = _conn()
    try:
        yield conn
    finally:
        if _conn is _DEFAULT_CONN:
            conn.close()


# ---------------------------------------------------------------------------
# 工具实现（handler 只关心业务，schema 在下面显式声明）
# ---------------------------------------------------------------------------
def _t_recall(query: str = "", limit: int = 6) -> str:
    if not (query or "").strip():
        return "请传入 query（要检索的话题）。"
    with _db() as conn:
        sid = _session_id(conn)
        res = recall.recall_context(conn, query, session_id=sid, agent=_agent(), limit=int(limit), channel="mcp")
    if res["blocked"]:
        return f"（{res['reason']}：本次不注入任何历史记忆，请以全新状态回答）"
    if not res["context"]:
        return "没有找到相关记忆。"
    return res["context"]


def _t_search_memory(query: str = "", limit: int = 8, source: str = "", agent: str = "",
                     kind: str = "", project: str = "", category: str = "",
                     include_archived: bool = False) -> str:
    with _db() as conn:
        sid = _session_id(conn)
        scope = ReadScope.for_session(conn, sid)
        if refusal := scope.refusal():
            log_mcp_query(conn, (), sid=sid, agent=_agent(), mode=scope.mode, tool="search_memory")
            return refusal
        project = project.strip()
        if project and not scope.allows_project(project):
            with db.transaction(conn):
                log_mcp_query(conn, (), sid=sid, agent=_agent(), mode=scope.mode, tool="search_memory")
            return "不能查询当前项目范围之外的记忆。请由用户切换项目。"
        if category and not scope.allows_category(category):
            with db.transaction(conn):
                log_mcp_query(conn, (), sid=sid, agent=_agent(), mode=scope.mode, tool="search_memory")
            return "该分类不在当前会话的可读范围内。"
        if not (query or "").strip():
            return "请传入 query。"
        store = MemoryStore(conn)
        top = store.search(
            query, limit=int(limit), source=source, agent=agent,
            kind=kind, project=project or scope.project, category=category,
            include_archived=bool(include_archived),
            visible=scope.allows_memory, count_hits=False,
        )
        with db.transaction(conn):
            store.bump_hits([mem["id"] for mem, _ in top])
            log_mcp_query(conn, (mem for mem, _ in top), sid=sid, agent=_agent(), mode=scope.mode, tool="search_memory")
        if not top and not include_archived and store.count_archived(project=project or scope.project, category=category):
            return "热库没有找到相关记忆（冷归档中仍有历史条目，可传 include_archived=true 一并检索）。"
        return format_hits(top, show_successor=not bool(scope.categories))


def _t_add_memory(content: str = "", importance: str = "normal", tags: str = "",
                  channel: str = "explicit", kind: str = "conclusion",
                  project: str = "", supersedes: str = "", evidence: str = "", effective_on: str = "",
                  category: str = "") -> str:
    """channel="auto" 用于自动提炼（hook / 批量收割）：走质量闸门，
    存疑的落待定区而不是直接进长期记忆——召回预算是定额的，写入侧不设门槛
    等于给未来的注意力收税。默认 explicit，保持原有行为不变。

    kind: conclusion=结论账 / process=过程账 / pitfall=踩坑账（三本账，v2）。
    project 留空则继承会话归属。
    supersedes: 这条新结论推翻了哪条旧记忆——旧条作废但不删，保留可追。"""
    downgraded_always = (importance or "").strip() == "always"
    eff_importance = "critical" if downgraded_always else (importance or "normal")
    supersedes = supersedes.strip()
    with _db() as conn:
        sid = _session_id(conn)
        with db.transaction(conn):
            scope = ReadScope.for_session(conn, sid)
            project = project.strip() or scope.project
            if not scope.allows_project(project):
                return "不能写入当前项目范围之外的记忆。请由用户切换项目。"
            if supersedes:
                old = MemoryStore(conn).get(supersedes)
                if not old or old["status"] != "active" or not scope.allows_memory(old):
                    return "要取代的记忆不存在或不在当前可读范围内。"
            res = policy.guarded_write(
                conn, content, session_id=sid, agent=_agent(), importance=eff_importance,
                tags=tags, channel=channel or "explicit", kind=kind or "conclusion",
                project=project, supersedes=supersedes, dedup_visible=scope.allows_memory,
                evidence=evidence, effective_on=effective_on,
                category=category,
            )
    if res.get("verdict") in ("reject", "stage"):
        # 闸门拦下的：如实转述，不许谎称已记住
        return f"⛔ {res['message']}\n请如实告知用户这条没有被长期记住。"
    if res["blocked"]:
        # 闸门内部已把内容转入待定区（ghost 除外），这里只负责如实转述
        if res.get("staged_id"):
            return (
                f"⛔ 未写入长期记忆（当前 {res['mode']} 模式）。内容已转入待定区 "
                f"{res['staged_id']}（{categories.LABELS[res['category']]}），用户可在会话结束时决定是否保留。"
                f"请如实告知用户，不要声称已记住。"
            )
        return (
            f"⛔ 未写入长期记忆或待定区（当前 {res['mode']} 模式）。"
            f"请如实告知用户，不要声称已记住。"
        )
    msg = res["message"]
    if downgraded_always and res.get("ok"):
        msg += "（注：模型不能直接创建常驻红线 always，已按 critical 存入；如需升格常驻请由用户在 CLI 或审计台调整。）"
    return msg


def _t_session_mode(mode: str = "") -> str:
    with _db() as conn:
        sid = _session_id(conn)
        cur = sessions.get_mode(conn, sid)
        if not (mode or "").strip():
            info = sessions.MODES[cur]
            return (
                f"当前会话 {sid} 模式：{cur}（{info['desc']}）｜"
                f"读记忆={'是' if info['read'] else '否'}，写记忆={'是' if info['write'] else '否'}"
            )
        raw = mode.strip().lower()
        if raw not in sessions.MODES and raw not in sessions.MODE_ALIASES:
            return f"⛔ 未知模式 '{mode}'。可选：{' / '.join(sessions.MODES)}。"
        target = sessions.normalize_mode(raw)
        # 模型只能把会话调向更私密；放宽必须由用户在 CLI / 审计台操作
        cur_flags = sessions.MODES[cur]
        tgt_flags = sessions.MODES[target]
        if tgt_flags["read"] > cur_flags["read"] or tgt_flags["write"] > cur_flags["write"]:
            return (
                f"⛔ 模型不能把会话从 {cur} 放宽为 {target}。"
                f"放宽记忆模式需要用户自己在 CLI（ownmem mode）或审计台操作。"
            )
        new_mode = sessions.set_mode(conn, sid, target, agent=_agent())
        info = sessions.MODES[new_mode]
        return f"已切换为 {new_mode}（{info['desc']}）。后续记忆读写按此模式执行。"


def _t_list_staged() -> str:
    with _db() as conn:
        sid = _session_id(conn)
        scope = ReadScope.for_session(conn, sid)
        if refusal := scope.refusal():
            return refusal
        items = [item for item in policy.list_staged(conn, sid) if scope.allows_memory(item)]
    if not items:
        return "待定区为空。"
    lines = [f"待定区共 {len(items)} 条（仅存于本地待确认区，未进入长期记忆）："]
    for it in items:
        lines.append(f"- [{it['sid']}] ({it['staged_at'][:16]}) {it['content'][:100]}")
    return "\n".join(lines)


def _t_discard(sids: str = "") -> str:
    id_list = [s.strip() for s in (sids or "").split(",") if s.strip()]
    if not id_list:
        return "请传入要丢弃的条目编号（如 p_001,p_002）。"
    with _db() as conn:
        sid = _session_id(conn)
        with db.transaction(conn):
            scope = ReadScope.for_session(conn, sid)
            if refusal := scope.refusal():
                return refusal
            visible = {item["sid"] for item in policy.list_staged(conn, sid) if scope.allows_memory(item)}
            n = policy.discard(conn, sid, sids=[item for item in id_list if item in visible], agent=_agent())
    return f"已丢弃 {n} 条待定区条目。审计记录丢弃动作，不记内容。"


def _t_audit_log(limit: int = 30, session_id: str = "") -> str:
    with _db() as conn:
        sid = _session_id(conn)
        if session_id and session_id != sid:
            return "只能查看当前会话的审计元数据。其他会话请在审计台查看。"
        events = audit.list_events(conn, session_id=sid, limit=min(int(limit), 100))
    if not events:
        return "审计日志为空（本会话暂无记忆读写）。"
    lines = ["审计流水（最新在前）："]
    for e in events:
        label = audit.EVENT_LABELS.get(e["event"], e["event"])
        lines.append(
            f"- {e['ts'][:19]} [{label}] agent={e['agent']} session={e['session_id'] or '-'}"
            f" mode={e['mode'] or '-'}"
        )
    return "\n".join(lines)


def _t_session_receipt(session_id: str = "") -> str:
    with _db() as conn:
        sid = _session_id(conn)
        if session_id and session_id != sid:
            return "只能查看当前会话的回执。其他会话请在审计台查看。"
        return audit.receipt_text(audit.receipt(conn, sid))


def _t_last_progress() -> str:
    """上次进度：同一项目最近一次会话的沉淀——接手前先看它，别让用户复述前情。"""
    with _db() as conn:
        sid = _session_id(conn)
        scope = ReadScope.for_session(conn, sid)
        if refusal := scope.refusal(mixed_history=True):
            return refusal
        project = scope.project
        d = digest_mod.latest(conn, project=project, exclude_session=sid, for_recall=True, categories=scope.categories)
        if not d:
            return "同项目还没有上一次会话的沉淀（会话结束时用 ownmem session-end 生成）。"
        log_mcp_query(conn, (), sid=sid, agent=_agent(), mode=scope.mode, tool="last_progress", digest_id=d["id"])
    return (
        f"上一次会话（{d['session_id']}，{d['created_at'][:16]}，"
        f"项目={d['project'] or '全局'}，agent={d['agent']}）留下的沉淀：\n\n{d['text']}"
    )


def _t_get_memory(memory_id: str = "") -> str:
    with _db() as conn:
        sid = _session_id(conn)
        scope = ReadScope.for_session(conn, sid)
        if refusal := scope.refusal():
            return refusal
        store = MemoryStore(conn)
        mem = store.get(memory_id)
        if not mem or mem.get("status") not in ("active", "archived") or not scope.allows_memory(mem):
            # 越界/不存在的探测也要留痕：否则模型可以拿 id 反复试探而不进审计。
            with db.transaction(conn):
                log_mcp_query(conn, (), sid=sid, agent=_agent(), mode=scope.mode, tool="get_memory")
            return f"未找到 id={memory_id} 的可读记忆。"
        ch = store.chain(memory_id)
        older, newer = ([m for m in ch[k] if m["status"] in ("active", "archived") and scope.allows_memory(m)]
                        for k in ("older", "newer"))
        lines = [
            f"[{mem['id']}] 创建于 {mem['created_at'][:16]}｜"
            f"{KIND_LABELS.get(mem.get('kind') or 'conclusion', '结论')}账｜重要度={mem['importance']}｜"
            f"来源={mem['agent']}｜命中={mem['hits']} 次"
        ]
        if mem.get("status") == "archived":
            lines.append("状态=🧊 冷归档（可用 unarchive_memory 回温至热库）")
        if mem.get("project"):
            lines.append(f"项目={mem['project']}")
        lines.append(f"分类={categories.LABELS[mem['category']]}")
        if mem.get("effective_on"):
            lines.append(f"生效日期={mem['effective_on']}")
        evidence = [item for mid in mem["evidence_ids"] if (item := store.get(mid))
                    and item["status"] == "active" and scope.allows_memory(item)]
        if evidence:
            lines.append("来源记忆=" + ", ".join(item["id"] for item in evidence))
        if int(mem.get("recurred") or 0):
            agents = mem.get("recurred_agents") or []
            lines.append(f"⚠️ 已复发 {mem['recurred']} 次，栽过：{'/'.join(agents) if isinstance(agents, list) else agents}")
        if mem.get("superseded_by") and (not scope.categories or newer):
            lines.append("⛔ 已被取代（作废，仅供参考历史）")
        lines.append("")
        lines.append(mem["content"])
        if older or newer:
            lines.append("")
            lines.append("取代链：")
            for m in reversed(older):
                lines.append(f"  ↑推翻 [{m['id']}] {m['content'][:60]}")
            for m in newer:
                lines.append(f"  ↓被取代 [{m['id']}] {m['content'][:60]}")
        with db.transaction(conn):
            for m in (*older, *newer):
                m["content"] = m["content"][:60]
            log_mcp_query(conn, (mem, *older, *newer), sid=sid, agent=_agent(), mode=scope.mode, tool="get_memory")
        return "\n".join(lines)


def _t_delete_memory(memory_id: str = "") -> str:
    return _change_memory_status(memory_id, restore=False)


def _t_restore_memory(memory_id: str = "") -> str:
    return _change_memory_status(memory_id, restore=True)


def _change_memory_status(memory_id: str, *, restore: bool) -> str:
    with _db() as conn:
        sid = _session_id(conn)
        with db.transaction(conn):
            scope = ReadScope.for_session(conn, sid)
            if refusal := scope.refusal():
                return refusal
            if not sessions.MODES[scope.mode]["write"]:
                return f"当前 {scope.mode} 模式不可修改长期记忆。"
            store = MemoryStore(conn)
            mem = store.get(memory_id)
            if not mem or mem["status"] != ("trashed" if restore else "active") or not scope.allows_memory(mem):
                return f"未找到当前会话可操作的记忆 id={memory_id}。"
            event = "restore" if restore else "delete"
            ok, msg = (store.restore if restore else store.delete)(memory_id)
            if ok:
                audit.log(conn, event, agent=_agent(), session_id=sid, memory_id=memory_id, mode=scope.mode)
            return msg


def _t_archive_memory(memory_id: str = "", reason: str = "") -> str:
    """安全将热记忆移入冷归档（不删除、不动 always 红线、记审计）。"""
    with _db() as conn:
        sid = _session_id(conn)
        with db.transaction(conn):
            scope = ReadScope.for_session(conn, sid)
            if refusal := scope.refusal():
                return refusal
            if not sessions.MODES[scope.mode]["write"]:
                return f"当前 {scope.mode} 模式不可修改长期记忆。"
            store = MemoryStore(conn)
            mem = store.get(memory_id)
            if not mem or mem["status"] != "active" or not scope.allows_memory(mem):
                return f"未找到当前会话可归档的记忆 id={memory_id}。"
            _, msg = store.archive(memory_id, agent=_agent(), session_id=sid, reason=reason)
            return msg


def _t_unarchive_memory(memory_id: str = "") -> str:
    """将冷归档记忆回温到热库。"""
    with _db() as conn:
        sid = _session_id(conn)
        with db.transaction(conn):
            scope = ReadScope.for_session(conn, sid)
            if refusal := scope.refusal():
                return refusal
            if not sessions.MODES[scope.mode]["write"]:
                return f"当前 {scope.mode} 模式不可修改长期记忆。"
            store = MemoryStore(conn)
            mem = store.get(memory_id)
            if not mem or mem["status"] != "archived" or not scope.allows_memory(mem):
                return f"冷归档中未找到当前会话可回温的记忆 id={memory_id}。"
            _, msg = store.unarchive(memory_id, agent=_agent(), session_id=sid)
            return msg


def _t_housekeep_report(days: int = 30, min_chars: int = 900, limit: int = 10) -> str:
    """结构化整理体检：供 AI 或用户定期梳理过时流水、碎片簇与超长条目。"""
    with _db() as conn:
        sid = _session_id(conn)
        scope = ReadScope.for_session(conn, sid)
        if refusal := scope.refusal(mixed_history=True):
            return refusal
        rep = housekeep.report(
            conn, days=max(1, int(days)), min_chars=max(200, int(min_chars)),
            project=scope.project, visible=scope.allows_memory,
        )
        return housekeep.render_report(rep, limit=max(1, min(int(limit), 30)))


def _t_memory_stats() -> str:
    with _db() as conn:
        sid = _session_id(conn)
        scope = ReadScope.for_session(conn, sid)
        if refusal := scope.refusal():
            return refusal
        if scope.categories or scope.project:
            # 带项目/分类范围时不能返回全库统计：那等于把范围外的数据
            # 通过计数泄露出来，也与 INSTRUCTIONS「均受项目约束」不符。
            store = MemoryStore(conn)
            visible = [item for item in store.all_active() if scope.allows_memory(item)]
            if scope.categories:
                return f"当前会话可读记忆 {len(visible)} 条。分类：" + "、".join(
                    categories.LABELS[key] for key in scope.categories
                )
            return f"当前项目（{scope.project}）可读记忆 {len(visible)} 条。"
        s = MemoryStore(conn).stats()
    return (
        f"热库有效记忆：{s['live_active']}/{s['capacity']}（含历史取代链总 active={s['active']}｜"
        f"冷归档 {s['archived']} 条｜回收站 {s['trashed']} 条）\n"
        f"重要度分布：{s['by_importance']}\n"
        f"来源分布：{s['by_agent']}\n"
        f"Web 审计台：ownmem ui → http://127.0.0.1:8787/"
    )


def _t_session_view(view: str = "") -> str:
    """查询/切换会话视角。视角管「读的时候看到什么」，与 mode 正交。"""
    with _db() as conn:
        sid = _session_id(conn)
        if not (view or "").strip():
            cur = sessions.get_view(conn, sid)
            mode = sessions.get_mode(conn, sid)
            extra = f"（注意：当前模式 {mode} 整体断读，视角暂不生效）" if mode in ("blank", "ghost") else ""
            return f"当前视角：{cur}（{sessions.VIEWS[cur]['desc']}）{extra}"
        raw = view.strip().lower().replace("_", "-")
        if raw not in sessions.VIEWS and raw not in sessions.VIEW_ALIASES:
            return f"⛔ 未知视角 '{view}'。可选：{' / '.join(sessions.VIEWS)}。"
        # 棘轮：与 session_mode 的「只能调紧」对称。盲审/只看结论是用户刻意
        # 设的过滤，模型把视角切回全量等于亲手拆掉用户的安排
        cur = sessions.get_view(conn, sid)
        target = sessions.normalize_view(raw)
        if _VIEW_LEVEL.get(target, 0) < _VIEW_LEVEL.get(cur, 0):
            return (
                f"⛔ 模型不能把视角从 {cur} 放宽为 {target}——那会重新暴露用户刻意隐藏的内容。"
                f"放宽视角需要用户自己在 CLI（ownmem view）或审计台操作。"
            )
        new_view = sessions.set_view(conn, sid, target, agent=_agent())
        return f"已切换视角为 {new_view}（{sessions.VIEWS[new_view]['desc']}）。"


def _t_answer_first(action: str = "status", content: str = "") -> str:
    """先答后对两阶段：independent（屏蔽旧记忆独立作答）→ compare（对照）。"""
    action = (action or "status").strip().lower()
    with _db() as conn:
        sid = _session_id(conn)
        phase = sessions.af_phase(conn, sid)

        if action == "status":
            if not phase:
                return "未开启先答后对。流程：begin（盲答）→ submit（存独立方案）→ reveal（对照）。"
            ans = sessions.af_answer_id(conn, sid)
            return (
                f"阶段：{phase}{'｜独立方案=' + ans if ans else '｜尚未 submit 独立方案'}"
            )
        if action == "begin":
            if phase:
                return f"已处于 {phase} 阶段；如需重新开始，请先由用户结束当前流程。"
            sessions.af_set_phase(conn, sid, "independent", agent=_agent())
            return (
                "第 1 阶段（独立作答）已开始：旧记忆与历史进度已屏蔽（常驻红线除外）。"
                "请仅凭当前任务独立给出方案，完成后用 answer_first(action=\"submit\", content=方案全文) 存档。"
            )
        if action == "submit":
            if phase != "independent":
                return "当前不在独立作答期（先 begin）。"
            if not (content or "").strip():
                return "请传入 content（独立方案全文）。"
            with db.transaction(conn):
                scope = ReadScope.for_session(conn, sid)
                if scope.phase != "independent":
                    return "当前不在独立作答期（先 begin）。"
                res = policy.guarded_write(
                    conn, content, session_id=sid, agent=_agent(), project=scope.project,
                    kind="process", tags="answer-first", source="answer-first", channel="explicit",
                    dedup_visible=scope.allows_memory,
                )
                if not res.get("ok"):
                    return f"⛔ {res['message']}\n请如实告知用户方案没有被存档。"
                sessions.af_set_answer(conn, sid, res["id"])
            return f"独立方案已存档（{res['id']}）。对照需由用户开启。"
        if action in ("reveal", "cancel"):
            return f"只能由用户执行：ownmem answer-first {action} --session {sid}"
        return f"未知 action：{action}（begin/submit/reveal/status/cancel）"


def _t_divergence_report(query: str = "", limit: int = 20) -> str:
    """分歧报告：不同 agent 对同一件事的不同说法，配对并排展示。"""
    if not (query or "").strip():
        return "请传入 query（要查分歧的话题）。"
    with _db() as conn:
        sid = _session_id(conn)
        scope = ReadScope.for_session(conn, sid)
        if refusal := scope.refusal(conclusions=True):
            return refusal
        rep = divergence.report(
            conn, query, limit=int(limit), project=scope.project, visible=scope.allows_memory,
        )
        with db.transaction(conn):
            log_mcp_query(conn, (p[k] for p in rep["pairs"] for k in ("a", "b")),
                          sid=sid, agent=_agent(), mode=scope.mode, tool="divergence_report")
        return divergence.render(rep)


def _t_duplicates_report(low: float = 0.6, limit: int = 20,
                         unlinked_only: bool = False) -> str:
    with _db() as conn:
        sid = _session_id(conn)
        scope = ReadScope.for_session(conn, sid)
        if refusal := scope.refusal(mixed_history=True):
            return refusal
        rep = dedup.scan(conn, low=float(low), project=scope.project, visible=scope.allows_memory,
                         include_unlinked_only=bool(unlinked_only))
        shown = rep["pairs"][: max(1, int(limit))]
        with db.transaction(conn):
            log_mcp_query(conn, (p[k] for p in shown for k in ("older", "newer")),
                          sid=sid, agent=_agent(), mode=scope.mode, tool="duplicates_report")
        if not shown:
            return (f"存量重复体检：{rep['scanned']} 条活跃记忆、"
                    f"{rep['candidate_pairs']} 个配对里，没有相似度 ≥{rep['low']:.2f} 的可疑对。")
    lines = [
        f"疑似重复 {len(rep['pairs'])} 组（未挂取代链 {rep['unlinked']} 组），"
        f"显示前 {len(shown)} 组。只报告、不自动改，判断权留给用户："
    ]
    for idx, p in enumerate(shown, 1):
        tag = "已挂取代链" if p["linked"] else "★ 无关联·真冗余"
        lines.append("")
        lines.append(f"{idx}. 相似度 {p['sim']:.0%} ｜ {tag}")
        for m in (p["older"], p["newer"]):
            lines.append(
                f"   [{'旧' if m['id'] == p['older']['id'] else '新'}] {m['id']} "
                f"({(m.get('created_at') or '')[:10]}) {m['content'][:160]}"
                f"{'…' if len(m['content']) > 160 else ''}"
            )
        lines.append(f"   → {p['advice']}")
    lines.append("")
    lines.append("裁决入口：ownmem link <旧id> <新id> 挂链，或 ownmem edit <id> 就地改写。")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 工具清单（名字 / 描述 / JSON Schema / handler）
# ---------------------------------------------------------------------------
TOOLS: list[Tool] = [
    Tool(
        "recall",
        "召回与此轮对话相关的记忆（自动召回的手动版）。涉及用户过去的事情、项目、偏好时先调用它，不要凭印象回答。",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "要检索的话题或用户当前这句话"},
                "limit": {"type": "integer", "description": "最多返回条数，默认 6"},
            },
            "required": ["query"],
        },
        _t_recall,
    ),
    Tool(
        "search_memory",
        "检索记忆仓库（BM25）。可传 source/agent/kind/project 过滤，返回带 id 的条目；需要全文用 get_memory。结果会按当前会话视角过滤（只看结论时不含过程账，盲审时只有踩坑账），与自动召回的口径一致。",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer"},
                "source": {"type": "string"},
                "agent": {"type": "string"},
                "kind": {"type": "string",
                         "enum": ["conclusion", "process", "pitfall"],
                         "description": "只搜某本账：结论/过程/踩坑"},
                "project": {"type": "string", "description": "项目名，默认取当前会话归属"},
                "category": {"type": "string", "enum": list(categories.LABELS),
                             "description": "按分类检索，受当前会话分类范围限制"},
                "include_archived": {"type": "boolean",
                                     "description": "是否同时检索冷归档（archived）历史记忆，默认 false"},
            },
            "required": ["query"],
        },
        _t_search_memory,
    ),
    Tool(
        "add_memory",
        "存入一条长期记忆。incognito 模式会转待定区，由用户决定是否保留；ghost 模式直接拦截，不留内容。importance: critical/high/normal/low（常驻红线 always 只能由用户在 CLI 或审计台提升）。kind: conclusion=结论账 / process=过程账 / pitfall=踩坑账。channel=auto 用于自动提炼，存疑的条目进待定区。supersedes 用于取代一条当前可读的旧记忆（旧条保留可查）。根据结果如实告知用户是否保存成功。",
        {
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "要长期记住的内容"},
                "importance": {"type": "string", "enum": ["critical", "high", "normal", "low"]},
                "tags": {"type": "string", "description": "逗号分隔的标签"},
                "channel": {"type": "string", "enum": ["explicit", "auto"],
                            "description": "explicit（默认，用户或你明确指定要记）；auto 用于自动提炼，走质量闸门"},
                "kind": {"type": "string", "enum": ["conclusion", "process", "pitfall"],
                         "description": "三本账：结论 / 过程 / 踩坑，默认结论"},
                "project": {"type": "string", "description": "归属项目，默认继承会话"},
                "category": {"type": "string", "enum": ["auto", *categories.LABELS],
                             "description": "auto 或省略由 OwnMem 本地分类。进度与交接 progress、决策 decision、规则 rule、工作方法 workflow、参考资料 reference、偏好 preference、个人资料 profile、未分类 uncategorized"},
                "supersedes": {"type": "string",
                               "description": "这条新结论推翻了哪条旧记忆的 id（旧条自动作废但保留，可追溯）"},
                "evidence": {"type": "string", "description": "可读的来源记忆 ID，逗号分隔"},
                "effective_on": {"type": "string", "description": "生效日期 YYYY-MM-DD"},
            },
            "required": ["content"],
        },
        _t_add_memory,
    ),
    Tool(
        "session_mode",
        "查询或切换当前会话的记忆模式。mode: normal（可读可写）/ incognito（可读不写）/ blank（不读旧记忆，产出可写）/ ghost（既不读也不写）。不传 mode 只查询。注意：只能调向更私密（normal→incognito/blank→ghost），放宽会被拒绝，需用户在 CLI 或审计台操作。",
        {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["normal", "incognito", "blank", "ghost"]},
            },
        },
        _t_session_mode,
    ),
    Tool(
        "session_view",
        "查询或切换当前会话的**视角**（与 mode 正交：mode 管能不能读，view 管读的时候看到什么）。view: normal（全量）/ result-only（只看结论与踩坑，隐藏过程）/ blind-review（盲审：隐藏其他 AI 的结论与思路，踩坑照常，用于挑毛病或发散）/ cross-check（全量+对抗提示：旧结论可能是错的，逐条验证）。用户说「你来看看上一个 AI 做得对不对」时切 blind-review；说「帮我交叉验证一下这些结论」时切 cross-check。注意：只能调向更收敛的视角（放宽会被拒绝，需用户在 CLI 或审计台操作），且 search_memory 等检索工具的结果同样按当前视角过滤。",
        {
            "type": "object",
            "properties": {
                "view": {"type": "string",
                         "enum": ["normal", "result-only", "blind-review", "cross-check"]},
            },
        },
        _t_session_view,
    ),
    Tool(
        "answer_first",
        "先答后对：begin 屏蔽旧记忆，submit 存档独立方案，status 查看状态。只有用户可在 CLI 开启对照（reveal）或结束（cancel）。",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["begin", "submit", "reveal", "status", "cancel"]},
                "content": {"type": "string", "description": "action=submit 时的独立方案全文"},
            },
        },
        _t_answer_first,
    ),
    Tool(
        "divergence_report",
        "分歧报告：检索某话题下的结论，找出**来自不同 agent 的相似配对**并排展示（人只判断分歧点，不判断整篇）。发现旧结论之间互相矛盾、或用户想知道「几个 AI 说的不一样」时用它。",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "description": "候选条数上限，默认 20"},
            },
            "required": ["query"],
        },
        _t_divergence_report,
    ),
    Tool(
        "duplicates_report",
        "存量重复体检：扫全库找出「长得差不多」的记忆并并排列出（含是否已挂取代链、裁决建议）。只报告、不自动改。用户说「记忆里有重复的」「感觉有些条目差不多」「清理一下重复记忆」时先调用它，把清单交给用户判断，不要自己删或合并。",
        {
            "type": "object",
            "properties": {
                "low": {"type": "number", "description": "相似度下限，默认 0.6（与写入判重阈值一致）"},
                "limit": {"type": "integer", "description": "最多显示几组，默认 20"},
                "unlinked_only": {"type": "boolean",
                                  "description": "只显示未挂取代链的真冗余，默认 false"},
            },
        },
        _t_duplicates_report,
    ),
    Tool(
        "list_staged",
        "查看待定区（隐身模式下被拦下、等待用户确认的内容）。",
        {"type": "object", "properties": {}},
        _t_list_staged,
    ),
    Tool(
        "discard",
        "丢弃待定区条目（用户明确说不要时用）。传 sids，如 p_001。审计记录动作，不记内容。",
        {"type": "object", "properties": {"sids": {"type": "string"}}, "required": ["sids"]},
        _t_discard,
    ),
    Tool(
        "audit_log",
        "查看当前会话的审计事件元数据（不含记忆 ID 和内容摘录）。需要原文或跨会话查询时请用户在审计台查看。",
        {
            "type": "object",
            "properties": {
                "limit": {"type": "integer"},
                "session_id": {"type": "string", "description": "可选，仅接受当前会话 ID"},
            },
        },
        _t_audit_log,
    ),
    Tool(
        "session_receipt",
        "会话回执：本次会话召回几次、写入几条、被拦下几次。隐身会话结束时用它给用户一句「本次未留下任何记忆」的可验证结论。",
        {"type": "object", "properties": {"session_id": {"type": "string"}}},
        _t_session_receipt,
    ),
    Tool(
        "last_progress",
        "上次进度：同一项目上一次会话结束时的沉淀（做到哪、写了什么、涉及什么话题）。接手别人的活、或用户说「接着上次的」时先看它，不要让对方复述前情。",
        {"type": "object", "properties": {}},
        _t_last_progress,
    ),
    Tool(
        "get_memory",
        "按 ID 获取记忆全文。",
        {"type": "object", "properties": {"memory_id": {"type": "string"}}, "required": ["memory_id"]},
        _t_get_memory,
    ),
    Tool(
        "delete_memory",
        "删除一条记忆（进回收站，可用 restore_memory 找回）。",
        {"type": "object", "properties": {"memory_id": {"type": "string"}}, "required": ["memory_id"]},
        _t_delete_memory,
    ),
    Tool(
        "restore_memory",
        "从回收站或冷归档恢复一条记忆到热库。",
        {"type": "object", "properties": {"memory_id": {"type": "string"}}, "required": ["memory_id"]},
        _t_restore_memory,
    ),
    Tool(
        "archive_memory",
        "将过时或已被合并的热记忆安全移入冷归档（不删除、不占热库配额、随时可查回与回温，绝不允许归档 always 常驻红线）。",
        {
            "type": "object",
            "properties": {
                "memory_id": {"type": "string"},
                "reason": {"type": "string", "description": "归档原因（写入审计日志）"},
            },
            "required": ["memory_id"],
        },
        _t_archive_memory,
    ),
    Tool(
        "unarchive_memory",
        "将冷归档中的记忆回温到热库，使其重新参与自动召回。",
        {"type": "object", "properties": {"memory_id": {"type": "string"}}, "required": ["memory_id"]},
        _t_unarchive_memory,
    ),
    Tool(
        "housekeep_report",
        "记忆库整理体检：一键列出可安全冷沉降的过时流水、同项目短时碎片簇、超长条目、重复数与待定区积压。用户让「整理一下记忆库」时先调用它，再按安全纪律（只归档或 supersedes 接链合并、绝不硬删、绝不动 always 红线）执行整理。",
        {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "description": "过时流水天数阈值，默认 30"},
                "min_chars": {"type": "integer", "description": "超长条目字数阈值，默认 900"},
                "limit": {"type": "integer", "description": "每类最多展示条数，默认 10"},
            },
        },
        _t_housekeep_report,
    ),
    Tool(
        "memory_stats",
        "OwnMem 运行状态：热库有效条数、容量、冷归档、回收站、来源分布。",
        {"type": "object", "properties": {}},
        _t_memory_stats,
    ),
]


def run_stdio() -> None:
    serve(name="ownmem", version=__version__, instructions=INSTRUCTIONS, tools=TOOLS)


def main() -> None:
    import sys

    if "--http" in sys.argv:
        # 曾经的 --http 实际启动的是 Web 审计台而非 MCP 端点，误导接入方，已移除
        try:  # 与控制台其它路径对齐：非 UTF-8 管道下中文不炸
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
        sys.stderr.write("ownmem mcp: --http 已移除。stdio 是唯一支持的传输方式。\n")
        sys.exit(2)
    run_stdio()


if __name__ == "__main__":
    main()
