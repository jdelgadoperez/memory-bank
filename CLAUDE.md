# Memory Bank

Local vector DB for ingesting and searching AI chat histories (Claude Code, Claude Desktop, ChatGPT).

## Setup

**One-step installer (recommended)**

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/jdelgadoperez/memory-bank/main/install.sh)
```

Installs `uv` if needed, installs from GitHub, wires hooks and MCP server, and runs an initial ingest. No repo clone required.

**Manual (uv tool)**

```bash
uv tool install "git+https://github.com/jdelgadoperez/memory-bank.git"
memory-bank setup install --on recommended
memory-bank ingest claude-code
```

To update: `memory-bank update`

**Clone (contributors / local dev)**

```bash
git clone https://github.com/jdelgadoperez/memory-bank
cd memory-bank
uv sync
mkdir -p ~/.local/bin
ln -sf "$PWD/.venv/bin/memory-bank" ~/.local/bin/memory-bank
memory-bank setup install --on recommended
memory-bank ingest claude-code
```

The `memory-bank` CLI is now available. The Qdrant DB is stored at `~/.memory-bank/qdrant/` by default.

## Quick start

```bash
# 1. Ingest Claude Code history
memory-bank ingest claude-code

# 2. Ingest ChatGPT history
memory-bank ingest chatgpt -p '~/Documents/ChatGPT Export'

# 3. Search
memory-bank search "authentication bug fix"
memory-bank search "docker networking" --since 7d --context 3

# 4. Browse sessions
memory-bank sessions --project my-app
memory-bank session abc123def456

# 5. Stats
memory-bank stats
```

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `MEMORY_BANK_DB` | `~/.memory-bank/qdrant` | Override DB storage path |
| `CLAUDE_PROJECTS_DIR` | `~/.claude/projects` | Override Claude Code source path |
| `CLAUDE_DESKTOP_PATH` | `~/Library/Application Support/Claude` | Override Claude Desktop source path |
| `ANTHROPIC_API_KEY` | — | Required for the search agent script |
| `MEMORY_BANK_RECALL` | — | Set to `0` to temporarily disable the recall (UserPromptSubmit) hook |
| `QDRANT_URL` | — | Override the Qdrant server URL (e.g. `http://localhost:6333`). Skips Docker auto-start. |
| `MEMORY_BANK_ALLOW_EMBEDDED` | — | Allow embedded Qdrant for collections >20k points |

## Auto-ingest via hooks

Keep your DB current automatically by hooking into Claude Code's session lifecycle:

```bash
# Install a Stop hook (runs ingest after each session — recommended)
memory-bank hooks install

# Install a recall hook (injects past context into every prompt)
memory-bank hooks install --on recall

# Install both stop + recall (recommended combo)
memory-bank hooks install --on recommended

# Check what's installed
memory-bank hooks status

# Remove all memory-bank hooks
memory-bank hooks uninstall
```

The **Stop hook** runs `memory-bank ingest claude-code` in the background after each session ends. Output goes to `~/.memory-bank/ingest.log`.

The **SessionStart hook** searches the DB for relevant past work related to the current project, writes a summary to `~/.memory-bank/context.md`, and injects that context into the project's `CLAUDE.local.md` (untracked, fenced with HTML comment markers) so Claude Code picks it up automatically at session start without polluting version control.

The **PreCompact hook** runs `memory-bank ingest claude-code` before context compaction, ensuring the full transcript is captured in the vector DB before Claude Code prunes it.

The **Recall hook** (UserPromptSubmit) searches your history before each prompt and injects relevant past context into Claude's conversation via stdout. Only errors are written to `~/.memory-bank/ingest.log` (stderr redirect); the hook's stdout is passed through to Claude unmodified. Disable temporarily with `MEMORY_BANK_RECALL=0`.

Ingest and distill acquire a file lock (`~/.memory-bank/ingest.lock`) to prevent overlapping runs. If a hook fires while another ingest is running, it queues the source and exits; the lock holder drains the queue before releasing.

### Hook combinations (`--on`)

