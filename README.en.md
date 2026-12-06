# OwnMem

> **Switch agents. Pick up where you left off.** OwnMem gives Claude Code, Codex, and other MCP clients a shared local project memory. A new chat can pick up your decisions, previous mistakes, and next step.

[Download the latest release](https://github.com/annieannzzz/ownmem/releases/latest) · [Quickstart](#quickstart) · [中文文档](README.md) · [Changelog](CHANGELOG.md)

## What a handoff looks like

| Claude Code saves progress | Codex starts a new chat | You inspect the handoff |
| --- | --- | --- |
| The migration script passed. The last run missed regular-user permissions. | Recall the release decision and earlier pitfall. Run staging tests with a regular account next. | See which three memories were recalled and which agent wrote them. |

![OwnMem audit console showing three recalled memories in a synthetic Claude Code to Codex handoff](docs/screenshots/handoff.png)

If you have `uv`, run a handoff demo directly from the current source.

```bash
uvx --from https://github.com/annieannzzz/ownmem/archive/refs/heads/main.zip ownmem demo --terminal
```

From a source installation, `ownmem demo --terminal` prints the handoff just once, and `ownmem demo` opens its audit receipt. Both use synthetic data and temporary SQLite storage, with no model API key required.

- **Share project memory across agents.** Retrieve decisions, progress, and pitfalls by category.
- **Control what a chat can use.** Choose allowed categories, start with a blank context, or review staged writes.
- **See what was recalled.** Inspect entries, sources, and context costs, or preview the next recall.

## Quickstart

1. **Install.** Use Python 3.10 or later. Download the `.whl` from the [latest release](https://github.com/annieannzzz/ownmem/releases/latest) and install it with `python -m pip install <wheel-file>`. From a source checkout, run `python -m pip install .`.
2. **Connect a client.** Run `ownmem setup codex --hooks` or `ownmem setup claude --hooks`, merge the printed configuration, then restart the client. Omit `--hooks` for MCP-only use.
3. **Try a handoff.** Run `ownmem project atlas --session <session-id>` for both chats. Ask the first agent to save its progress to OwnMem, then ask the second to read the handoff and continue. Open `ownmem ui` for session IDs and recall receipts.

The database lives at `~/.ownmem/ownmem.db`. The core uses the Python standard library. Recalled content can enter the context sent to your configured model provider.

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

- OwnMem stores its database locally in SQLite and has no telemetry or hosted account requirement.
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
