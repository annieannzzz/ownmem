# -*- coding: utf-8 -*-
"""自动召回：记忆主动进场，不靠 agent 自觉。

这是 OwnMem 与「又一个记忆库」的分界线。MCP 工具要靠模型自己决定调用，
而这里是把召回挂在 hook 上——用户每发一条消息，记忆先被检索一遍、
按预算渲染好、直接塞进这次对话的上下文。模型想不看都难。
"""

from __future__ import annotations

from contextlib import contextmanager
import os
import sqlite3
from uuid import uuid4

from ..core import audit, db, digest as digest_mod, sessions
from ..core.store import MemoryStore, format_hits
from ..core.text import _STOP_CHARS, tokenize
from ..core.search import ALWAYS_PIN_SCORE, is_stale
from .read_policy import ReadScope, log_reads

def _env_int(name: str, default: int) -> int:
    """环境变量里的整数：手滑写成 abc 时回落默认，别让 import 直接崩掉整个网关/hook。"""
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


# 默认注入预算：条数上限 + 字符上限（防止上下文被记忆挤爆）
DEFAULT_LIMIT = 6
DEFAULT_CHAR_BUDGET = _env_int("OWNMEM_RECALL_BUDGET", 2400)

# 常驻层预算：always 档走独立额度，不与检索竞争。
# 否则「常驻规则越多 → 检索越饿」会形成新的失效：红线保住了，话题记忆全没了。
DEFAULT_ALWAYS_BUDGET = _env_int("OWNMEM_ALWAYS_BUDGET", 2800)

# 相关记忆的注入截断长度：0 = 完整注入（默认）。
# 为什么默认完整：记忆是定下来的结论与决策，关键半句常在尾部，剪到 200 字
# 等于让模型对着残缺稿做判断。预算按实际注入长度扣账，装不下就少装几条，
# 但每条都是完整的。想要旧版「多而短」的预览风格，设 OWNMEM_RECALL_PREVIEW=200
# 或 settings 里的 recall_preview。
DEFAULT_RECALL_PREVIEW = _env_int("OWNMEM_RECALL_PREVIEW", 0)

# 查询词超过这个数时做一次去虚词聚焦——整句塞进 BM25 会被连接词稀释
MAX_QUERY_TOKENS = 30

HEADER = "【OwnMem 自动召回】以下是与此轮对话相关的历史记忆（按相关度排序，供参考，不必逐条回应）："

# 常驻段的措辞是刻意的：必须让模型看懂这两类东西的约束力不同。
# 「常驻规则」= 不管聊什么都生效；「相关记忆」= 仅供参考。混在一起写，
# 模型会一律当成背景资料，红线就形同虚设。
ALWAYS_HEADER = (
    "【OwnMem · 常驻规则】以下为**每次会话都必须遵守**的记忆"
    "（不由本轮话题决定是否出现，必须逐条执行）："
)
RELATED_HEADER = (
    "【OwnMem · 相关记忆】以下是与本轮对话相关的历史记忆"
    "（按相关度排序，供参考，不必逐条回应）："
)

# 上次进度：只在一次会话的**第一轮**注入。每轮都塞，等于让人每次都先复述前情，
# 注意力被历史占满，反而做不动当前的事。
DIGEST_HEADER = (
    "【OwnMem · 上次进度】同一项目上一次会话结束时的沉淀"
    "（供接手参考，说明那时做到哪、留了什么，不必逐条回应）："
)

