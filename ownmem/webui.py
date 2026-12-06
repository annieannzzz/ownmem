# -*- coding: utf-8 -*-
"""OwnMem Web 审计台（标准库 http.server，零依赖）。

页面本体在 webui_page.PAGE（纯字符串模块），本文件只管服务端逻辑。

页面回答三个问题：
  1. 我的 agent 到底记了什么？（记忆仓库）
  2. 谁在什么时候动了记忆？（审计流水）
  3. 有没有背着我存东西？（拦截记录 + 待定区）
"""

from __future__ import annotations

import datetime
import json
import os
import sys
import threading
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from .core import audit, backup, categories, db, dedup, digest as digest_mod, proc, sessions
from .core.store import KIND_LABELS, MemoryStore
from .gateway import policy, status as gateway_status
from .gateway.recall import recall_context

from .webui_page import PAGE  # noqa: E402  (页面本体，纯字符串)


class QuietServer(ThreadingHTTPServer):
    """浏览器中途关页面/断连时别刷 traceback，安静处理。

    daemon_threads=False：停机时等在途请求写完再退。默认的 True 会让
    「停止服务」硬杀正在执行的写线程——删除+记账拆在两个事务里的场景
    会留下「记忆已删、审计摘录还没清」的半写状态，对隐私工具是实质违约。
    （Handler.timeout 兜底：卡死的连接不会让优雅停机变成无限等待。）
    """

    daemon_threads = False

    def handle_error(self, request, client_address):
        # sys.exc_info()[1] 而非 sys.exception()：后者 3.11 才有，
        # 而本项目声明支持 3.10——别在错误处理器里再炸一次。
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


_SERVER = None  # 当前 HTTPServer 实例，供 /api/shutdown 优雅停机


def _int_qs(qs: dict, key: str, default: int, cap: int = 10000) -> int:
    """query 里的整数参数：非法值回落默认，不让一个坏参数炸掉整个请求。
    cap 封顶：?limit=1e9 这种值不该被当真，否则一次查询就能拖垮内存。"""
    try:
        return min(cap, max(1, int(qs.get(key, [default])[0])))
    except (TypeError, ValueError):
        return default


def _offset_qs(qs: dict, key: str = "offset") -> int:
    try:
        return max(0, int(qs.get(key, ["0"])[0]))
    except (TypeError, ValueError):
        return 0


ACTIVITY_DAYS = 14
_WRITE_EVENTS = ("write", "promote", "supersede", "recur", "kind_promote")
_BLOCK_EVENTS = (
    "write_blocked", "recall_blocked", "write_triage_reject", "write_triage_stage",
)