| Value | What gets installed |
|---|---|
| `stop` | Stop hook only |
| `start` | SessionStart hook only |
| `recall` | UserPromptSubmit (recall) hook only |
| `precompact` | PreCompact hook only |
| `distill` | Stop hook that generates AI summaries (requires `ANTHROPIC_API_KEY`) |
| `both` | Stop + SessionStart |
| `recommended` | Stop + UserPromptSubmit (recall) + distill (**default**) |
| `all` | Stop + SessionStart + PreCompact + UserPromptSubmit + distill |

## MCP server

Run memory-bank as a native MCP server so Claude can call `search_memory`,
`get_session`, and `list_sessions` as tools without any shell-out or SKILL.md.
`search_memory` accepts an optional `category` parameter (bugfix, feature, refactor, decision, research) to filter results by message type.

```bash
memory-bank mcp
```

The repo includes a project-level `.mcp.json` that Claude Code and Claude Desktop can pick up automatically. To register globally, add to `claude_desktop_config.json` (Claude Desktop) or Claude Code `settings.json` (done automatically by `setup install`):

```json
{
  "mcpServers": {
    "memory-bank": {
      "command": "memory-bank",
      "args": ["mcp"]
    }
  }
}
```

## CLI reference

```
memory-bank ingest claude-code [--path PATH] [--full]
memory-bank ingest claude-desktop --path PATH
memory-bank ingest chatgpt --path PATH
memory-bank ingest all
memory-bank ingest custom          # show Python API usage for custom sources

memory-bank search QUERY [--limit N] [--source SOURCE] [--project PROJECT]
                         [--role user|assistant] [--session ID]
                         [--since EXPR] [--before EXPR] [--context N]
                         [--category CAT] [--min-score FLOAT]
                         [--current-project] [--dedupe]
                         [--agent] [--snippet N] [--json]
                         # --category values: bugfix, feature, refactor, decision, research

memory-bank sessions [--source SOURCE] [--project PROJECT]
                     [--since EXPR] [--before EXPR] [--limit N] [--json]

memory-bank session SESSION_ID [--json]

memory-bank stats
memory-bank delete [SOURCE] [--since EXPR] [--yes]

memory-bank distill [--since EXPR] [--before EXPR] [--limit N]
                    [--min-messages N] [--replace-raw] [--hard] [--dry-run]
memory-bank migrate --to server|embedded [--db DIR] [--url URL]
                    [--batch-size N] [--pause SECONDS] [--dry-run]
memory-bank ui [-p PORT] [-B|--no-browser] [--db PATH]
memory-bank ui start               # background daemon
memory-bank ui stop
memory-bank ui restart
memory-bank ui status
memory-bank ui dev                 # auto-reload on source changes
memory-bank mcp

memory-bank setup install [--skip-hooks] [--on stop|start|precompact|recall|distill|both|recommended|all]
memory-bank setup uninstall
memory-bank setup status

memory-bank hooks install [--on stop|start|precompact|recall|distill|both|recommended|all]
memory-bank hooks uninstall
memory-bank hooks status

memory-bank update [--dir DIR]
```

By default, `ingest claude-code` only processes files that changed since the last successful ingest. Pass `--full` to ignore the incremental state and do a full rescan.

## Compacting old history (`distill --replace-raw`)

Ingest slows as the collection grows. `distill --replace-raw` collapses an old
session down to a single searchable summary record, then deletes its raw messages —
trading full-fidelity transcripts for a large reduction in point count.

```bash
# 1. Always preview first — shows how many sessions match and what will be removed
memory-bank distill --before 90d --replace-raw --min-messages 10 --dry-run

# 2. Batch through the backlog (one API call per session, so chunk large runs)
memory-bank distill --before 90d --replace-raw --min-messages 10 --limit 200

# 3. Only once you're satisfied nothing important vanished, reclaim the space
memory-bank distill --before 90d --replace-raw --min-messages 10 --hard
```

| Flag | Why it matters |
|---|---|
| `--before` | Upper age bound. Relaxes the `--since 3h` default so old sessions are reachable at all. |
| `--replace-raw` | Deletes raw messages **after** the summary is written. A failed summarization leaves that session untouched. |
| `--hard` | Required to actually shrink the collection — soft-deleted points stay resident until purged (90d). Irreversible. |
| `--limit N` | Cost per run scales with *session count*, not message count. Batch large backlogs. |
| `--min-messages N` | Skips tiny sessions where an API call reclaims almost nothing. |