# ---------------------------------------------------------------------------
# 视角提示词（v2 3.9）。设计约束：对抗提示是**行为指令**，不是角色扮演——
# 角色卡已被研究证伪（EMNLP 2024 / 沃顿 2025.12，见 v2-design.md §6.3），
# 而行为类指令（语气、格式、验证动作）是研究背书有效的部分。
# ---------------------------------------------------------------------------
BLIND_NOTICE = (
    "【OwnMem · 盲审模式】本会话处于盲审视角：此前其他 AI 的结论与思路已全部隐藏，"
    "你只能看到踩坑记录（坑是事实遗产，不属于「影响」）。"
    "请**只依据本轮任务独立作答**。注意：上一个 AI 可能在工作目录里留有文件，"
    "是否参考它们由你自行判断——读了就会带上它的思路。"
)
CROSS_CHECK_NOTICE = (
    "【OwnMem · 交叉验证】以下记忆来自其他 AI，**其中的结论可能是错的**"
    "（幻觉、过时、或当时信息不全）。逐条验证后再采信："
    "与你的判断冲突时明确指出分歧点，不要默认旧记忆正确。"
)
AF_INDEPENDENT_NOTICE = (
    "【OwnMem · 先答后对 · 第 1 阶段（独立作答）】本会话开启了「先答后对」："
    "旧记忆与历史进度已全部屏蔽（常驻规则除外——那是用户的红线，不是别人的答案）。"
    "请**仅凭本轮任务独立给出方案**。作答完成后用户会执行 reveal 进入对照阶段。"
)
AF_COMPARE_NOTICE = (
    "【OwnMem · 先答后对 · 第 2 阶段（对照）】下面先给出你此前**在没看过任何旧记忆"
    "的情况下独立给出的方案**，然后是与本轮任务相关的历史记忆。"
    "请逐点对照：你的方案与旧结论在哪里一致、在哪里分歧、旧结论是否犯了"
    "「踩坑账」里记过的错。分歧点单独列出，供用户裁决。"
)


def _budget(conn: sqlite3.Connection, key: str, default: int) -> int:
    """预算值：settings（用户显式设的）> 环境变量 > 代码默认。

    做成可调是为了「同一个人的不同阶段」：刚上手时需要多注入才信它有用，
    用熟了反而嫌挤——这个数该由用户改，不该由我们拍死。
    """
    raw = db.get_setting(conn, key, "")
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return val if val > 0 else default


def _preview_len(conn: sqlite3.Connection) -> int:
    """相关记忆注入截断长度：settings > 环境变量 > 默认 0（完整注入）。

    与 _budget 不同，0 是合法值（= 不截断），所以单独写一个。
    """
    raw = db.get_setting(conn, "recall_preview", "")
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return max(0, DEFAULT_RECALL_PREVIEW)
    return max(0, val)


def _query_tokens(prompt: str) -> list[str]:
    """查询词：分词为空就跳过召回（中文两三个字的有效词也能查）；
    超长输入先去掉纯停用字 token，避免稀释相关度。"""
    tokens = tokenize(prompt)
    if len(tokens) <= MAX_QUERY_TOKENS:
        return tokens
    focused = [
        t for t in tokens
        if t.isascii() or any(ch not in _STOP_CHARS for ch in t)
    ]
    if len(focused) < 8:      # 聚焦后太少说明全是虚词，退回原样
        focused = tokens
    return focused[:MAX_QUERY_TOKENS]


def _when_keywords(mem: dict) -> list[str]:
    """取出常驻记忆的场景触发条件。

    约定：tag 形如 ``when:报表|统计|汇总`` 表示「只有本轮话题命中其中任一词
    时才注入」。这是纯 tags 约定，不动 schema，也不影响 CLI/MCP 的既有行为。

    没有 when tag 的常驻记忆 = 无条件常驻（真红线，必须每轮都在）。
    """
    tags = mem.get("tags") or []
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.strip("[]").split(",") if t.strip()]
    kws: list[str] = []
    for t in tags:
        t = str(t).strip()
        if t.startswith("when:"):
            for k in t[5:].split("|"):
                k = k.strip()
                if k and k not in kws:
                    kws.append(k)
    return kws


def _matches_when(mem: dict, prompt: str, tokens: list[str]) -> bool:
    """常驻记忆本轮是否该出场。没有 when 条件的恒 True。"""
    kws = _when_keywords(mem)
    if not kws:
        return True
    hay = prompt.lower()
    for k in kws:
        if k.lower() in hay:
            return True
    # 兜底：分词可能把长 keyword 切成碎片（中英夹杂、大小写差异等），
    # 这时 token 会落在 keyword 内部。只认这一个方向——反方向（keyword 是 token
    # 的前缀）会把「怎么做」判为被「怎么」命中，语义完全不同，必须排除。
    return any(
        len(t) >= 2 and not k.lower().startswith(t.lower()) and t.lower() in k.lower()
        for k in kws for t in tokens
    )


