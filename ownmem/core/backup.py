# -*- coding: utf-8 -*-
"""全量备份与恢复：整本账带走，也能完整搬回来。

为什么单独一层：导出散在 CLI 与审计台两处、口径还不一致（CLI 缺审计、
Web 缺会话/沉淀/设置），而「数据 100% 归你」的产品承诺必须包含**可恢复**——
只能导出不能导入的备份是断头路。这里把口径统一成一份：

  memories / trash / audit / sessions / digests / settings 全带走。

会话桥接（active_session:*）与先答后对（af:*）是进程间临时状态，
不属于「账」，导出时剔除，免得把上一台机器的会话残影带到新环境。

两种恢复语义：
  - merge（默认）：按 id 补进缺失的记忆/会话/沉淀，已有的不动；
    审计流水不合并（只增的账本不该被外来历史插队），要完整恢复用 replace。
  - replace：清空后整本还原（含审计），用于迁移/回滚，必须显式确认。
"""

from __future__ import annotations

from datetime import date
import json
import sqlite3

from . import audit, categories, db

# 临时状态键的前缀：不是账，不参与备份
TRANSIENT_PREFIXES = ("active_session:", "af:", "af_answer:", "agy_last_prompt:")

TABLES = ("memories", "sessions", "session_digests", "audit_log", "settings")
FORMAT_VERSION = 1
ROW_TABLES = {
    "memories": "memories", "archived": "memories", "trash": "memories", "sessions": "sessions",
    "digests": "session_digests", "audit": "audit_log",
}


def _rows(conn: sqlite3.Connection, sql: str) -> list[dict]:
    return [dict(r) for r in conn.execute(sql).fetchall()]


def full_export(conn: sqlite3.Connection, *, version: str = "") -> dict:
    """整本账的一个快照。纯读，不改任何数据。"""
    # A deferred snapshot works in WAL mode without taking the write lock.
    conn.execute("SAVEPOINT ownmem_export")
    try:
        return _export_snapshot(conn, version)
    finally:
        conn.execute("RELEASE ownmem_export")


def _export_snapshot(conn: sqlite3.Connection, version: str) -> dict:
    settings = {
        r["key"]: r["value"]
        for r in conn.execute("SELECT key, value FROM settings").fetchall()
        if not r["key"].startswith(TRANSIENT_PREFIXES)
    }
    return {
        "app": "OwnMem",
        "format_version": FORMAT_VERSION,
        "version": version,
        "exported_at": audit.now(),
        "note": "整本账带走：热记忆、冷归档、回收站、审计流水、会话、沉淀、设置全在里面。",
        "memories": _rows(conn, "SELECT * FROM memories WHERE status='active' ORDER BY created_at"),
        "archived": _rows(conn, "SELECT * FROM memories WHERE status='archived' ORDER BY updated_at"),
        "trash": _rows(conn, "SELECT * FROM memories WHERE status='trashed' ORDER BY updated_at"),
        "audit": _rows(conn, "SELECT * FROM audit_log ORDER BY seq"),
        "sessions": _rows(conn, "SELECT * FROM sessions ORDER BY started_at"),
        "digests": _rows(conn, "SELECT * FROM session_digests ORDER BY created_at"),
        "settings": settings,
    }


