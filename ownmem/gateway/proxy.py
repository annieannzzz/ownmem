# -*- coding: utf-8 -*-
"""OwnMem 模型网关（B 档适配器）：在 LLM 请求层注入记忆。

## 为什么需要它

MCP 工具是「拉」模型——只有模型主动调用才生效，而模型不知道自己缺什么信息，
所以它不会调。真正有效的记忆产品（ChatGPT 记忆、平台内置画像）全是**服务端自动注入**。

Claude Code / OpenCode 这类 harness 提供了 hook，可以借道注入；
但绝大多数 agent（Qoder / Trae / Codex / ZCode / CodeBuddy / 国内全家桶）**没有暴露 hook**。

不过它们有一个共同点：**都要配 base_url**（国内用户更是如此，模型 API 全指向国产服务）。
于是把 base_url 指向本网关，记忆就在模型看不见的地方被塞进上下文——
不需要任何 harness 配合，不需要它支持 hook、插件、rules。

    harness ──▶ 127.0.0.1:8790 (本网关) ──▶ 真实模型 API
                     │
                     ├─ 取出这一轮的 user 输入
                     ├─ 查 OwnMem（recall_context，含模式闸门）
                     ├─ 把命中记忆注入 system / instructions
                     └─ 记审计流水

## 用法

    set OWNMEM_UPSTREAM=https://api.openai.com/v1
    set OWNMEM_AGENT=opencode
    python -m ownmem.gateway.proxy --port 8790

然后把 harness 的 base_url 改成 http://127.0.0.1:8790/v1

## 边界（诚实声明）

- 只对本机能改 base_url 的 client 有效；锁定官方端点的 SaaS 客户端管不了
- 只处理「请求前注入」；模型输出侧不改写——所以**写回路不归它管**：
  只开网关的 agent 记忆库不会增长，写入仍靠 MCP 工具或 CLI
- 密钥只是被转发，不落盘、不写日志
- 默认只监听 127.0.0.1，且校验 Host 头（挡 DNS 重绑定）
- 会话规则：显式会话 ID、Codex 原生线程头或 Responses conversation ID。
  缺少会话 ID 时直接转发请求。
- 本地状态端点 GET /ownmem/health（不转发上游），用于探测网关是否活着

支持的协议格式：OpenAI /chat/completions（messages）、/responses（instructions）与 Anthropic /messages（system + messages）。
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ..core import audit, db, proc, sessions
from .recall import recall_context

# 逐跳到跳的头部，不能透传
_HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host",
}
_SESSION_HEADER = "X-OwnMem-Session"

DEFAULT_PORT = 8790
UPSTREAM_TIMEOUT = 600  # 流式响应可能很久
# 请求体上限：网关对 127.0.0.1 开放，任意网页都能用免预检的简单请求 POST 进来，
# 不设上限就是一条 OOM 路径（正常 LLM 请求远小于这个数）。
try:
    MAX_BODY_BYTES = int(os.environ.get("OWNMEM_GATEWAY_MAX_BODY", str(64 * 1024 * 1024)))
except ValueError:
    MAX_BODY_BYTES = 64 * 1024 * 1024


class _BodyTooLarge(Exception):
    pass

# 复用连接出错时可以安全换新连接重发的情形（都是「旧连接被上游关了」）
_RETRYABLE = (
    http.client.NotConnected,
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    ConnectionResetError,
    BrokenPipeError,
)

# 连接池：全局共享 + 锁保护。
# 为什么不用 thread-local：ThreadingHTTPServer 每个请求开一个新线程，
# 线程私有的池等于「每请求一条新连接」——TLS 握手一次没省，线程退出后
# 连接还泄漏在池里。全局池按上游地址存空闲连接，跨请求真正复用。
_pool_lock = threading.Lock()
_pool: dict[tuple, list] = {}
_POOL_MAX = 8  # 每个上游最多留 8 条空闲连接，多的直接关掉


def _pool_get(key: tuple):
    with _pool_lock:
        conns = _pool.get(key)
        if conns:
            return conns.pop()
    return None


def _pool_put(key: tuple, conn) -> None:
    with _pool_lock:
        conns = _pool.setdefault(key, [])
        if len(conns) < _POOL_MAX:
            conns.append(conn)
            return
    try:  # 池满了：这条不留，关掉
        conn.close()
    except Exception:  # noqa: BLE001
        pass

# 运行时配置（由 main 写入）
UPSTREAM = ""
PREFIX = "/v1"
AGENT = "unknown"
OWNMEM_DB = ""


# ---------------------------------------------------------------------------
# 请求解析与注入
# ---------------------------------------------------------------------------
def _content_text(content) -> str:
    """message content：字符串直取；多模态分片取各片 text 拼接。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict):
                t = p.get("text")
                if isinstance(t, str):
                    parts.append(t)
        return " ".join(t for t in parts if t)
    return ""


