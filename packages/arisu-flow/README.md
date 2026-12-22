# Arisu Flow

**Local-first, zero-credit workflow automation engine (Python + YAML + MCP)** designed as a lightweight, self-owned alternative to Zapier — with native **Arisu Lens** (0-credit web/GitHub/YouTube/PDF extraction) and **Arisu Computer Use** integration.

## Why Arisu Flow?

- **Zero task fees & zero VPS cost:** Run one-off actions directly from Antigravity / Claude / Cursor via MCP, run 24/7 schedules on GitHub Actions (`arisu-flow run-due`), or run locally via CLI.
- **Git-friendly YAML + Hybrid State:** Workflows live as readable `.flow.yaml` files; dedup state lives in atomic, Git-diffable `state.json`; structured execution history lives in zero-dep SQLite (`runs.db`).
- **Safe by default:** Zero `eval()` in template interpolation, strict Pydantic v2 validation, `dry_run=True` default on mutating MCP tools, and automatic secret redaction (`***REDACTED***`) across all logs, SQLite traces, and tool outputs.
- **BYOK (Bring Your Own Keys):** Uses standard environment variables (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `NOTIFY_EMAIL_TO`, `NTFY_TOPIC`).

## Quickstart

```bash
# Install (standalone)
uv sync

# Check local readiness (prints booleans only, never secret values)
uv run arisu-flow doctor --json

# Interactive CLI setup wizard or Local Web Studio (127.0.0.1 only)
uv run arisu-flow init
uv run arisu-flow ui

# Validate & preview the bundled Web/Release Radar flow (0 credits)
uv run arisu-flow validate examples/web_release_radar.flow.yaml
uv run arisu-flow run examples/web_release_radar.flow.yaml --dry-run

# Instant one-off dispatch (Zapier MCP style)
uv run arisu-flow dispatch telegram --text "Hello from Arisu Flow" --dry-run
```

## Built-in Connectors (v0.1)

| Namespace | Actions | Notes |
| :--- | :--- | :--- |
| `notify` | `notify.telegram`, `notify.email`, `notify.discord`, `notify.ntfy`, `notify.multi` | Zero-dep stdlib HTTP/SMTP + Arisu Moonlit Sapphire HTML email card |
| `http` | `http.request` | Generic REST/Webhook caller (GET/POST/PUT/PATCH/DELETE, JSON parsing) |
| `state` | `state.dedup`, `state.get`, `state.set` | Atomic Git-friendly JSON KV store for anti-duplicate alerts |
| `arisu_lens` | `arisu_lens.scrape`, `arisu_lens.scrape_many`, `arisu_lens.map`, `arisu_lens.search` | 0-credit local reader via `arisu-cua` (`packages/arisu-cua` / optional extra) |
| `format` | `format.radar_digest` | Deterministic title + outline + excerpt + link formatter (0 LLM API keys) |

## MCP Server (`arisu-flow`)

Expose 6 focused tools to Antigravity, Claude Code, Cursor, or OpenCode:
- `arisu_flow_list` — discover `.flow.yaml` files and last run status
- `arisu_flow_validate` — check schema, template references, and required env keys
- `arisu_flow_run` — execute a workflow (`dry_run=True` default)
- `arisu_flow_dispatch` — instant Telegram / Email / Discord / ntfy / HTTP action (`dry_run=True` default)
- `arisu_flow_runs` — inspect SQLite execution traces
- `arisu_flow_doctor` — verify runtime and notification channel readiness

On Windows, install directly into Antigravity (WDAC-safe signed Python + `PYTHONPATH`):

```powershell
powershell -ExecutionPolicy Bypass -File scripts/install_plugin.ps1
```

## License

MIT — see [LICENSE](LICENSE).
