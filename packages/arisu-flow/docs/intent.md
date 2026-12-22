# Arisu Flow v0.1 — Confirmed Statement of Intent

- **Outcome:** Build **Arisu Flow v0.1**, a 0-credit Python + YAML + MCP workflow automation engine (Zapier alternative), targeting a unified flagship open-source `uv` workspace repository (`caerdfasgrae/arisu-flow`) housing `packages/arisu-flow` and `packages/arisu-cua`.
- **User:** Abyan first (Antigravity Local/Remote Agent MCP + GitHub Actions scheduled flows + Local CLI for CUA), engineered cleanly (BYOK, MIT, Privacy Gate) for open-source adoption.
- **Why now:** Connect Antigravity and scheduled background automations to Telegram, Email, HTTP/Webhooks, and Arisu Lens/CUA with zero task fees and zero VPS hosting costs.
- **Success (v0.1 Definition of Done):**
  1. **Antigravity MCP (`arisu-flow`)** executes instant one-off **Telegram / Arisu HTML Email / HTTP** dispatches and validates/runs `.flow.yaml` workflows with safe `dry_run=True` default and automatic secret redaction.
  2. **1 real end-to-end workflow ("Web/Release Radar")** — Arisu Lens 0-credit scrape → Git-friendly JSON dedup state → deterministic digest → Telegram + Arisu Moonlit Sapphire HTML Email — verified locally and runnable on GitHub Actions.
  3. **Zero local breakage:** `projects/arisu-computer-use/` remains untouched in `arisu-ai-kit`, while `publish_public_workspace.py` cleanly assembles the unified `uv` workspace (`packages/arisu-flow` + `packages/arisu-cua`) for `caerdfasgrae/arisu-flow`.
- **Constraints:** Pure Python 3.11+, 0 server cost, **100% deterministic (0 LLM API keys in v0.1)**, reuses existing env conventions (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `SMTP_*`, `NOTIFY_EMAIL_TO`, `NTFY_TOPIC`), zero `eval()`, strict secret redaction across logs/SQLite/MCP output.
- **Out of Scope (v0.1):** Visual drag-and-drop UI, always-on 24/7 webhook or 2-way Telegram bot daemon, BYOK `llm.complete` connector (v0.2), third-party OAuth SaaS broker, forced migration of `edlink-watcher` or `arisu-ops`.