def extract_query(payload: dict) -> str:
    """从请求体里取出「这一轮用户说了什么」。

    兼容两种线格式：
      - OpenAI chat/completions：messages[].role == user
      - OpenAI Responses API：input（字符串或条目数组）
    """
    msgs = payload.get("messages")
    if isinstance(msgs, list):
        for m in reversed(msgs):
            if not isinstance(m, dict) or m.get("role") != "user":
                continue
            return _content_text(m.get("content"))
        return ""

    inp = payload.get("input")
    if isinstance(inp, str):
        return inp
    if isinstance(inp, list):
        for item in reversed(inp):
            if isinstance(item, dict) and item.get("role") == "user":
                return _content_text(item.get("content"))
    return ""


def _append_content(content, context: str, *, before: bool = False):
    """兼容 str 与多模态 list content（保留已有 blocks，保护上游 prompt cache）。"""
    if isinstance(content, str):
        return f"{context}\n\n{content}" if before else f"{content}\n\n{context}"
    if isinstance(content, list):
        block = {"type": "text", "text": context}
        return ([block] + list(content)) if before else (list(content) + [block])
    return context


def inject_context(
    payload: dict, context: str, *, is_anthropic: bool = False, inject_pos: str = "",
) -> str:
    """把召回内容塞进请求体，返回注入方式（供日志与审计）。

    位置原则：记忆的权威性必须**低于** harness 自己的系统提示——
    追加到开头连续 system/developer 段的最后一条上（兼容多模态 list blocks，
    绝不插到它们前面），或者在 OWNMEM_PROXY_INJECT_POS=user 时附加到最新一条
    user 消息前以保护上游 system prompt 的前缀缓存。
    """
    pos = (inject_pos or os.environ.get("OWNMEM_PROXY_INJECT_POS", "system")).strip().lower()

    # Anthropic /v1/messages 线格式（顶层 system + messages）
    if is_anthropic:
        if pos == "user" and isinstance(payload.get("messages"), list):
            for m in reversed(payload["messages"]):
                if isinstance(m, dict) and m.get("role") == "user":
                    m["content"] = _append_content(m.get("content"), context, before=True)
                    return "prepend-to-user"
        sys_val = payload.get("system")
        if isinstance(sys_val, list):
            # 追加新 block，不动原有带 cache_control 的 block，保住前缀缓存
            payload["system"] = list(sys_val) + [{"type": "text", "text": context}]
            return "append-block-to-anthropic-system"
        if isinstance(sys_val, str) and sys_val.strip():
            payload["system"] = f"{sys_val}\n\n{context}"
            return "append-to-anthropic-system"
        payload["system"] = context
        return "set-anthropic-system"

    msgs = payload.get("messages")
    if isinstance(msgs, list):
        if pos == "user":
            for m in reversed(msgs):
                if isinstance(m, dict) and m.get("role") == "user":
                    m["content"] = _append_content(m.get("content"), context, before=True)
                    return "prepend-to-user"
        last_head = -1
        for i, m in enumerate(msgs):
            if (isinstance(m, dict) and m.get("role") in ("system", "developer")
                    and isinstance(m.get("content"), (str, list))):
                last_head = i
            else:
                break
        if last_head >= 0:
            m = msgs[last_head]
            if isinstance(m["content"], list):
                m["content"] = list(m["content"]) + [{"type": "text", "text": context}]
                return f"append-block-to-{m['role']}"
            m["content"] = f"{m['content']}\n\n{context}"
            return f"append-to-{m['role']}"
        # 没有 system/developer：新插一条。个别只认 developer 的模型（o1 系）
        # 若 payload 里出现过 developer 角色则跟随之，否则用 system
        role = ("developer" if any(
            isinstance(m, dict) and m.get("role") == "developer" for m in msgs
        ) else "system")
        msgs.insert(0, {"role": role, "content": context})
        return f"prepend-{role}"

    # Responses API 线格式
    inst = payload.get("instructions")
    if isinstance(inst, str) and inst.strip():
        payload["instructions"] = f"{inst}\n\n{context}"
        return "append-to-instructions"
    payload["instructions"] = context
    return "prepend-instructions"


