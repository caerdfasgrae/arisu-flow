# Arisu Flow Suite

Local-first workflow automation and computer-use suite in a single `uv` workspace:

- [`packages/arisu-flow`](packages/arisu-flow): Python, YAML, and MCP workflow engine
  (Telegram, Arisu HTML Email, Discord, ntfy, HTTP, `llm.complete`, `mcp.call`, JSON dedup state, SQLite ledger, `run-due`, and localhost Web UI).
- [`packages/arisu-cua`](packages/arisu-cua): Local Computer Use MCP server
  (Chrome CDP, Arisu Lens local web/GitHub/YouTube/PDF reader, UIA diff, and takeover safety).

## Quickstart

```bash
uv sync --all-packages
uv run --package arisu-flow arisu-flow doctor --json
uv run --package arisu-flow arisu-flow ui
uv run --package arisu-flow arisu-flow run \
  packages/arisu-flow/examples/web_release_radar.flow.yaml --dry-run
```

## License

MIT