def _table_cols(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _validate_rows(conn: sqlite3.Connection, section: str, rows: list) -> None:
    schema = conn.execute(f"PRAGMA table_info({ROW_TABLES[section]})").fetchall()
    required = {col["name"] for col in schema if col["notnull"] and col["dflt_value"] is None}
    if section != "audit":
        required.add("id")
    json_lists = {
        "memories": ("tags", "recurred_agents", "evidence_ids"),
        "archived": ("tags", "recurred_agents", "evidence_ids"),
        "trash": ("tags", "recurred_agents", "evidence_ids"),
        "digests": ("writes", "topics"),
    }.get(section, ())
    for i, row in enumerate(rows, 1):
        prefix = f"备份 {section} 第 {i} 条"
        if not isinstance(row, dict):
            raise ValueError(f"{prefix}不是对象。")
        for col in schema:
            key = col["name"]
            if key not in row:
                if key in required:
                    raise ValueError(f"{prefix}缺少字段 {key}。")
                continue
            value = row[key]
            expected = int if col["type"] == "INTEGER" else str
            if type(value) is not expected or (key in ("id", "session_id") and key in required and not value.strip()):
                raise ValueError(f"{prefix}的 {key} 字段无效。")
            if type(value) is int and not -(2**63) <= value < 2**63:
                raise ValueError(f"{prefix}的 {key} 字段超出整数范围。")
        for key in json_lists:
            if key not in row:
                continue
            try:
                items = json.loads(row[key])
            except ValueError:
                items = None
            if not isinstance(items, list):
                raise ValueError(f"{prefix}的 {key} 不是合法的 JSON 数组。")
            if key == "writes":
                valid = all(isinstance(w, dict) and all(isinstance(w.get(k), str)
                            for k in ("id", "content", "kind")) for w in items)
            elif key == "topics":
                valid = all(isinstance(t, str) or (isinstance(t, dict) and all(
                    isinstance(t.get(k), str) for k in ("id", "label"))) for t in items)
            else:
                valid = all(isinstance(item, str) for item in items)
            if not valid:
                raise ValueError(f"{prefix}的 {key} 包含无效条目。")
        if section in ("memories", "archived", "trash"):
            if "category" in row:
                categories.validate(row["category"])
            expected_status = {"trash": "trashed", "archived": "archived"}.get(section, "active")
            if row.get("status", expected_status) != expected_status:
                raise ValueError(f"{prefix}的 status 和所在集合不一致。")
            day = row.get("effective_on", "")
            if day:
                try:
                    valid_day = date.fromisoformat(day).isoformat() == day
                except ValueError:
                    valid_day = False
                if not valid_day:
                    raise ValueError(f"{prefix}的生效日期无效。")
        if section == "sessions" and "categories" in row:
            categories.parse_scope(row["categories"])


def _validate_bundle(conn: sqlite3.Connection, bundle: dict, *, complete: bool) -> None:
    for section in ROW_TABLES:
        # 旧版备份不含 archived 字段，允许省略以保持向后兼容
        optional = section == "archived"
        rows = bundle.get(section, [] if (not complete or optional) else None)
        if not isinstance(rows, list):
            raise ValueError(f"备份缺少有效的 {section} 数组。")
        _validate_rows(conn, section, rows)
    settings = bundle.get("settings", {} if not complete else None)
    if not isinstance(settings, dict) or not all(
        isinstance(k, str) and k and isinstance(v, str) for k, v in settings.items()
    ):
        raise ValueError("备份缺少有效的 settings 对象（键和值均须为字符串）。")


def _insert_rows(
    conn: sqlite3.Connection, table: str, rows: list[dict],
    *, ignore: bool, drop_seq: bool = False,
) -> int:
    """按当前表结构白名单插行：备份来自旧版本/新版本时，多余或缺的列都不炸。

    行不是 dict 的直接跳过（结构坏但不缺 app 标记的 bundle 不该让
    row.items() 抛 AttributeError 打穿整个导入）。"""
    if not rows:
        return 0
    cols = _table_cols(conn, table)
    n = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        data = {
            k: v for k, v in row.items()
            if k in cols and not (drop_seq and k == "seq")
        }
        if not data:
            continue
        keys = list(data.keys())
        verb = "INSERT OR IGNORE" if ignore else "INSERT"
        sql = (
            f"{verb} INTO {table}({','.join(keys)}) "
            f"VALUES({','.join('?' * len(keys))})"
        )
        cur = conn.execute(sql, [data[k] for k in keys])
        n += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    return n


def _sanitize_memories(rows: list, *, status: str) -> list:
    """记忆行入库前的归一化：importance/kind/status 归到合法枚举。

    备份导入是绕过 store.add 的旁路（列白名单原样插行），字段可以
    被外部 bundle 篡改成任意字符串——正常写路径会把它们归一化，这里
    不做的话：非法 importance 会顺着 API 流进前端兜底分支（未转义的
    innerHTML 插值），非法 status 会让条目从召回/列表里凭空消失。
    """
    from .store import VALID_IMPORTANCE, VALID_KINDS

    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        row = dict(row)
        if row.get("importance") not in VALID_IMPORTANCE:
            row["importance"] = "normal"
        if row.get("kind") not in VALID_KINDS:
            row["kind"] = "conclusion"
        row["status"] = status
        out.append(row)
    return out


def import_bundle(
    conn: sqlite3.Connection, bundle: dict, *, replace: bool = False,
) -> dict:
    """把一份 full_export 快照恢复进当前库。返回各类新增/恢复的计数。

    replace=True 会先清空本库的账本表——调用方必须先拿到用户明确确认。
    """
    if not isinstance(bundle, dict) or bundle.get("app") != "OwnMem":
        raise ValueError("不是 OwnMem 的备份文件（缺 app 标记）。")
    if "format_version" in bundle and (
        type(bundle["format_version"]) is not int or bundle["format_version"] != FORMAT_VERSION
    ):
        raise ValueError("不支持此备份格式版本，请用兼容版本的 OwnMem 恢复。")
    _validate_bundle(conn, bundle, complete=replace or "format_version" in bundle)
    memories = bundle.get("memories", [])
    archived = bundle.get("archived", [])
    trash = bundle.get("trash", [])
    sessions = bundle.get("sessions", [])
    digests = bundle.get("digests", [])
    settings = bundle.get("settings", {})
    audit_rows = bundle.get("audit", [])

    added = {"memories": 0, "archived": 0, "trash": 0, "sessions": 0, "digests": 0,
             "settings": 0, "audit": 0}
    with db.transaction(conn):
        if replace:
            for table in TABLES:
                conn.execute(f"DELETE FROM {table}")
        added["memories"] = _insert_rows(
            conn, "memories", _sanitize_memories(memories, status="active"), ignore=not replace)
        added["archived"] = _insert_rows(
            conn, "memories", _sanitize_memories(archived, status="archived"), ignore=not replace)
        added["trash"] = _insert_rows(
            conn, "memories", _sanitize_memories(trash, status="trashed"), ignore=not replace)
        added["sessions"] = _insert_rows(conn, "sessions", sessions, ignore=not replace)
        added["digests"] = _insert_rows(conn, "session_digests", digests, ignore=not replace)
        clean_settings = [
            {"key": k, "value": v} for k, v in settings.items()
            if not str(k).startswith(TRANSIENT_PREFIXES)
        ]
        added["settings"] = _insert_rows(
            conn, "settings", clean_settings, ignore=not replace,
        )
        if replace:
            # 审计只在整本还原时恢复：seq 交给 AUTOINCREMENT 重新编号，
            # 原始时间戳与事件顺序原样保留。merge 不动现有账本。
            added["audit"] = _insert_rows(conn, "audit_log", audit_rows, ignore=False, drop_seq=True)
            audit.redact_legacy_staging(conn)
        audit.log(
            conn, "backup_restore",
            detail=(
                f"{'整本还原' if replace else '合并导入'}备份（导出时间 "
                f"{bundle.get('exported_at', '?')}）：记忆 +{added['memories']}、"
                f"冷归档 +{added['archived']}、回收站 +{added['trash']}、"
                f"会话 +{added['sessions']}、沉淀 +{added['digests']}、"
                f"设置 +{added['settings']}、审计 +{added['audit']}"
            ),
        )
    return added


def backup_file(conn: sqlite3.Connection, dest) -> int:
    """SQLite 在线备份：WAL 模式下也拿到一致快照，不用停服务、不用拷 wal。

    返回备份文件的字节数。dest 是 pathlib.Path 或 str。
    """
    from pathlib import Path
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    out = sqlite3.connect(str(dest))
    try:
        conn.backup(out)
    finally:
        out.close()
    return dest.stat().st_size