# ---------------------------------------------------------------------------
# HTTP 处理
# ---------------------------------------------------------------------------
class GatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "OwnMemGateway/0.1"
    # 空闲 keep-alive 连接的超时：没有它，线程会永远阻塞在 readline 上，
    # 停机时 server_close() 要 join 这些线程，进程就退不出去。
    timeout = 60

    # 默认的日志会刷屏，改写精简版
    def log_message(self, fmt, *args):  # noqa: A003
        sys.stderr.write("[gateway] " + (fmt % args) + "\n")

    # -- 工具方法 ---------------------------------------------------------
    def _guard(self) -> bool:
        """Host 校验：挡 DNS 重绑定。本机 harness 连的是 127.0.0.1/localhost，
        Host 必然匹配；浏览器里恶意页面重绑定过来的请求 Host 对不上，直接拒绝。
        （不要求任何专有头——网关要服务 curl/脚本/各种 harness，不能挡它们。）"""
        port = self.server.server_address[1]
        host = self.headers.get("Host", "")
        if host and host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            body = b'{"error": "host not allowed"}'
            self.send_response(403)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            # 早退前没读请求体：不关连接的话，残留的 body 会被当成下一段
            # keep-alive 请求行来解析。宁可让客户端重连。
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(body)
            return False
        return True

    def _declared_length(self) -> int:
        try:
            return int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return 0

    def _read_body(self) -> bytes:
        """读请求体：Content-Length 与 chunked 两种都支持。

        原来只看 Content-Length，chunked 的请求体会被静默丢成空——
        harness 发了什么上游根本收不到，错还难查。这里把 chunked 解码成
        完整 body，转发时统一带 Content-Length（Transfer-Encoding 在
        逐跳头名单里，不会透传给上游）。
        """
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            chunks: list[bytes] = []
            total = 0
            while True:
                line = self.rfile.readline(65536).strip()
                if not line:
                    break
                try:
                    size = int(line.split(b";")[0], 16)
                except ValueError:
                    break
                if size == 0:
                    while True:  #  trailers 读到空行为止
                        trailer = self.rfile.readline(65536)
                        if trailer in (b"\r\n", b"\n", b""):
                            break
                    break
                if size < 0 or total + size > MAX_BODY_BYTES:
                    raise _BodyTooLarge()
                chunks.append(self.rfile.read(size))
                total += size
                self.rfile.read(2)  # chunk 末尾的 CRLF
            return b"".join(chunks)
        length = self._declared_length()
        if length <= 0:
            return b""
        if length > MAX_BODY_BYTES:
            raise _BodyTooLarge()
        return self.rfile.read(length)

    def _read_body_413(self) -> bytes | None:
        """读请求体；超限时回 413 并返回 None（调用方直接结束本轮）。"""
        try:
            return self._read_body()
        except _BodyTooLarge:
            body = b'{"error": "request body too large"}'
            self.send_response(413)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(body)
            return None

    def _session_id(self, payload: dict) -> str:
        sid = (self.headers.get(_SESSION_HEADER) or os.environ.get("OWNMEM_SESSION", "")).strip()
        if sid:
            return sid
        if AGENT == "codex":
            sid = (self.headers.get("thread-id") or self.headers.get("session-id") or
                   self.headers.get("session_id") or "").strip()
            if sid:
                return sid
        if self.path.split("?")[0].endswith("/responses"):
            conversation = payload.get("conversation")
            if isinstance(conversation, dict):
                conversation = conversation.get("id")
            if isinstance(conversation, str) and conversation.strip():
                return f"proxy:{AGENT}:conversation:{conversation.strip()}"
        return ""

    def _target(self, path: str, query: str) -> tuple[str, str, int | None]:
        u = urllib.parse.urlparse(UPSTREAM)
        base = u.path.rstrip("/")
        rest = path
        # 只有上游自带路径（如 .../v1）时才剥掉客户端前缀再拼回去；
        # 上游无路径时必须保留客户端原路径——否则 /v1 会被白白剥掉，上游 404
        if PREFIX and base and path.startswith(PREFIX):
            rest = path[len(PREFIX):] or "/"
        target = (base + rest) or "/"
        if query:
            target = f"{target}?{query}"
        return u.scheme, target, u.port

    def _forward(self, method: str, body: bytes | None):
        """把请求转发到上游，返回 (connection, response, 池键)。

        默认复用全局池里到上游的空闲连接，省掉每次 TLS 握手——网关卡在
        所有 LLM 请求的必经之路上，握手开销会直接叠加到每条对话上。

        复用有代价：上游随时可能关掉空闲连接。所以只在「用的是旧连接」时
        换新连接重试一次，且**只重试请求阶段的失败**：请求一旦发出去，
        上游可能已经处理（并计费）了，这时重发 POST 可能造成重复计费——
        响应阶段的错误一律直接抛给客户端，绝不重发。
        """
        scheme, target, port = self._target(self.path.split("?")[0], urllib.parse.urlparse(self.path).query)
        u = urllib.parse.urlparse(UPSTREAM)
        headers = {
            k: v for k, v in self.headers.items()
            if k.lower() not in _HOP_HEADERS
            and k.lower() not in ("content-length", _SESSION_HEADER.lower())
        }
        if body is not None:
            headers["Content-Length"] = str(len(body))
        cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        key = (scheme, u.hostname, port)

        conn = _pool_get(key)
        reused = conn is not None
        for attempt in (0, 1):
            if conn is None:
                conn = cls(u.hostname, port, timeout=UPSTREAM_TIMEOUT)
            try:
                conn.request(method, target, body=body, headers=headers)
            except _RETRYABLE as exc:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
                conn = None
                # 只有「旧连接断了」才重试；新建连接失败说明上游本身有问题
                if not reused or attempt:
                    raise
                sys.stderr.write(f"[gateway] 复用的上游连接已断开，换新连接重试一次：{exc!r}\n")
                continue
            # 请求已发出：从这里起不再重试（POST 可能已被上游计费）
            try:
                return conn, conn.getresponse(), key
            except (OSError, http.client.HTTPException):
                conn.close()
                raise
        raise RuntimeError("unreachable")

    def _relay(self, resp) -> bool:
        """把上游响应原样回给 harness（含 SSE 流式）。

        返回是否完整中继：客户端中途断开时上游连接的状态已不可信，
        调用方应把它关掉而不是放回池里。
        """
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() in _HOP_HEADERS or k.lower() == "content-length":
                continue
            self.send_header(k, v)
        # 上游可能是流式（chunked），我们统一改用连接关闭来界定长度
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            while True:
                # read1：单次 recv 有多少立刻转发多少，绝不死等凑满 4096 字节
                # 阻塞 SSE 打字机流式输出。
                chunk = resp.read1(4096) if hasattr(resp, "read1") else resp.read(4096)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return False  # 客户端提前断开，正常现象
        return resp.length in (None, 0) or self.command == "HEAD"

    def _bad_gateway(self, exc: Exception) -> None:
        """上游故障时返回规范 502 JSON，而不是裸断连打 traceback。"""
        body = json.dumps(
            {"error": {"message": f"upstream error: {exc}", "type": "bad_gateway"}},
            ensure_ascii=False,
        ).encode("utf-8")
        try:
            self.send_response(502)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    # -- 路由 -------------------------------------------------------------
    def _pass(self, method: str, body: bytes | None) -> None:
        """转发并回给客户端。

        只有「完整中继且上游愿意保持连接」时才把上游连接放回全局池复用；
        客户端断开或中继出错时直接关掉——那时这条连接的状态已经不可信了。
        """
        try:
            conn, resp, key = self._forward(method, body)
        except (OSError, http.client.HTTPException) as exc:
            sys.stderr.write(f"[gateway] 上游转发失败：{exc!r}\n")
            self._bad_gateway(exc)
            return
        reuse = False
        try:
            reuse = self._relay(resp) and not resp.will_close
        finally:
            # Python 3.10 read1() can exhaust Content-Length without closing the response.
            # Close the response wrapper so HTTPConnection can process its next response.
            resp.close()
            if reuse:
                _pool_put(key, conn)
            else:
                conn.close()

    def do_POST(self):  # noqa: N802
        if not self._guard():
            return
        raw = self._read_body_413()
        if raw is None:
            return
        path = self.path.split("?")[0]
        is_anthropic = path.endswith("/messages")
        is_chat = (
            path.endswith("/chat/completions")
            or path.endswith("/responses")
            or is_anthropic
        )

        if not is_chat or not raw:
            self._pass("POST", raw)
            return

        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._pass("POST", raw)
            return
        if not isinstance(payload, dict):
            # 合法 JSON 但不是对象（数组/字符串等）：没法注入，原样放行。
            # 不挡这一下，下面 .get 会炸 AttributeError，整个请求 500——
            # 网关的 fail-open 承诺就破了。
            self._pass("POST", raw)
            return

        # ---- 记忆注入（fail-open：记忆侧出任何问题都放行原始请求，
        #      网关卡在所有 LLM 请求的必经之路上，绝不能让它变成单点故障）----
        sid = self._session_id(payload)
        query = extract_query(payload)
        note = "skip:missing-session-id" if not sid else "skip:no-query"
        body = raw
        if sid and query.strip():
            try:
                conn = db.connect(OWNMEM_DB)
                try:
                    with db.transaction(conn):
                        sessions.touch_session(conn, sid, agent=AGENT)
                        result = recall_context(conn, query, session_id=sid, agent=AGENT, channel="gateway")
                        ctx = result["context"]
                        prepared = raw
                        if ctx:
                            note = inject_context(payload, ctx, is_anthropic=is_anthropic)
                            prepared = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                            audit.log(
                                conn, "proxy_inject", agent=AGENT, session_id=sid,
                                detail=f"[模型网关] {note} · 命中 {result['hits']} 条 · 查询 {len(query)} 字",
                                mode=result["mode"], turn_id=result["turn_id"],
                            )
                        else:
                            note = f"skip:{result['reason'] or 'no-hit'}"
                    body = prepared
                finally:
                    conn.close()
            except Exception as exc:  # noqa: BLE001
                body = raw
                note = "error:fail-open"
                sys.stderr.write(f"[gateway] 注入失败，已放行原始请求：{exc!r}\n")

        self.log_message("POST %s → %s (query=%d字)", path, note, len(query or ""))

        self._pass("POST", body)

    def do_GET(self):  # noqa: N802
        if not self._guard():
            return
        if self.path.split("?")[0] == "/ownmem/health":
            self._health()
            return
        self._pass("GET", None)

    def _pass_with_body(self, method: str) -> None:
        raw = self._read_body_413()
        if raw is None:
            return
        self._pass(method, raw or None)

    def do_PUT(self):  # noqa: N802
        if not self._guard():
            return
        self._pass_with_body("PUT")

    def do_PATCH(self):  # noqa: N802
        if not self._guard():
            return
        self._pass_with_body("PATCH")

    def do_HEAD(self):  # noqa: N802
        if not self._guard():
            return
        self._pass("HEAD", None)

    def do_OPTIONS(self):  # noqa: N802
        """网关是代理，OPTIONS 转给上游（审计台才该拒绝跨域，这里不该替上游决定）。"""
        if not self._guard():
            return
        self._pass("OPTIONS", None)

    def do_DELETE(self):  # noqa: N802
        if not self._guard():
            return
        self._pass_with_body("DELETE")

    def _health(self) -> None:
        """本地状态端点（不转发上游）：探测网关活着没有、看基本配置。"""
        info = {"ok": True, "agent": AGENT, "upstream": UPSTREAM,
                "prefix": PREFIX, "db": OWNMEM_DB or str(db.db_path())}
        try:
            conn = db.connect(OWNMEM_DB)
            try:
                info["memories_active"] = conn.execute(
                    "SELECT COUNT(*) c FROM memories WHERE status='active'"
                ).fetchone()["c"]
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            info["db"] = f"error: {exc}"
        body = json.dumps(info, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class GatewayServer(ThreadingHTTPServer):
    # 网关是无跨请求状态的转发器：停机时不必等空闲 keep-alive 线程。
    # （审计台相反——那里 daemon_threads=False 是为了不硬杀正在写库的线程。）
    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


# ---------------------------------------------------------------------------
# 启动
# ---------------------------------------------------------------------------
def serve(port: int = DEFAULT_PORT, upstream: str = "", *, agent: str = "",
          prefix: str = "/v1", db_path: str = "") -> None:
    global UPSTREAM, PREFIX, AGENT, OWNMEM_DB

    UPSTREAM = (upstream or os.environ.get("OWNMEM_UPSTREAM", "")).strip()
    if not UPSTREAM:
        raise SystemExit(
            "缺少上游地址。请设置 OWNMEM_UPSTREAM 或用 --upstream 指定，\n"
            "例如 --upstream https://api.openai.com/v1"
        )
    AGENT = (agent or os.environ.get("OWNMEM_AGENT", "") or "unknown").strip()
    PREFIX = prefix or ""
    OWNMEM_DB = db_path or ""

    httpd = None
    lock_path = proc.acquire_instance_lock(port, "gateway")
    if not lock_path:
        # Windows 的 SO_REUSEADDR 允许重复绑定：不抢锁的话第二个网关
        # 会「绑定成功但收不到连接」，既不报错也不工作。
        raise SystemExit(f"端口 {port} 上已有网关实例在运行（或锁未释放），不重复启动。")
    try:
        try:
            httpd = GatewayServer(("127.0.0.1", port), GatewayHandler)
        except OSError:
            raise SystemExit(f"端口 {port} 被占用，换个端口：ownmem gateway --port 8791")
        hint = f"http://127.0.0.1:{port}{PREFIX}"
        print("OwnMem 模型网关已启动")
        print(f"  agent    : {AGENT}")
        print(f"  上游     : {UPSTREAM}")
        print(f"  harness 配置 base_url → {hint}")
        print(f"  记忆库   : {db_path or db.db_path()}")
        print("  Ctrl+C 停止")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\n已停止")
        finally:
            httpd.server_close()
    finally:
        proc.release_instance_lock(lock_path)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="OwnMem 模型网关：在 LLM 请求层注入记忆")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--upstream", default="", help="真实模型 API base，如 https://api.openai.com/v1")
    ap.add_argument("--agent", default="", help="这个网关实例服务的 agent 名（写进审计归属）")
    ap.add_argument("--prefix", default="/v1", help="对外暴露的路径前缀，默认 /v1")
    ap.add_argument("--db", default="", help="OwnMem 数据库路径，默认用全局数据目录")
    args = ap.parse_args(argv)
    serve(args.port, args.upstream, agent=args.agent, prefix=args.prefix, db_path=args.db)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
