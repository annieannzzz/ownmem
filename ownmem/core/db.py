# -*- coding: utf-8 -*-
"""SQLite 存储层：连接管理、表结构、路径解析。

为什么用 SQLite 而不是 jsonl：
  - 三个写入方（hook 子进程 / MCP server / WebUI）会并发，SQLite 的 WAL 模式
    天然支持多进程读写，不需要自己维护文件锁
  - 审计日志需要「只增不改」的追加语义，单表 insert 最省心
  - 全部标准库，零依赖，数据仍 100% 在本地
"""

from __future__ import annotations

import itertools
import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

DEFAULT_HOME = Path.home() / ".ownmem"

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=8000;

-- 记忆本体
-- kind：三本账（v2）。conclusion=结论账 / process=过程账 / pitfall=踩坑账
-- project：项目隔离（v2）。''=全局（所有项目可见），其余=只在该项目里召回
-- superseded_by：取代链（v3）。被推翻的旧条不删，指向取代它的新条 id；
--                非空 = 已作废，默认不再注入（但保留可查，历史可追溯）
-- supersedes：反向指针，新条记得自己推翻了谁
-- recurred / recurred_agents：踩坑计数器（v3）。同一坑被再次踩中 → 累计次数，
--                agents 记"谁栽过"，跨 agent 的坑权重更高
CREATE TABLE IF NOT EXISTS memories (
    id          TEXT PRIMARY KEY,
    content     TEXT NOT NULL,
    importance  TEXT NOT NULL DEFAULT 'normal',
    tags        TEXT NOT NULL DEFAULT '[]',
    source      TEXT NOT NULL DEFAULT 'unknown',
    agent       TEXT NOT NULL DEFAULT 'unknown',
    session_id  TEXT NOT NULL DEFAULT '',
    kind        TEXT NOT NULL DEFAULT 'conclusion',
    category    TEXT NOT NULL DEFAULT 'uncategorized',
    project     TEXT NOT NULL DEFAULT '',
    superseded_by     TEXT NOT NULL DEFAULT '',
    supersedes        TEXT NOT NULL DEFAULT '',
    recurred          INTEGER NOT NULL DEFAULT 0,
    recurred_agents   TEXT NOT NULL DEFAULT '[]',
    last_recurred_at  TEXT NOT NULL DEFAULT '',
    evidence_ids      TEXT NOT NULL DEFAULT '[]',
    effective_on      TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL DEFAULT '',
    hits        INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'active'   -- active | archived | trashed
);

CREATE INDEX IF NOT EXISTS idx_mem_status  ON memories(status);
CREATE INDEX IF NOT EXISTS idx_mem_agent   ON memories(agent);
CREATE INDEX IF NOT EXISTS idx_mem_created ON memories(created_at);

-- 会话与模式（隐身/白纸的最小状态单元）
-- project：本会话归属项目，写入与召回都按它过滤（''=全局）
-- view：会话视角（v4）。normal=全量 / result-only=只看结论 / blind-review=盲审 /
--       cross-check=交叉验证。mode 管「能不能读」，view 管「读的时候看到什么」，
--       两个维度正交：blank/ghost 仍整体断读，view 只在可读时有意义。
CREATE TABLE IF NOT EXISTS sessions (
    id          TEXT PRIMARY KEY,
    agent       TEXT NOT NULL DEFAULT 'unknown',
    mode        TEXT NOT NULL DEFAULT 'normal',   -- normal | incognito | blank | ghost
    view        TEXT NOT NULL DEFAULT 'normal',   -- normal | result-only | blind-review | cross-check
    categories  TEXT NOT NULL DEFAULT '',
    project     TEXT NOT NULL DEFAULT '',
    started_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    ended_at    TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT ''
);

-- 会话沉淀（v2 3.1）：会话结束时把「这次干到哪了」落成一行，
-- 下次在同一项目里开新会话时由召回注入——这是跨对话延续感的来源。
CREATE TABLE IF NOT EXISTS session_digests (
    id          TEXT PRIMARY KEY,
    session_id  TEXT NOT NULL UNIQUE,
    agent       TEXT NOT NULL DEFAULT 'unknown',
    project     TEXT NOT NULL DEFAULT '',
    mode        TEXT NOT NULL DEFAULT '',
    started_at  TEXT NOT NULL DEFAULT '',
    ended_at    TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT '',
    text        TEXT NOT NULL,                    -- 渲染好的沉淀正文（注入用）
    writes      TEXT NOT NULL DEFAULT '[]',       -- 本次写入的记忆摘要（JSON）
    topics      TEXT NOT NULL DEFAULT '[]',       -- 本次接触到的话题（JSON）
    recalls     INTEGER NOT NULL DEFAULT 0,
    writes_n    INTEGER NOT NULL DEFAULT 0,
    blocked_n   INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);