def _activity(conn, days: int = ACTIVITY_DAYS) -> list[dict]:
    """最近 N 天的读写/拦截强度，按天补齐空档。

    总览上那条「动静」刻度条靠它——审计流水 90% 以上是召回注入，
    只看总量会把「其实这几天什么都没干」误读成「很活跃」，所以分层：
    n=当天全部事件，w=写入类，b=拦截类。
    """
    rows = conn.execute(
        "SELECT substr(ts,1,10) d, COUNT(*) n,"
        " SUM(CASE WHEN event IN (%s) THEN 1 ELSE 0 END) w,"
        " SUM(CASE WHEN event IN (%s) THEN 1 ELSE 0 END) b"
        " FROM audit_log GROUP BY d"
        % (",".join("?" * len(_WRITE_EVENTS)), ",".join("?" * len(_BLOCK_EVENTS))),
        (*_WRITE_EVENTS, *_BLOCK_EVENTS),
    ).fetchall()
    by_day = {r["d"]: r for r in rows}
    today = datetime.date.today()
    out = []
    for i in range(days - 1, -1, -1):
        day = (today - datetime.timedelta(days=i)).isoformat()
        r = by_day.get(day)
        out.append({
            "day": day,
            "n": r["n"] if r else 0,
            "w": r["w"] if r else 0,
            "b": r["b"] if r else 0,
        })
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = f"OwnMem/{__version__}"
    # 单请求的 socket 超时：挡住「永不发完的请求」把线程（和优雅停机）拖死
    timeout = 60

    def log_message(self, fmt, *args):  # 静默
        pass

    def _guard(self, need_ui_header: bool) -> bool:
        """本机服务的基本防护（审计台存的是隐私，值得这三道闸）：
          1. Host 校验——挡 DNS 重绑定（攻击页把自己的域名解析到 127.0.0.1）
          2. Origin 校验——挡其它网页发起的跨站请求
          3. POST 额外要求 X-OwnMem-UI 头——自定义头会触发 CORS 预检，
             恶意页面根本发不进来（页面前端自己会带上这个头）
        无 Host/Origin 的客户端（curl、CLI）不受影响。"""
        port = self.server.server_address[1]
        allowed_hosts = (f"127.0.0.1:{port}", f"localhost:{port}")
        allowed_origins = (f"http://127.0.0.1:{port}", f"http://localhost:{port}")
        host = self.headers.get("Host", "")
        if host and host not in allowed_hosts:
            self._json({"error": "host not allowed"}, 403)
            return False
        origin = self.headers.get("Origin", "")
        if origin and origin not in allowed_origins:
            self._json({"error": "origin not allowed"}, 403)
            return False
        if need_ui_header and self.headers.get("X-OwnMem-UI", "") != "1":
            self._json({"error": "missing X-OwnMem-UI header"}, 403)
            return False
        return True

    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        # 审计台可以被任意网页 iframe：页面里有删除/抹除/停止服务按钮，
        # 透明叠在诱导内容下就是经典点击劫持。CSP 先落 frame-ancestors
        # 这一道（脚本目前内联，整体 CSP 等 nonce 化时再收紧）。
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _read_json_body(self, max_bytes: int = 10 * 1024 * 1024) -> dict:
        """读取 POST JSON 请求体（带大小上限防恶意超大包）。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("invalid Content-Length")
        if length <= 0:
            return {}
        if length > max_bytes:
            raise ValueError("request body too large")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def do_OPTIONS(self):
        # 审计台不提供任何跨域能力：预检一律拒绝
        self._json({"error": "cross-origin not allowed"}, 403)

    def do_GET(self):
        if not self._guard(need_ui_header=False):
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            self._send(200, PAGE.replace("__VERSION__", __version__).encode("utf-8"),
                       "text/html; charset=utf-8")
            return

        # connect 放进 try：启动窗口期的首次 DDL 竞态不该裸奔 traceback，
        # 走统一的 500 JSON（conn 初始化失败时 finally 判空跳过）
        conn = None
        try:
            conn = db.connect()
            store = MemoryStore(conn)

            if path == "/api/overview":
                stats = store.stats()
                blocked = conn.execute(
                    "SELECT COUNT(*) c FROM audit_log WHERE event='write_blocked'"
                ).fetchone()["c"]
                sessions_total = conn.execute("SELECT COUNT(*) c FROM sessions").fetchone()["c"]
                audit_total = conn.execute("SELECT COUNT(*) c FROM audit_log").fetchone()["c"]
                self._json({
                    "stats": stats,
                    "blocked_total": blocked,
                    "sessions_total": sessions_total,
                    "audit_total": audit_total,
                    "activity": _activity(conn),
                    "default_mode": db.get_setting(conn, "default_mode", "normal"),
                    "version": __version__,
                    "now": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                })
            elif path == "/api/audit":
                events = [e for e in qs.get("events", [""])[0].split(",") if e]
                sid = qs.get("session_id", [""])[0] or ""
                agent = qs.get("agent", [""])[0] or ""
                limit = _int_qs(qs, "limit", 100)
                offset = _offset_qs(qs)
                total = audit.count_events(conn, session_id=sid, agent=agent,
                                           events=events or None)
                self._json({
                    "items": audit.list_events(
                        conn, session_id=sid, agent=agent,
                        events=events or None, limit=limit, offset=offset,
                    ),
                    "total": total,
                    "offset": offset,
                    "has_more": offset + limit < total,
                })
            elif path == "/api/recall/turns":
                sid = qs.get("session_id", [""])[0].strip()
                limit = _int_qs(qs, "limit", 30, cap=100)
                self._json({"items": audit.list_recall_turns(conn, session_id=sid, limit=limit),
                            "receipt": audit.receipt(conn, sid) if sid else None})
            elif path == "/api/memories":
                q = qs.get("q", [""])[0].strip()
                agent = qs.get("agent", [""])[0].strip()
                kind = qs.get("kind", [""])[0].strip()
                importance = qs.get("importance", [""])[0].strip()
                project = qs.get("project", [""])[0].strip()
                category = qs.get("category", [""])[0].strip()
                if category and category not in categories.LABELS:
                    self._json({"error": "未知记忆分类"}, 400)
                    return
                limit = _int_qs(qs, "limit", 100)
                offset = _offset_qs(qs)
                if q:
                    # 检索走相关度排序，分页只能在排序结果上切片：数据在本地、
                    # 量级是几百条，取够再切比给 BM25 加 OFFSET 语义更实在。
                    filters = dict(agent=agent, kind=kind, importance=importance, project=project, category=category)
                    top = store.search(q, limit=store.count_active(**filters), agent=agent, kind=kind,
                                       project=project, category=category, count_hits=False,
                                       visible=(lambda mem: mem["importance"] == importance) if importance else None)
                    items = [m for m, _ in top]
                    total = len(items)
                    self._json({
                        "items": items[offset:offset + limit],
                        "total": total,
                        "offset": offset,
                        "has_more": offset + limit < total,
                        "ranked": True,
                    })
                else:
                    filters = dict(agent=agent, kind=kind, importance=importance, project=project, category=category)
                    total = store.count_active(**filters)
                    self._json({
                        "items": store.list_active(limit=limit, offset=offset, **filters),
                        "total": total,
                        "offset": offset,
                        "has_more": offset + limit < total,
                    })
            elif path == "/api/memory":
                # 单条读取：抽屉/深链要用，且取代链要能一跳跳到另一条
                mid = qs.get("id", [""])[0].strip()
                m = store.get(mid) if mid else None
                if not m:
                    self._json({"error": "memory not found"}, 404)
                else:
                    self._json({"item": m})
            elif path == "/api/export":
                # 导出 = 整本隐私账的副本，和写操作一样要求专有头：
                # 否则任意网页用一个 <a>/iframe 导航就能强制下载用户的
                # 全部记忆+审计（Host/Origin 校验挡不住正常导航）。
                if self.headers.get("X-OwnMem-UI", "") != "1":
                    self._json({"error": "missing X-OwnMem-UI header"}, 403)
                    return
                bundle = backup.full_export(conn, version=__version__)
                body = json.dumps(bundle, ensure_ascii=False, indent=2).encode("utf-8")
                name = f"ownmem-{datetime.date.today().isoformat()}.json"
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
                self.end_headers()
                self.wfile.write(body)
            elif path == "/api/trash":
                self._json({"items": store.list_trash(limit=_int_qs(qs, "limit", 200))})
            elif path == "/api/staged":
                # 一次查询拿全量（原来逐会话查询，200 会话 = 200 次 SQL）
                self._json({"items": policy.list_all_staged(conn)})
            elif path == "/api/modes":
                self._json({
                    "modes": {
                        k: {"label": v.get("label", k), "desc": v["desc"],
                            "read": v["read"], "write": v["write"]}
                        for k, v in sessions.MODES.items()
                    },
                    "default_mode": sessions.normalize_mode(
                        db.get_setting(conn, "default_mode", "normal")
                    ),
                })
            elif path == "/api/meta":
                # 事件/视角/账本的权威文案在后端，前端拉一份，避免两处标签漂移
                self._json({
                    "events": audit.EVENT_LABELS,
                    "views": {k: v.get("label", k) for k, v in sessions.VIEWS.items()},
                    "kinds": dict(KIND_LABELS),
                    "categories": categories.LABELS,
                })
            elif path == "/api/categories":
                self._json({"counts": store.category_counts()})
            elif path == "/api/sessions":
                self._json({"items": sessions.list_sessions(conn, limit=50)})
            elif path == "/api/duplicates":
                try:
                    low = float(qs.get("min", [str(dedup.LOW_SIM)])[0])
                except ValueError:
                    low = dedup.LOW_SIM
                low = max(0.1, min(1.0, low))
                unlinked = qs.get("unlinked", ["0"])[0] in ("1", "true", "yes")
                project = qs.get("project", [""])[0].strip()
                rep = dedup.scan(conn, low=low, project=project, include_unlinked_only=unlinked)
                self._json({
                    "scanned": rep["scanned"],
                    "candidate_pairs": rep["candidate_pairs"],
                    "low": rep["low"],
                    "elapsed": rep["elapsed"],
                    "unlinked": rep["unlinked"],
                    "pairs": [
                        {
                            "sim": p["sim"],
                            "linked": p["linked"],
                            "advice": p["advice"],
                            "older": p["older"],
                            "newer": p["newer"],
                        }
                        for p in rep["pairs"][:100]
                    ],
                })
            elif path == "/api/digests":
                limit = _int_qs(qs, "limit", 20, cap=200)
                self._json({"items": digest_mod.list_recent(conn, limit=limit)})
            elif path == "/api/digest":
                item = digest_mod.get(conn, qs.get("id", [""])[0])
                self._json({"item": item}, 200 if item else 404)
            elif path == "/api/status":
                sid = qs.get("session", [""])[0]
                self._json(gateway_status(conn, sid))
            else:
                self._json({"error": "not found"}, 404)
        except Exception as exc:  # 分支兜底：不让一个坏请求裸奔 traceback
            self._json({"error": "internal error: " + exc.__class__.__name__}, 500)
        finally:
            if conn:
                conn.close()


    def do_POST(self):
        if not self._guard(need_ui_header=True):
            return
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        conn = None
        try:
            conn = db.connect()
            store = MemoryStore(conn)

            if parsed.path == "/api/recall/preview":
                try:
                    body = self._read_json_body(max_bytes=64 * 1024)
                    sid = body.get("session_id", "")
                    prompt = body.get("prompt", "")
                    if not isinstance(prompt, str) or not isinstance(sid, str) or not prompt.strip():
                        raise ValueError("请输入要预览的内容。")
                    sid = sid.strip()
                    if sid and not conn.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone():
                        raise ValueError("找不到所选会话。")
                except (ValueError, UnicodeDecodeError) as exc:
                    self._json({"error": str(exc)}, 400)
                    return
                self._json(recall_context(conn, prompt, session_id=sid or sessions.new_session_id(), log=False))
            elif parsed.path == "/api/mode":
                mode = qs.get("mode", ["normal"])[0]
                scope = qs.get("scope", ["default"])[0]
                sid = qs.get("session", [""])[0]
                # 切模式 + 记账同事务（autocommit 下逐条提交，中间断掉
                # 会出现「模式改了、账没记」），旧 conn.commit() 在
                # autocommit 连接上本来就是无效代码
                with db.transaction(conn):
                    if scope == "session" and sid:
                        applied = sessions.set_mode(conn, sid, mode, agent="webui")
                        where = f"会话 {sid}"
                    else:
                        applied = sessions.normalize_mode(mode)
                        db.set_setting(conn, "default_mode", applied)
                        audit.log(conn, "mode", agent="webui",
                                  detail=f"默认模式切换为 {applied}", mode=applied)
                        where = "默认（所有新会话）"
                self._json({
                    "ok": True, "mode": applied, "scope": scope,
                    "session_id": sid, "label": sessions.MODES[applied].get("label", applied),
                    "message": f"{where} 已切换为「{sessions.MODES[applied].get('label', applied)}」",
                })
            elif parsed.path == "/api/view":
                view = qs.get("view", ["normal"])[0]
                sid = qs.get("session", [""])[0]
                if not sid:
                    self._json({"ok": False, "message": "缺少 session 参数"}, 400)
                else:
                    with db.transaction(conn):
                        applied = sessions.set_view(conn, sid, view, agent="webui")
                    label = sessions.VIEWS[applied].get("label", applied)
                    self._json({
                        "ok": True, "view": applied, "label": label,
                        "message": f"会话 {sid} 视角已切换为「{label}」",
                    })
            elif parsed.path == "/api/category-scope":
                try:
                    body = self._read_json_body(max_bytes=8192)
                    sid = body.get("session_id")
                    if not isinstance(sid, str) or not conn.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone():
                        raise ValueError("找不到会话。")
                    allowed = sessions.set_categories(conn, sid, body.get("categories"), agent="webui")
                    self._json({"ok": True, "categories": allowed})
                except ValueError as exc:
                    self._json({"error": str(exc)}, 400)
            elif parsed.path == "/api/memory/categorize":
                try:
                    body = self._read_json_body(max_bytes=64 * 1024)
                    ids = body.get("ids")
                    if not isinstance(ids, list) or not 1 <= len(ids) <= 500 or not all(isinstance(mid, str) and mid for mid in ids):
                        raise ValueError("请选择 1–500 条记忆。")
                    self._json({"ok": True, "changed": store.categorize(ids, body.get("category"), agent="webui")})
                except ValueError as exc:
                    self._json({"error": str(exc)}, 400)
            elif parsed.path == "/api/shutdown":
                audit.log(conn, "shutdown", agent="webui", detail="WebUI 请求停止服务")
                self._json({"ok": True, "message": "服务正在停止"})
                if _SERVER is not None:
                    threading.Timer(0.3, _SERVER.shutdown).start()
            elif parsed.path == "/api/memory/delete":
                mid = qs.get("id", [""])[0]
                with db.transaction(conn):
                    ok, msg = store.delete(mid)
                    if ok:
                        audit.log(conn, "delete", agent="webui", memory_id=mid)
                self._json({"ok": ok, "message": msg})
            elif parsed.path == "/api/memory/restore":
                mid = qs.get("id", [""])[0]
                with db.transaction(conn):
                    ok, msg = store.restore(mid)
                    if ok:
                        audit.log(conn, "restore", agent="webui", memory_id=mid)
                self._json({"ok": ok, "message": msg})
            elif parsed.path == "/api/memory/purge":
                mid = qs.get("id", [""])[0]
                ok, msg = store.purge(mid, agent="webui")
                self._json({"ok": ok, "message": msg})
            elif parsed.path == "/api/memory/edit":
                try:
                    body = self._read_json_body()
                except (ValueError, UnicodeDecodeError) as exc:
                    self._json({"ok": False, "message": f"请求格式错误：{exc}"}, 400)
                    return
                mid = str(body.get("id") or qs.get("id", [""])[0]).strip()
                if not mid:
                    self._json({"ok": False, "message": "缺少记忆 id"}, 400)
                    return
                ok, msg = store.update(
                    mid,
                    content=body["content"] if "content" in body else None,
                    importance=body["importance"] if "importance" in body else None,
                    tags=body["tags"] if "tags" in body else None,
                    project=body["project"] if "project" in body else None,
                    category=body.get("category"),
                    evidence=body.get("evidence"), effective_on=body.get("effective_on"),
                    force_always_retag=bool(body.get("force_always_retag")),
                    agent="webui",
                )
                code = 200 if ok else 400
                self._json({"ok": ok, "message": msg, "item": store.get(mid) if ok else None}, code)
            elif parsed.path == "/api/memory/link":
                try:
                    body = self._read_json_body()
                except (ValueError, UnicodeDecodeError) as exc:
                    self._json({"ok": False, "message": f"请求格式错误：{exc}"}, 400)
                    return
                old_id = str(body.get("old_id") or qs.get("old", [""])[0]).strip()
                new_id = str(body.get("new_id") or qs.get("new", [""])[0]).strip()
                if not old_id or not new_id:
                    self._json({"ok": False, "message": "缺少 old_id 或 new_id"}, 400)
                    return
                ok, msg = store.link_supersede(old_id, new_id)
                self._json({"ok": ok, "message": msg}, 200 if ok else 400)
            elif parsed.path == "/api/import":
                try:
                    body = self._read_json_body(max_bytes=20 * 1024 * 1024)
                except (ValueError, UnicodeDecodeError) as exc:
                    self._json({"ok": False, "message": f"备份读取失败：{exc}"}, 400)
                    return
                # Web 端默认仅合并导入（绝不隐式清空整库），整本覆盖走 CLI --replace --yes
                try:
                    added = backup.import_bundle(conn, body, replace=False)
                except ValueError as exc:
                    self._json({"ok": False, "message": str(exc)}, 400)
                    return
                self._json({
                    "ok": True,
                    "added": added,
                    "message": (
                        f"合并导入完成：记忆 +{added['memories']}、回收站 +{added['trash']}、"
                        f"会话 +{added['sessions']}、沉淀 +{added['digests']}、设置 +{added['settings']}"
                    ),
                })
            elif parsed.path == "/api/discard":
                sid = qs.get("session", [""])[0]
                sids = [s for s in qs.get("ids", [""])[0].split(",") if s]
                n = policy.discard(conn, sid, sids=sids, agent="webui")
                self._json({"ok": True, "discarded": n, "message": f"已丢弃 {n} 条。"})
            elif parsed.path == "/api/promote":
                sid = qs.get("session", [""])[0]
                sids = [s for s in qs.get("ids", [""])[0].split(",") if s]
                category = qs.get("category", [""])[0]
                if category and category not in categories.LABELS:
                    self._json({"error": "未知记忆分类"}, 400)
                else:
                    self._json(policy.promote(conn, sid, sids=sids, agent="webui", category=category))
            else:
                self._json({"error": "not found"}, 404)
        except Exception as exc:  # 分支兜底：不让一个坏请求裸奔 traceback
            self._json({"error": "internal error: " + exc.__class__.__name__}, 500)
        finally:
            if conn:
                conn.close()



def _pid_alive(pid: int) -> bool:
    """这个 pid 还在跑吗（Windows 走 ctypes，Unix 走 os.kill(pid, 0)，零依赖）。"""
    if pid <= 0:
        return False
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
    try:
        import ctypes
        from ctypes import wintypes

        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenProcess.restype = wintypes.HANDLE
        k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k.GetExitCodeProcess.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.CloseHandle.restype = wintypes.BOOL

        handle = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = wintypes.DWORD()
        ok = k.GetExitCodeProcess(handle, ctypes.byref(code))
        k.CloseHandle(handle)
        # 259 = STILL_ACTIVE：拿到句柄不代表活着，得看退出码
        return bool(ok) and code.value == 259
    except Exception:  # noqa: BLE001
        return False


def _acquire_instance_lock(port: int) -> str:
    """抢「本端口只能有一个实例」的锁，拿到返回锁文件路径，拿不到返回空串。

    为什么需要它：Windows 的 SO_REUSEADDR 允许两个进程绑定同一端口，
    第二个既不报错也收不到连接——它静静挂着，用户以为服务起来了其实是死的。
    双击两次启动器就会撞上（探测 HTTP 有窗口期，那时第一个还没开始应答）。

    O_EXCL 创建是原子的：谁先创建谁赢。进程崩了会留锁，靠 pid 存活检测兜底。
    """
    lock = db.home_dir() / f"webui-{port}.lock"
    try:
        fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return str(lock)
    except FileExistsError:
        pass
    except OSError:
        return ""
    try:
        pid = int((lock.read_text(encoding="utf-8") or "0").strip() or 0)
    except (ValueError, OSError):
        pid = 0
    if pid and pid != os.getpid() and _pid_alive(pid):
        return ""  # 真有实例在跑，别起第二个
    try:  # 陈旧锁（上一个进程没来得及删）：抢过来
        lock.unlink()
        fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return str(lock)
    except OSError:
        return ""


def _release_instance_lock(lock_path: str) -> None:
    if not lock_path:
        return
    try:
        os.unlink(lock_path)
    except OSError:
        pass


def serve(port: int = 8787, open_browser: bool = True, *, start_page: str = "", reuse_existing: bool = True) -> None:
    url = f"http://127.0.0.1:{port}/"
    # Windows 上 SO_REUSEADDR 允许重复绑定同一端口（第二个实例收不到连接），
    # 所以不能用「bind 失败」判断是否已在运行，必须直接探测 HTTP。
    try:
        with urllib.request.urlopen(url + "api/overview", timeout=1.5):
            if not reuse_existing:
                raise SystemExit(f"端口 {port} 已在使用。请用 ownmem demo --port 指定空闲端口。")
            print(f"OwnMem 审计台已在运行：{url}")
            if open_browser:
                webbrowser.open(url + start_page)
            return
    except OSError:
        pass
    # 探测之外再加一道锁：挡住「两个进程同时启动、那时谁都还没开始应答」的窗口
    lock_path = _acquire_instance_lock(port)
    if not lock_path:
        if not reuse_existing:
            raise SystemExit(f"端口 {port} 已在使用。请用 ownmem demo --port 指定空闲端口。")
        print(f"端口 {port} 上已有 OwnMem 审计台实例在运行，不重复启动。")
        if open_browser:
            webbrowser.open(url + start_page)
        return
    try:
        httpd = QuietServer(("127.0.0.1", port), Handler)
    except OSError:
        _release_instance_lock(lock_path)
        if not reuse_existing:
            raise SystemExit(f"端口 {port} 已在使用。请用 ownmem demo --port 指定空闲端口。")
        print(f"端口 {port} 被其它程序占用，换个端口：ownmem ui --port 8788")
        return
    global _SERVER
    _SERVER = httpd
    print(f"OwnMem 审计台已启动：{url}")
    # 记下「谁拉起我」——中间层进程（wscript/cmd）启动完就会退出，事后从进程表上看不出关系，
    # 只有启动这一刻的父链能说明它会不会随 agent 会话一起被回收。非 Windows 下优雅跳过。
    lineage = proc.chain(os.getpid())
    if lineage:
        who = proc.host(lineage)
        verdict = {"shell": "由桌面 shell 托管，会话结束不受影响",
                   "agent": "由 agent 会话拉起，会话结束会被回收",
                   "unknown": "托管者不明"}[who]
        print(f"  进程 pid={os.getpid()}｜托管者={who}（{verdict}）")
        print(f"  父链 {' <- '.join(lineage)}")
    else:
        print(f"  进程 pid={os.getpid()}")
    print("（Ctrl+C 停止）")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url + start_page)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        _release_instance_lock(lock_path)


if __name__ == "__main__":
    serve()
