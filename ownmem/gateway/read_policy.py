"""Visibility rules shared by automatic recall and model-facing tools."""

from collections.abc import Iterable
from dataclasses import dataclass
import sqlite3

from ..core import audit, sessions


@dataclass(frozen=True)
class ReadScope:
    mode: str
    view: str
    phase: str
    project: str
    categories: tuple[str, ...] = ()

    @classmethod
    def for_session(cls, conn: sqlite3.Connection, sid: str, project: str = "") -> "ReadScope":
        return cls(sessions.get_mode(conn, sid), sessions.get_view(conn, sid),
                   sessions.af_phase(conn, sid), sessions.resolve_project(conn, sid, project),
                   sessions.get_categories(conn, sid))

    @property
    def can_read(self) -> bool:
        return sessions.MODES[self.mode]["read"]

    def refusal(self, *, mixed_history: bool = False, conclusions: bool = False) -> str:
        if not self.can_read:
            return f"（当前 {self.mode} 模式：不读取任何历史记忆）"
        if self.phase == "independent":
            return "（先答后对：独立作答阶段不读取历史记忆）"
        if self.view == "blind-review" and (mixed_history or conclusions):
            return "（盲审视角：不读取其他方案与历史进度）"
        if self.view == "result-only" and mixed_history:
            return "（只看结论视角：不读取可能包含过程账的历史记录）"
        return ""

    def allows_project(self, project: str) -> bool:
        # An unassigned session intentionally has unrestricted project visibility.
        return not self.project or project in ("", self.project)

    def allows_category(self, category: str) -> bool:
        return not self.categories or category in self.categories

    def allows_memory(self, mem: dict, *, pinned: bool = False) -> bool:
        if not self.can_read or not self.allows_project(mem.get("project") or ""):
            return False
        if not self.allows_category(mem.get("category") or "uncategorized"):
            return False
        if pinned:
            return True  # Always rules still go through recall's keyword and budget gates.
        if self.phase == "independent":
            return False
        kind = mem.get("kind") or "conclusion"
        if self.view == "blind-review":
            return kind == "pitfall"
        return self.view != "result-only" or kind != "process"


def log_reads(conn: sqlite3.Connection, memories: Iterable[dict], *, sid: str, agent: str, mode: str,
              event: str = "recall", turn_id: str = "") -> None:
    seen: set[str] = set()
    for mem in memories:
        mid = mem["id"]
        if mid in seen:
            continue
        # Do not reintroduce an excerpt if purge won the race after the read.
        if conn.execute("SELECT 1 FROM memories WHERE id=?", (mid,)).fetchone():
            audit.log(conn, event, agent=agent, session_id=sid, memory_id=mid,
                      detail=audit.detail(mem["content"], 80), mode=mode, turn_id=turn_id)
        seen.add(mid)


def log_mcp_query(conn: sqlite3.Connection, memories: Iterable[dict], *, sid: str, agent: str,
                  mode: str, tool: str, digest_id: str = "") -> None:
    from uuid import uuid4

    request_id = uuid4().hex
    audit.log(conn, "mcp_read_request", agent=agent, session_id=sid, mode=mode,
              detail=tool, memory_id=digest_id, turn_id=request_id)
    log_reads(conn, memories, sid=sid, agent=agent, mode=mode, event="mcp_read", turn_id=request_id)