def _stale_note(mem: dict) -> str:
    """过期时点型记忆的渲染前缀。

    「这条写于 21 天前」比单纯不显示更有价值：模型既拿到了历史决策，
    又知道不能当现状引用。删掉等于让人凭空失忆，静默显示等于纵容过期信息
    冒充当前事实——两头都不能要。
    """
    raw = mem.get("created_at") or ""
    age = ""
    try:
        from datetime import datetime
        created = datetime.fromisoformat(raw)
        now = datetime.now().astimezone()
        if created.tzinfo is None:
            created = created.replace(tzinfo=now.tzinfo)
        age = f"写于 {int((now - created).total_seconds() // 86400)} 天前"
    except (ValueError, TypeError):
        age = "写入时间不明"
    return f"⚠️ 可能是过期快照（{age}、含时间锚点），引用前先向用户核实：\n"


def _is_first_turn(conn: sqlite3.Connection, session_id: str) -> bool:
    """本会话是否还没注入过任何东西（= 这是第一轮）。

    判据取审计流水而不是内存状态：hook 每轮都是独立进程，进程内标记活不过一轮。
    必须把 digest_inject 也算作「已经开过场」——只注入进度、没命中任何记忆的那轮
    不会产生 recall 事件，只看 recall 会让「上次进度」在后续每轮重复出现。
    """
    row = conn.execute(
        "SELECT 1 FROM audit_log WHERE session_id=? AND (event IN "
        "('recall_turn','recall_empty','digest_inject','mcp_read','mcp_digest_read') "
        "OR (event='recall' AND turn_id='')) LIMIT 1",
        (session_id,),
    ).fetchone()
    return row is None


def recall_context(
    conn: sqlite3.Connection,
    prompt: str,
    *,
    session_id: str,
    agent: str = "unknown",
    limit: int = DEFAULT_LIMIT,
    char_budget: int | None = None,
    always_budget: int | None = None,
    project: str = "",
    log: bool = True,
    channel: str = "cli",
    use_aliases: bool = True,
) -> dict:
    """检索并渲染可注入的记忆上下文。

    三段式：常驻规则（always，无条件）+ 上次进度（仅第一轮）+ 相关记忆（BM25）。
    返回 {context, hits, blocked, mode, reason}
    - 白纸/双断模式下直接返回空 context，并记一条 recall_blocked 审计
    - 超预算时少装几条（默认每条完整注入，可配预览截断），永远不会把上下文撑爆
    """
    with db.transaction(conn) if log else _snapshot(conn):
        scope = ReadScope.for_session(conn, session_id, project)
        result = _plan(conn, prompt, session_id, scope, max(1, min(limit, 100)), char_budget, always_budget, use_aliases)
        if not log:
            return result
        sessions.mark_active(conn, session_id)
        turn_id = uuid4().hex
        context = result["context"]
        event = "recall_blocked" if result["blocked"] else ("recall_turn" if context else "recall_empty")
        if channel == "mcp" and not result["blocked"]:
            event = "mcp_read_request"
        rows = result["included"]
        audit.log(conn, event, agent=agent, session_id=session_id, mode=scope.mode, turn_id=turn_id,
                  detail=result["reason"] or f"{len(rows)} 项 · {len(context)} 字", metadata={
                      "channel": channel, "project": scope.project, "view": scope.view,
                      "phase": scope.phase, "chars": len(context), "budget": result["budget"],
                      "categories": list(scope.categories),
                      "blocked": result["blocked"],
                      "included": rows, "skipped": result["skipped"],
                  })
        store = MemoryStore(conn)
        store.bump_hits(result["memories"])
        read_ids = [item["id"] for item in rows if item["type"] == "memory"]
        log_reads(conn, (store.get(mid) for mid in read_ids), sid=session_id, agent=agent,
                  mode=scope.mode, event="mcp_read" if channel == "mcp" else "recall", turn_id=turn_id)
        if result["digest_id"]:
            audit.log(conn, "digest_inject" if channel != "mcp" else "mcp_digest_read",
                      agent=agent, session_id=session_id, mode=scope.mode,
                      memory_id=result["digest_id"], turn_id=turn_id)
        result["turn_id"] = turn_id
        return result


