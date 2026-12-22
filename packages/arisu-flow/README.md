# Arisu Flow

Local-first Python, YAML, and MCP workflow automation engine. Run declarative `.flow.yaml` pipelines locally, inside AI coding agents (Antigravity, Claude Code, Cursor, OpenCode), or on GitHub Actions schedules with zero per-task fees.

## Features

- **No task fees or hosted server:** Run on-demand via MCP or CLI, schedule via GitHub Actions (`arisu-flow run-due`), or manage locally in the browser (`arisu-flow ui`).
- **Readable YAML and local state:** Workflows live in `.flow.yaml`; deduplication state lives in atomic, Git-diffable `state.json`; run traces live in SQLite (`runs.db`).
- **Safe defaults:** No `eval()` in template interpolation, Pydantic v2 schema validation, `dry_run=True` default on mutating MCP tools, and automatic secret redaction (`***REDACTED***`) in logs, SQLite traces, and tool outputs.
- **Bring Your Own Keys (BYOK):** Uses standard `.env` keys (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `SMTP_*`, `NOTIFY_EMAIL_TO`, `DISCORD_WEBHOOK_URL`, `NTFY_TOPIC`, `GEMINI_API_KEY`, `LLM_BASE_URL`).

## Quickstart

```bash
# Install
uv sync

# Check runtime, Arisu Lens, MCP servers, and configured channels (booleans only)
uv run arisu-flow doctor --json

# Configure local ~/.arisu-flow/.env via CLI wizard or local Web UI (127.0.0.1 only)
uv run arisu-flow init
uv run arisu-flow ui

# Validate and dry-run the bundled release radar flow
uv run arisu-flow validate examples/web_release_radar.flow.yaml
uv run arisu-flow run examples/web_release_radar.flow.yaml --dry-run

# Send a one-off preview
uv run arisu-flow dispatch telegram --text "Hello from arisu-flow" --dry-run
```

## Built-in Connectors (v0.2)

| Namespace | Actions | Notes |
| :--- | :--- | :--- |
| `notify` | `notify.telegram`, `notify.email`, `notify.discord`, `notify.ntfy`, `notify.multi` | Stdlib HTTP/SMTP + Arisu Moonlit Sapphire HTML email card |
| `http` | `http.request` | REST and webhook requests (GET/POST/PUT/PATCH/DELETE, JSON parsing) |
| `state` | `state.dedup`, `state.get`, `state.set` | Atomic Git-friendly JSON store for deduplication |
| `arisu_lens` | `arisu_lens.scrape`, `arisu_lens.scrape_many`, `arisu_lens.map`, `arisu_lens.search` | Local web/GitHub/YouTube/PDF reader via `arisu-cua` |
| `format` | `format.radar_digest` | Deterministic title, outline, excerpt, and link digest (no LLM key needed) |
| `llm` | `llm.complete` | Optional BYOK summary via Gemini REST or OpenAI-compatible APIs (Ollama, OpenRouter, OpenAI) |
| `mcp` | `mcp.call` | Invoke tools on any local stdio MCP server (e.g., `arisu-cua`) |

## MCP Server (`arisu-flow`)

Exposes 6 tools over stdio:
- `arisu_flow_list`: discover `.flow.yaml` files and last run status
- `arisu_flow_validate`: validate schema, step references, and referenced env keys
- `arisu_flow_run`: run a workflow (`dry_run=True` by default)
- `arisu_flow_dispatch`: one-off action for Telegram, Email, Discord, ntfy, multi, or HTTP (`dry_run=True` by default)
- `arisu_flow_runs`: inspect SQLite run history and step traces
- `arisu_flow_doctor`: check runtime, Arisu Lens, MCP servers, and channel booleans

On Windows, install directly into Antigravity:

```powershell
powershell -ExecutionPolicy Bypass -File scripts/install_plugin.ps1
```

## License

MIT. See [LICENSE](LICENSE).
