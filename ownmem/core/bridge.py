# -*- coding: utf-8 -*-
"""Bind hooks and MCP to a specific client instance; retain the manual CLI session cursor."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime

from . import audit, db

# 桥接值的新鲜度窗口：hook 每次召回都会刷新 ts，超窗视为上一段对话的残留
DEFAULT_TTL_SECONDS = 12 * 3600


class SessionBindingError(ValueError):
    """No verified identity is available for the current chat."""


def client_id(agent: str) -> str:
    from .proc import chat_host

    return os.environ.get("OWNMEM_CLIENT_ID", "").strip() or chat_host(agent)


def require_client_session(conn: sqlite3.Connection, agent: str, client: str) -> str:
    sid = read(conn, agent, client=client) if client else ""
    if sid and conn.execute("SELECT 1 FROM sessions WHERE id=? AND ended_at=''", (sid,)).fetchone():
        return sid
    raise SessionBindingError("无法确认当前聊天的会话 ID，已暂停记忆读写。请检查 hook 配置、重开客户端或显式指定会话 ID。")


def key(agent: str, client: str = "") -> str:
    """桥接设置的键名。"""
    return f"active_session:{agent or 'unknown'}" + (f":client:{client}" if client else "")


def write(conn: sqlite3.Connection, agent: str, session_id: str, *, client: str = "") -> bool:
    """记下「该 agent 当前活跃的是哪个会话」，供另一侧的进程对齐。"""
    sid = (session_id or "").strip()
    if not sid:
        return False
    with db.transaction(conn):
        setting = key(agent, client)
        previous = db.get_setting(conn, setting)
        if client and previous and read(conn, agent, ttl=0, client=client) != sid:
            # One host process may multiplex chats. Keep the binding ambiguous until it restarts.
            db.set_setting(conn, setting, '{}')
            return False
        db.set_setting(conn, setting, json.dumps({"sid": sid, "ts": audit.now()}))
    return True


def read(conn: sqlite3.Connection, agent: str, ttl: int = DEFAULT_TTL_SECONDS, *, client: str = "") -> str:
    """读出桥接会话；返回空串表示不可用（没有 / 已过期 / 格式坏掉）。

    返回空串时调用方应当新建一个会话，而不是拿一个不知所谓的字符串去用——
    拿错会话的代价比新建会话大得多，那会直接绕过当前会话的模式闸门。
    """
    raw = (db.get_setting(conn, key(agent, client), "") or "").strip()
    if not raw:
        return ""

    # 新格式：JSON，带时间戳
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
            sid = str(data.get("sid", "")).strip()
            ts_raw = str(data.get("ts", ""))
        except (json.JSONDecodeError, TypeError, AttributeError):
            return ""
        if not sid:
            return ""
        if ttl > 0:
            if not ts_raw:
                return ""
            try:
                ts = datetime.fromisoformat(ts_raw)
            except ValueError:
                return ""  # 时间戳坏了，宁可不用，也别拿一个不知年代的会话
            now = datetime.now().astimezone()
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=now.tzinfo)
            if (now - ts).total_seconds() > ttl:
                return ""
        return sid

    # 老格式：纯 sid 字符串（没有时间戳，无从判断新鲜度）。
    # 兼容保留——它至少是个合法会话 id，比整个 JSON 串强。
    # 下一次 bridge.write 会把它覆盖成 JSON。
    return raw
