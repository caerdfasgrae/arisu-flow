# Arisu Flow Suite

**Local-first, zero-credit AI Workflow Automation & Computer Use Suite** in a single `uv` workspace:

- [`packages/arisu-flow`](packages/arisu-flow) — Python + YAML + MCP workflow engine
  (Telegram, Arisu HTML Email, Discord, ntfy, HTTP, JSON dedup state, SQLite ledger, `run-due`).
- [`packages/arisu-cua`](packages/arisu-cua) — High-speed local Computer Use MCP server
  (Chrome CDP, **Arisu Lens v3** 0-credit web/GitHub/YouTube/PDF reader, UIA Diff, Takeover safety).

## Quickstart

```bash
uv sync --all-packages
uv run --package arisu-flow arisu-flow doctor --json
uv run --package arisu-flow arisu-flow run \
  packages/arisu-flow/examples/web_release_radar.flow.yaml --dry-run
```

## License

MIT