@contextmanager
def _snapshot(conn: sqlite3.Connection):
    conn.execute("SAVEPOINT ownmem_preview")
    try:
        yield
    finally:
        conn.execute("RELEASE ownmem_preview")


def _plan(conn: sqlite3.Connection, prompt: str, session_id: str, scope: ReadScope, limit: int,
          char_budget: int | None, always_budget: int | None, use_aliases: bool) -> dict:
    mode, view, af, project = scope.mode, scope.view, scope.phase, scope.project
    included: list[dict] = []
    skipped: list[dict] = []
    if not scope.can_read:
        return {
            "context": "", "hits": 0, "blocked": True, "mode": mode,
            "reason": f"当前为 {mode} 模式，已跳过记忆注入",
            "categories": list(scope.categories),
            "memories": [], "included": included, "skipped": skipped, "budget": {}, "digest_id": "",
        }

    store = MemoryStore(conn)
    if char_budget is None:
        char_budget = _budget(conn, "recall_budget", DEFAULT_CHAR_BUDGET)
    if always_budget is None:
        always_budget = _budget(conn, "always_budget", DEFAULT_ALWAYS_BUDGET)

    # ---------- 上次进度（仅本会话第一轮） ----------
    # 沉淀可能混有结论和过程，收紧视角时不能按单条记忆的类型过滤。
    digest_view = ""
    digest_id = ""
    digest_trimmed = False
    related_budget = char_budget
    first_turn = _is_first_turn(conn, session_id)
    if first_turn and not scope.refusal(mixed_history=True):
        d = digest_mod.latest(conn, project=project, exclude_session=session_id, for_recall=True,
                              categories=scope.categories)
        if d:
            remaining = char_budget - len(DIGEST_HEADER) - 1
            if remaining > 0:
                digest_view = digest_mod.render(d)
                if len(digest_view) > remaining:
                    digest_view = digest_view[:remaining - 1] + "…"
                    digest_trimmed = True
                digest_id = d["id"]
                char_budget -= len(DIGEST_HEADER) + 1 + len(digest_view)
            else:
                skipped.append({"id": d["id"], "type": "digest", "reason": "related_budget"})

    # ---------- 第一段：常驻规则 ----------
    # 「常驻」不等于「每轮都要出现」。真正的红线（隐私/电脑/协作）确实无条件，
    # 但像「报表口径」「实验报告格式」这种场景型规则，在聊体测或基金时
    # 每轮都塞进来，只会稀释注意力——而注意力是这里最稀缺的资源。
    # 所以给常驻层加一道场景门：带 when: 条件的，命中才注入。
    q_tokens = _query_tokens(prompt)
    pinned_ids: set[str] = set()      # 本轮进了常驻段的
    gate_closed: set[str] = set()     # 场景门未命中的，本轮完全跳过
    always_kept: list[tuple[dict, float]] = []
    used_always = 0
    mandatory_chars = 0
    for mem in store.pinned():
        # 项目隔离同样管常驻层：别的项目的常驻规则不该在这里冒充红线
        if not scope.allows_memory(mem, pinned=True):
            continue
        kws = _when_keywords(mem)
        if not _matches_when(mem, prompt, q_tokens):
            # 关键：拦下来就必须真拦住。若只从常驻段移除而仍让它在「相关记忆」
            # 里出现，那条记忆会被套上「仅供参考」的措辞——红线的约束力等于
            # 被渲染层偷偷降级了。没通过场景门 = 本轮不该存在。
            gate_closed.add(mem["id"])
            skipped.append({"id": mem["id"], "type": "memory", "reason": "condition"})
            continue
        cost = len(format_hits([(mem, ALWAYS_PIN_SCORE)], preview=False,
                               show_successor=not scope.categories).split("\n", 1)[1]) + 1
        if kws:
            # 场景型规则（带 when 门）才吃 always_budget：它们是「本轮该在场
            # 的场景规则」，额度用完就是本轮不该存在，同样不能降级成「仅供参考」。
            if used_always + cost > always_budget:
                gate_closed.add(mem["id"])
                skipped.append({"id": mem["id"], "type": "memory", "reason": "always_budget", "chars": cost})
                continue
            used_always += cost
        else:
            mandatory_chars += cost
        # 无条件红线永远在场：不占场景额度，也不受预算裁剪。
        # ⚠️ 这里原来写的是 `if used_always + cost > always_budget: break`——
        # break 会直接终止整个循环，于是排在后面的常驻条目**连场景门都没检查**
        # 就漏进「相关记忆」段，被套上「仅供参考」：红线被渲染层偷偷降级。
        # 实测：场景门命中 3 条规则时，always_budget(2800) 被撑满，
        # 沉淀纪律与记忆统一宪法双双掉进相关段。改成 continue + 分层额度。
        always_kept.append((mem, ALWAYS_PIN_SCORE))
        pinned_ids.add(mem["id"])
        included.append(_entry(mem, "condition_match" if kws else "always", cost))

    # ---------- 第二段：相关记忆 ----------
    matched_aliases: set[str] = set()
    if not q_tokens or af == "independent":
        top: list[tuple[dict, float]] = []
    else:
        # 命中计数只记真正注入的条目（预算裁剪后的），先不计
        # 名额补偿必须把 gate_closed 也算上：被场景门拦下的常驻记忆在
        # rank() 里仍拿 ALWAYS_PIN_SCORE 置顶（置顶是给「常驻段」用的，
        # 检索这里只是被动收到它们）——只补 pinned_ids 的话，场景门一多，
        # 前 N 名全是被拦的常驻条目，真正相关的记忆一条都进不了候选。
        # 实测：9 条被拦 + 1 条常驻 + 3 条相关，查询直接命中相关话题，
        # 注入结果却是 0 条相关记忆。
        top = store.search(
            prompt,
            limit=limit * 3 + len(pinned_ids) + len(gate_closed),
            project=project, count_hits=False,
            visible=scope.allows_memory,
            use_aliases=use_aliases, matched_aliases=matched_aliases,
        )

    # 常驻记忆在 rank() 里已被置顶，这里再排一次是为了彻底避免重复出现在两个区段
    candidates = [
        (m, s) for m, s in top
        if m["id"] not in pinned_ids and m["id"] not in gate_closed
    ]

    kept: list[tuple[dict, float]] = []
    used = 0
    overflow = 0
    skipped_by_budget = 0
    preview_len = _preview_len(conn)
    related_header_chars = len(RELATED_HEADER) + 1
    for mem, sc in candidates:
        # 过期标注只改渲染副本，数据库里的原文一个字不动
        if is_stale(mem):
            mem = dict(mem)
            mem["content"] = _stale_note(mem) + mem.get("content", "")
        # 扣账必须按**实际注入的长度**：截断注入就按截断长度扣，完整注入
        # 就按全文扣。以前按全文扣账、却只注入 200 字预览，预算被没进场的
        # 内容白白吃掉（实测浪费约 5 倍），长记忆还因此整条被挤出去。
        cost = len(format_hits([(mem, sc)], preview=preview_len > 0,
                               preview_len=preview_len, show_successor=not scope.categories).split("\n", 1)[1]) + 1
        if len(kept) >= limit:
            skipped.append({"id": mem["id"], "type": "memory", "reason": "limit", "chars": cost})
            continue
        if used + cost + related_header_chars > char_budget:
            # 跳过而不是 break（v2 §3.8）：预算不该按「先到先得」分配。
            # break 会让一条 800 字的长记忆把后面三条 100 字的短结论全堵死，
            # 而后者加起来才占了前者一半的上下文——那是纯粹的浪费。
            if not kept and cost <= char_budget * 2:
                # 兜底：最相关的首条超预算时仍然收下。宁可超一点，也不能
                # 让本轮一条相关记忆都没有。注意这里**不看常驻层**——
                # 旧条件要求「没有常驻记忆才破例」，而有常驻记忆是常态，
                # 等于最长的、往往最相关的记忆永远进不来。
                kept.append((mem, sc))
                used += cost
                overflow = used + related_header_chars - char_budget
                included.append(_entry(mem, "budget_overflow", cost, sc))
            else:
                skipped_by_budget += 1
                skipped.append({"id": mem["id"], "type": "memory", "reason": "related_budget", "chars": cost})
            continue
        kept.append((mem, sc))
        used += cost
        included.append(_entry(mem, "alias" if mem["id"] in matched_aliases else "relevance", cost, sc))

    injected = always_kept + kept
    answer = None
    if af == "compare" and not scope.refusal(mixed_history=True):
        ans_id = sessions.af_answer_id(conn, session_id)
        ans = store.get(ans_id) if ans_id else None
        if (ans and ans["status"] == "active" and ans["session_id"] == session_id
                and scope.allows_memory(ans)):
            answer = ans
    # ---------- 顶部提示词（视角 / 先答后对） ----------
    notices: list[str] = []
    if af == "independent":
        notices.append(AF_INDEPENDENT_NOTICE)
    elif af == "compare" and not scope.refusal(mixed_history=True):
        notices.append(AF_COMPARE_NOTICE)
        # 独立作答全文必须原文注入：对照的价值就在「一字未改的你」vs「旧结论」，
        # 截断版会让人对着残缺稿找分歧，找出的是截断的分歧不是方案的分歧。
        if answer:
            notices.append(f"【你的独立方案（原样）】\n{answer['content']}")
            included.insert(0, _entry(answer, "independent_answer", len(notices[-1])))
        else:
            notices.append("（当前没有可读的独立方案，直接对照下方旧记忆即可）")
    if view == "blind-review":
        notices.append(BLIND_NOTICE)
    elif view == "cross-check":
        notices.append(CROSS_CHECK_NOTICE)

    parts = list(notices)
    if always_kept:
        # 常驻规则**不截断**：它是规则不是摘要，剪到 PREVIEW_LEN 会把最要命那半句
        # （例如「他只有这一个主号，任何需要登录他账号的方案一律否决」）切掉。
        # 预算已经统一在上方按成本裁剪过，这里必须完整渲染。
        parts.append(f"{ALWAYS_HEADER}\n{format_hits(always_kept, preview=False, show_successor=not scope.categories)}")
    if digest_view:
        # 放在常驻之后、相关之前：规则最大，历史进度次之，参考资料最后
        parts.append(f"{DIGEST_HEADER}\n{digest_view}")
        included.insert(len(always_kept) + bool(answer), {"id": digest_id, "type": "digest",
                                                         "reason": "digest_trimmed" if digest_trimmed else "previous_session",
                                                         "chars": len(parts[-1]), "source": d["session_id"]})
    if kept:
        # 相关记忆默认**完整注入**：结论的关键半句常在尾部，截断等于让模型
        # 对着残缺稿做判断。预算已按实际注入长度扣过，这里渲染口径必须一致。
        # 配置 recall_preview>0 时回到预览风格（多而短），截断长度可配。
        related = format_hits(kept, preview=preview_len > 0, preview_len=preview_len, show_successor=not scope.categories)
        parts.append(f"{RELATED_HEADER}\n{related}")
    context = "\n".join(parts)

    return {
        "context": context, "hits": len(injected), "blocked": False,
        "mode": mode, "reason": "" if context else "无相关记忆", "memories": [m["id"] for m, _ in injected],
        "project": project, "digest": bool(digest_view), "digest_id": digest_id,
        "categories": list(scope.categories),
        "included": included, "skipped": skipped,
        "view": view, "af_phase": af,
        "budget": {
            "char_budget": related_budget, "used": used, "related_available": char_budget,
            "always_budget": always_budget, "always_used": used_always, "mandatory_chars": mandatory_chars,
            "skipped": skipped_by_budget, "limit": limit, "overflow": overflow, "total_chars": len(context),
            "related_header_chars": related_header_chars if kept else 0,
        },
    }


def _entry(memory: dict, reason: str, chars: int, score: float | None = None) -> dict:
    entry = {"id": memory["id"], "type": "memory", "reason": reason, "chars": chars,
             "source": memory.get("source", ""), "agent": memory.get("agent", ""),
             "category": memory.get("category", "uncategorized")}
    if score is not None:
        entry["score"] = round(score, 3)
    return entry
