"""Print client configuration and launch a disposable audit console demo."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from .core import audit, db, digest, sessions
from .gateway.policy import guarded_write
from .gateway.recall import recall_context


def client_config(client: str, hooks: bool) -> str:
    agent = "claude-code" if client == "claude" else "codex"
    mcp_env = {"OWNMEM_AGENT": agent, "OWNMEM_SESSION_BINDING": "hook" if hooks else "process"}
    python = sys.executable
    if client == "codex":
        config = '\n'.join([
            '[mcp_servers.ownmem]',
            f'command = {json.dumps(python, ensure_ascii=False)}',
            'args = ["-m", "ownmem.mcp_server"]',
            '[mcp_servers.ownmem.env]',
            *(f'{key} = {json.dumps(value)}' for key, value in mcp_env.items()),
        ])
    else:
        config = json.dumps({"mcpServers": {"ownmem": {
            "command": python, "args": ["-m", "ownmem.mcp_server"], "env": mcp_env,
        }}}, ensure_ascii=False, indent=2)
    if not hooks:
        return config

    def event(*args: str) -> list[dict]:
        argv = ["-m", "ownmem.cli", *args]
        hook = {"type": "command", "timeout": 10}
        if client == "claude":
            hook.update(command=python, args=argv)
        else:
            hook["command"] = (subprocess.list2cmdline([python, *argv]) if os.name == "nt"
                               else shlex.join([python, *argv]))
        return [{"hooks": [hook]}]

    hook_config = {"hooks": {
        "UserPromptSubmit": event("recall", "--hook", client),
        "SessionEnd": event("session-end", "--agent", agent),
    }}
    return config + "\n\n" + json.dumps(hook_config, ensure_ascii=False, indent=2)


def demo(port: int, *, open_browser: bool, terminal: bool = False) -> None:
    with TemporaryDirectory(prefix="ownmem-demo-") as data_dir:
        with closing(db.connect(Path(data_dir) / "ownmem.db")) as conn:
            result, receipt = _demo_handoff(conn)
        if terminal:
            print("Claude Code → OwnMem → Codex")
            print("本地合成示例 / Local simulation")
            print("\nCodex · 接手时收到的上下文 / Handoff context\n")
            print(result["context"])
            print(f"\n审计回执 / Audit · {receipt['injection_turns']} turn · "
                  f"{receipt['distinct_memories_read']} memories · {receipt['writes']} writes")
            return

        from .webui import serve

        previous = os.environ.get("OWNMEM_HOME")
        os.environ["OWNMEM_HOME"] = data_dir
        try:
            path = "#/audit?session=demo-codex"
            print(f"演示库使用临时目录。打开 http://127.0.0.1:{port}/{path} 查看交接回执。", flush=True)
            serve(port=port, open_browser=open_browser, start_page=path, reuse_existing=False)
        finally:
            if previous is None:
                os.environ.pop("OWNMEM_HOME", None)
            else:
                os.environ["OWNMEM_HOME"] = previous


def _demo_handoff(conn) -> tuple[dict, dict]:
    """Run one synthetic handoff through the same store, digest and recall as clients."""
    writer, reader = "demo-claude", "demo-codex"
    sessions.set_project(conn, writer, "atlas", agent="claude-code")
    memories = (
        ("decision", "conclusion", "发布决策：先在预发环境验证，再发布到生产。"),
        ("workflow", "pitfall", "发布踩坑：上次只测了管理员账号，漏掉普通用户权限。"),
        ("progress", "conclusion", "发布进度：迁移脚本已验证。下一步用普通用户账号跑预发回归。"),
    )
    for category, kind, text in memories:
        result = guarded_write(conn, text, session_id=writer, agent="claude-code", category=category,
                               kind=kind, importance="high")
        if not result["ok"]:
            raise RuntimeError(result["message"])
    sessions.end_session(conn, writer)
    digest.save(conn, writer, agent="claude-code")

    sessions.set_project(conn, reader, "atlas", agent="codex")
    sessions.set_categories(conn, reader, "decision,workflow,progress")
    result = recall_context(conn, "接手发布：上次的决策、踩坑和下一步是什么？", session_id=reader,
                            agent="codex", channel="hook")
    sessions.set_mode(conn, writer, "incognito", agent="claude-code")
    guarded_write(conn, "下一次发布可以考虑加一份演练清单。", session_id=writer, agent="claude-code")
    return result, audit.receipt(conn, reader)