Notes:
- Ordering is guaranteed: the summary is durably upserted before any delete runs, so
  an interrupted run never loses data.
- The summary record itself is excluded from deletion via `exclude_role`.
- Without `--hard`, soft-deleted points are re-scanned by the auto-purge pass on every
  ingest until they expire — so the collection will not shrink yet.
- This is lossy. Old sessions become bullet summaries; they cannot be replayed verbatim.
  `metadata.distilled_from` preserves which session a summary came from.

### Time expressions (`--since` / `--before`)

Accepted everywhere a time filter is available:

| Expression | Meaning |
|---|---|
| `7d` | 7 days ago |
| `2w` | 2 weeks ago |
| `1m` | 1 month ago (30 days) |
| `2025-01-01` | Absolute date |
| `2025-01-01T12:00:00` | Absolute datetime |

## Adding a custom data source

```python
from memory_bank.ingestors.custom import CustomIngestor, SourceRecord

def my_mapper(record: dict) -> SourceRecord | None:
    return SourceRecord(
        session_id=record["thread_id"],
        role="user" if record["from_me"] else "assistant",
        content=record["text"],
        timestamp=record["date"],
        project=record.get("channel", ""),
        metadata={"platform": "slack"},
    )

ingestor = CustomIngestor(
    source_name="slack",
    file_path="slack_export.json",
    mapper=my_mapper,
)
```

Then wire it into the CLI or call the DB directly:

```python
from memory_bank.db import MemoryDB
db = MemoryDB()
for msg in ingestor.iter_messages():
    db.upsert([msg])
```

## Search agent (interactive)

```bash
# Interactive chat mode
ANTHROPIC_API_KEY=sk-... python scripts/search_agent.py

# Single query
ANTHROPIC_API_KEY=sk-... python scripts/search_agent.py "What was that Docker fix I did?"
```

## Claude Code integration

Install skills and hooks in one step:

```bash
memory-bank setup install          # symlinks skills + installs hooks
memory-bank setup status           # check what's installed
memory-bank setup uninstall        # remove everything
```

Two skills are included:
- **memory-search** — semantic search over past conversations
- **memory-recall** — full session context retrieval and synthesis

## Project structure

```
src/memory_bank/
├── schema.py              — ChatMessage dataclass + IngestResult
├── db.py                  — Qdrant wrapper (upsert, search, stats, delete, sessions)
├── cli.py                 — CLI entry point + shared config
├── categorizer.py         — keyword-based message categorization
├── router.py              — ingest routing (direct DB or HTTP via UI server)
├── mcp_server.py          — FastMCP server (search_memory, get_session, list_sessions)
├── commands/
│   ├── ingest.py          — ingest subcommands (claude-code, claude-desktop, all, custom)
│   ├── search.py          — search + sessions + session commands
│   ├── manage.py          — stats + delete commands
│   ├── migrate.py         — copy data between embedded and server Qdrant
│   ├── hooks.py           — hooks install/uninstall/status
│   ├── setup.py           — setup install/uninstall/status
│   ├── update.py          — update command (uv tool upgrade or git pull)
│   ├── _recall_guard.py   — recall hook logic and skip patterns
│   └── mcp.py             — mcp command
├── ui/
│   ├── server.py          — HTML template + HTTP server + ui group command
│   └── daemon.py          — background daemon (start/stop/restart/status/dev)
├── skills/
│   ├── memory-search/SKILL.md — semantic search skill
│   └── memory-recall/SKILL.md — full session context retrieval skill
└── ingestors/
    ├── base.py            — BaseIngestor ABC
    ├── claude_code.py     — ~/.claude/projects/**/*.jsonl
    ├── claude_desktop.py  — Claude Desktop JSON export
    ├── chatgpt.py         — ChatGPT data export (conversations.json)
    └── custom.py          — generic mapper-based ingestor

scripts/
└── search_agent.py        — Agentic search via Anthropic API
```