-- 审计日志：只增不改，产品可信度的地基
CREATE TABLE IF NOT EXISTS audit_log (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    event       TEXT NOT NULL,   -- recall | recall_blocked | write | write_blocked | promote | delete | wipe | mode | session_end
    agent       TEXT NOT NULL DEFAULT 'unknown',
    session_id  TEXT NOT NULL DEFAULT '',
    memory_id   TEXT NOT NULL DEFAULT '',
    detail      TEXT NOT NULL DEFAULT '',
    mode        TEXT NOT NULL DEFAULT '',
    turn_id     TEXT NOT NULL DEFAULT '',
    staged_id   TEXT NOT NULL DEFAULT '',
    metadata    TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_audit_session ON audit_log(session_id);
CREATE INDEX IF NOT EXISTS idx_audit_ts      ON audit_log(ts);

-- 设置项
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


# 表结构版本号。结构变了就 +1，connect() 会自动重跑一次 DDL。
# v1 → v2：三本账（kind）、项目隔离（project）、会话沉淀表（session_digests）
# v2 → v3：取代链（superseded_by / supersedes）、踩坑计数器（recurred / recurred_agents）
# v3 → v4：会话视角（sessions.view）
# v4 → v5：逐轮审计、待定条目关联、记忆来源和生效日期
# v5 → v6：记忆用途分类、会话分类范围
# v6 → v7：审计按 memory_id 的索引（治理/硬删除/沉淀重建都按它查）
SCHEMA_VERSION = 7

# 探测时要确认存在的表（主判据是 user_version，这只是兜底）
_REQUIRED_TABLES = ("memories", "sessions", "audit_log", "settings", "session_digests")

# 补列之后才能建的索引：新列在 executescript 执行时还不存在（旧库），
# 所以这类索引必须等到 _upgrade() 跑完再建，否则 executescript 直接报错。
_POST_UPGRADE_DDL = """
CREATE INDEX IF NOT EXISTS idx_mem_project ON memories(project);
CREATE INDEX IF NOT EXISTS idx_mem_kind    ON memories(kind);
CREATE INDEX IF NOT EXISTS idx_mem_category ON memories(category, status);
CREATE INDEX IF NOT EXISTS idx_mem_super   ON memories(superseded_by);
CREATE INDEX IF NOT EXISTS idx_digest_project ON session_digests(project, created_at);
CREATE INDEX IF NOT EXISTS idx_audit_stage ON audit_log(session_id, staged_id) WHERE staged_id<>'';
CREATE INDEX IF NOT EXISTS idx_audit_turn ON audit_log(session_id, event, seq);
CREATE INDEX IF NOT EXISTS idx_audit_memory ON audit_log(memory_id, event, session_id);
"""


def home_dir() -> Path:
    """数据目录：OWNMEM_HOME 环境变量优先，默认 ~/.ownmem。"""
    p = Path(os.environ.get("OWNMEM_HOME", str(DEFAULT_HOME)))
    p.mkdir(parents=True, exist_ok=True)
    return p


def db_path() -> Path:
    return home_dir() / "ownmem.db"


_initialized: set[str] = set()
# 首连互斥：webui / 网关是多线程服务，两个请求同时触发首次 DDL 会竞跑
# （executescript 里的 journal_mode=WAL 要独占锁），输的那条连接抛
# database is locked 直接打出 traceback——锁一下只付一次纳秒级开销。
_init_lock = threading.Lock()


def _schema_ready(conn: sqlite3.Connection) -> bool:
    """库结构是否已是当前版本。

    每次连接都重跑一遍 DDL 要 ~95ms（实测），而探测只要 <1ms——
    hook 是每个用户回车都新起一个进程，这笔开销每天要付上千次，
    所以这里值得多写几行。

    主判据是 SQLite 自带的 user_version（4 字节，存在库头里，读一次即可）；
    再补四次极轻探测，防「版本号对但表被手工删过」这种极端情况。
    """
    try:
        if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            return False
        for table in _REQUIRED_TABLES:
            conn.execute(f"SELECT 1 FROM {table} LIMIT 1")
        return True
    except sqlite3.DatabaseError:
        return False


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _upgrade(conn: sqlite3.Connection) -> None:
    """旧库补列（幂等）。

    CREATE TABLE IF NOT EXISTS 只对「表不存在」生效，对有数据的旧表一个字都不会改——
    所以 v2 新增的 kind / project 必须显式 ALTER。加列对 SQLite 是纯元数据操作，
    不重写数据、不动已有行，旧库升级是安全的；已有 96 条记忆会落到默认值上
    （kind=conclusion，project='' 即全局），召回行为与升级前完全一致。
    """
    mem_cols = _columns(conn, "memories")
    if "kind" not in mem_cols:
        conn.execute("ALTER TABLE memories ADD COLUMN kind TEXT NOT NULL DEFAULT 'conclusion'")
    if "category" not in mem_cols:
        conn.execute("ALTER TABLE memories ADD COLUMN category TEXT NOT NULL DEFAULT 'uncategorized'")
    if "project" not in mem_cols:
        conn.execute("ALTER TABLE memories ADD COLUMN project TEXT NOT NULL DEFAULT ''")
    # v3：全部给空默认值 = 旧数据「没有被取代过、没复发过」，行为与升级前一致
    if "superseded_by" not in mem_cols:
        conn.execute("ALTER TABLE memories ADD COLUMN superseded_by TEXT NOT NULL DEFAULT ''")
    if "supersedes" not in mem_cols:
        conn.execute("ALTER TABLE memories ADD COLUMN supersedes TEXT NOT NULL DEFAULT ''")
    if "recurred" not in mem_cols:
        conn.execute("ALTER TABLE memories ADD COLUMN recurred INTEGER NOT NULL DEFAULT 0")
    if "recurred_agents" not in mem_cols:
        conn.execute("ALTER TABLE memories ADD COLUMN recurred_agents TEXT NOT NULL DEFAULT '[]'")
    if "last_recurred_at" not in mem_cols:
        conn.execute("ALTER TABLE memories ADD COLUMN last_recurred_at TEXT NOT NULL DEFAULT ''")
    if "evidence_ids" not in mem_cols:
        conn.execute("ALTER TABLE memories ADD COLUMN evidence_ids TEXT NOT NULL DEFAULT '[]'")
    if "effective_on" not in mem_cols:
        conn.execute("ALTER TABLE memories ADD COLUMN effective_on TEXT NOT NULL DEFAULT ''")
    ses_cols = _columns(conn, "sessions")
    if "project" not in ses_cols:
        conn.execute("ALTER TABLE sessions ADD COLUMN project TEXT NOT NULL DEFAULT ''")
    if "view" not in ses_cols:
        conn.execute("ALTER TABLE sessions ADD COLUMN view TEXT NOT NULL DEFAULT 'normal'")
    if "categories" not in ses_cols:
        conn.execute("ALTER TABLE sessions ADD COLUMN categories TEXT NOT NULL DEFAULT ''")
    audit_cols = _columns(conn, "audit_log")
    for column, default in (("turn_id", ""), ("staged_id", ""), ("metadata", "{}")):
        if column not in audit_cols:
            conn.execute(f"ALTER TABLE audit_log ADD COLUMN {column} TEXT NOT NULL DEFAULT '{default}'")
    if "staged_id" not in audit_cols:
        # Legacy events have no reliable link to a live or previously discarded candidate.
        from .audit import redact_legacy_staging

        redact_legacy_staging(conn)


def connect(path: Path | None = None) -> sqlite3.Connection:
    """打开连接并确保表结构存在（幂等）。

    「已初始化」有两层记忆：进程内用集合缓存（同一进程只探测一次），
    进程外靠库里的 user_version——新进程不必重跑 DDL。
    """
    p = path or db_path()
    conn = sqlite3.connect(str(p), timeout=8.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    key = str(p)
    try:
        if key not in _initialized:
            with _init_lock:
                if key not in _initialized:
                    version = conn.execute("PRAGMA user_version").fetchone()[0]
                    if version > SCHEMA_VERSION:
                        # 旧版程序打开新版库：绝不能把 user_version 写回去降级。
                        # 迁移只保证「旧的升到新的」，反向没有保证，降级写会让
                        # 新版下次启动时重跑迁移。
                        raise RuntimeError(
                            f"数据库结构版本 {version} 高于本程序支持的 {SCHEMA_VERSION}，"
                            "请升级 OwnMem 后再打开（不会修改这库）。"
                        )
                    if not _schema_ready(conn):
                        conn.executescript(SCHEMA)
                        with transaction(conn):
                            _upgrade(conn)
                            for statement in _POST_UPGRADE_DDL.split(";"):
                                if statement.strip():
                                    conn.execute(statement)
                            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                    _initialized.add(key)
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection):
    """把一组写操作包进一个事务：要么全成，要么全不成，且只刷一次盘。

    为什么需要它：连接是 autocommit（isolation_level=None），逐条 execute
    各自成一个事务、各自 fsync——召回一次要写十几条审计，就是十几次刷盘。
    包起来之后一次 COMMIT 只刷一次，并发写也拿到原子性（待定区的
    读-改-写不再怕两个进程互相覆盖）。

    可重入：已在一个事务里时用 SAVEPOINT 参与外层事务。SQLite 不允许事务
    嵌套，但 savepoint 允许：内层失败只回滚内层，外层仍可继续或整体回滚。
    （早期实现是直接 yield 不建 savepoint：内层异常被外层调用方捕获后，
    内层已写的部分会随外层 COMMIT 一起提交，「要么全成要么全不成」不成立。）
    """
    if conn.in_transaction:
        name = f"ownmem_sp_{next(_sp_counter)}"
        conn.execute(f"SAVEPOINT {name}")
        try:
            yield
        except BaseException:
            conn.execute(f"ROLLBACK TO {name}")
            conn.execute(f"RELEASE {name}")
            raise
        else:
            conn.execute(f"RELEASE {name}")
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


_sp_counter = itertools.count(1)


# ---------------------------------------------------------------------------
# 设置项（简单 KV）
# ---------------------------------------------------------------------------
def get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
