# OwnMem

> **Own your memory.** Your agent's memory should be visible to you, controlled by you, and erasable by you.

[中文文档](README.md) · [Changelog](CHANGELOG.md) · [Contributing](CONTRIBUTING.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)
[![Zero dependencies](https://img.shields.io/badge/dependencies-0-green.svg)](pyproject.toml)

OwnMem is a **memory control layer** for AI agents. It turns "what did my agent remember about me?" from a black box into an auditable ledger.

| Pain point | Without OwnMem | With OwnMem |
|---|---|---|
| **Memory bias** | An old profile is injected automatically; an incomplete snapshot stands in for the whole person | `blank` mode: no history is injected this turn |
| **Agents never check memory** | Memory tools rely on the model's initiative, so nobody calls them | Automatic recall through hooks: memory enters context on its own |
| **Nothing is visible or erasable** | Something was saved behind your back; no way to inspect or remove it | Audit log + session receipt: every read and write leaves a record |

Zero dependencies (Python standard library only), 100% local data, no telemetry. Works with any agent that can speak MCP — and with agents that cannot, through the model gateway.

---

## Install

Requires Python >= 3.10.

```bash
git clone https://github.com/annieannzzz/ownmem.git
cd ownmem
pip install -e .
ownmem doctor
```

Run `ownmem setup codex --hooks` or `ownmem setup claude --hooks` to print the client configuration. Omit `--hooks` for MCP-only use. Open `ownmem ui` to inspect the per-turn audit. `ownmem demo` launches a separate console with synthetic data, and `ownmem recall --preview --prompt "…" --json` previews recall without recording hits or audit events.

The database lives at `~/.ownmem/ownmem.db`. Recalled content can be included in requests to the configured model provider. Published wheels will be attached to [GitHub Releases](https://github.com/annieannzzz/ownmem/releases).

The memory console groups entries by profile, preference, rule, decision, progress and handoff, workflow, reference, and uncategorized. Existing entries start as uncategorized. Agents can set `category` when saving a memory, or use `auto` to classify it locally. Use `ownmem categorize rule <memory-id>` or the bulk organizer to move entries, and `ownmem category-scope rule,decision,progress --session <id>` to scope automatic recall and model reads and writes for a chat.

## Four modes

| Mode | Read | Write | Use for |
|---|:---:|:---:|---|
| `normal` | yes | yes | everyday |
| `incognito` | yes | no | stage attempted writes locally for review |
| `blank` | no | yes | answer without old impressions, but keep the output |
| `ghost` | no | no | both directions cut |

Incognito can recall existing memories. Discarding or pruning a staged candidate removes its text and associated audit excerpts from the active database. The event itself remains. Incognito and ghost sessions skip digest persistence.

## Three ledgers

`kind` separates what a memory *is*:

- `conclusion` — settled facts and decisions
- `process` — how things were thought through at the time
- `pitfall` — a road that turned out to be a dead end; writing the same pitfall again increments a recurrence counter instead of creating a duplicate

## Governance: the ledger must not rot

| Command | What it does |
|---|---|
| `ownmem supersede <id> "new conclusion"` | Supersede an old conclusion; the old one stays searchable for archaeology but stops being injected |
| `ownmem link <old> <new>` | Link two **existing** memories without creating a third copy |
| `ownmem duplicates` | Full-library near-duplicate audit: lists similar pairs, marks whether they are linked, and suggests an action. **Reports only; never auto-merges** |
| `ownmem doctor` | Attention-budget and governance health |
| `ownmem unreached` | Zombie memories that no realistic query can recall |
| `ownmem divergence "topic"` | Put disagreeing conclusions from different agents side by side |
| `ownmem upgrade --dry-run` | Which process notes qualify to become conclusions |

The write gate answers "may this *new* item in?"; `duplicates` answers "what is already in the room?". Both are needed — a gate at the entrance can never clean up a backlog, and a backlog audit cannot stop the next bad write.

## Connect an agent

**A. MCP stdio** (Claude Code, Cline, OpenCode, ...):

```json
{
  "mcpServers": {
    "ownmem": {
      "command": "python",
      "args": ["-m", "ownmem.mcp_server"],
      "env": { "PYTHONPATH": "<absolute path to the cloned repo>" }
    }
  }
}
```

**B. Hook** — automatic recall when a harness supports `UserPromptSubmit`:

```bash
ownmem recall --hook claude
```

**C. Model gateway** — for agents with no hook or MCP support. Point the harness's `base_url` at OwnMem, which injects memory at the request layer:

```bash
ownmem gateway --upstream https://your-llm-provider/v1 --port 8790
```

See [docs/claude-code-hook.md](docs/claude-code-hook.md) and [docs/gateway.md](docs/gateway.md).

## Common commands

```bash
ownmem status
ownmem recall --prompt "what was the deployment decision"
ownmem add "..." --auto          # write through the quality gate
ownmem edit m_xxx "rewritten"    # rewrite in place, never a parallel copy
ownmem duplicates --topics       # duplicates + topic clusters + oversized entries
ownmem audit --limit 20
ownmem receipt
ownmem ui                       # web audit console at 127.0.0.1:8787
```

## Privacy boundary (the honest version)

- All data stays in a local SQLite file. No network calls, no telemetry, no accounts.
- The audit log records *what was read and written*; it is a ledger for you, not a sync mechanism.
- `wipe` can erase everything from a given source, hard or soft.
- OwnMem does **not** encrypt the database at rest. Anyone with access to your user account can read `~/.ownmem/ownmem.db`. If you need encryption, use full-disk encryption.
- The model gateway forwards requests to your upstream provider exactly as your harness would. OwnMem adds memory to the prompt; it does not change where your data goes.

## Architecture

```
ownmem/
├── core/                     SQLite store, BM25 search, duplicate detection, audit, sessions
├── gateway/                  quality gate, recall renderer, model gateway proxy
├── cli.py                    single CLI entry (also the hook entry)
├── mcp_server.py             zero-dependency MCP stdio server
├── mcp_stdio.py
└── webui.py                  local audit console
```

## License

MIT — see [LICENSE](LICENSE).
