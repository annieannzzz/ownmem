"""Print client configuration and launch a disposable audit console demo."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from contextlib import closing
from tempfile import TemporaryDirectory

from .core import db, sessions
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


def demo(port: int, *, open_browser: bool) -> None:
    from .webui import serve

    with TemporaryDirectory(prefix="ownmem-demo-") as data_dir:
        previous = os.environ.get("OWNMEM_HOME")
        os.environ["OWNMEM_HOME"] = data_dir
        try:
            with closing(db.connect()) as conn:
                sid = "demo-release"
                sessions.set_project(conn, sid, "示例发布")
                rule = guarded_write(conn, "部署前由第二位同事审批变更。", session_id=sid, agent="demo",
                                     tags="alias:上线谁点头", importance="high", category="rule")
                guarded_write(conn, "服务发布失败时，优先回滚到上一个稳定版本。", session_id=sid,
                              agent="demo", kind="pitfall", evidence=rule["id"], category="workflow")
                recall_context(conn, "这次上线谁点头？", session_id=sid, agent="demo", channel="hook")
                sessions.set_mode(conn, sid, "incognito", agent="demo")
                guarded_write(conn, "建议下回准备一份演练清单。", session_id=sid, agent="demo")
            print(f"演示库使用临时目录。打开 http://127.0.0.1:{port}/#/audit 查看第一张回执。", flush=True)
            serve(port=port, open_browser=open_browser)
        finally:
            if previous is None:
                os.environ.pop("OWNMEM_HOME", None)
            else:
                os.environ["OWNMEM_HOME"] = previous
