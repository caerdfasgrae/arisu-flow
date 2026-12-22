---
name: arisu-flow
description: Local-first, zero-credit workflow automation and instant notification dispatcher via the arisu-flow MCP server. Use when the user asks to send a Telegram message, Arisu HTML email, Discord/ntfy alert, HTTP webhook, or validate/run/inspect `.flow.yaml` automations (including Arisu Lens Web/Release Radar).
---

# Arisu Flow — Local-First MCP Workflow Engine

Use the `arisu-flow` MCP server for 0-credit instant dispatches and declarative `.flow.yaml` workflows without relying on paid third-party automation SaaS.

## Available Tools
1. `arisu_flow_doctor()` — Verify runtime, Arisu Lens availability, and which notification channels (`telegram`, `email_smtp`, `discord`, `ntfy`) are configured (booleans only, zero secret values).
2. `arisu_flow_list(flows_dir=None)` — List `.flow.yaml` workflows and their latest execution status.
3. `arisu_flow_validate(flow_path)` — Validate schema, step references, connector names, and missing secrets before running.
4. `arisu_flow_run(flow_path, dry_run=True, vars_override=None, state_file=None)` — Execute a workflow. Always preview with `dry_run=True` first unless the user explicitly requested a live send.
5. `arisu_flow_dispatch(channel, payload, dry_run=True)` — Instant one-off action for `telegram`, `email`, `discord`, `ntfy`, `multi`, or `http`.
6. `arisu_flow_runs(limit=10, flow_id=None, run_id=None)` — Inspect SQLite run ledger & per-step redacted traces.

## Safety Rules
- **Dry-run before mutating live:** When running a new or edited workflow, run `arisu_flow_validate` and `arisu_flow_run(..., dry_run=True)` first, confirm the preview with the user, then pass `dry_run=False`.
- **Zero secret exposure:** Never hardcode tokens or passwords into `.flow.yaml`; reference `{{ secrets.KEY_NAME }}` or rely on standard BYOK environment variables (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `SMTP_USER`, `SMTP_PASSWORD`, `NOTIFY_EMAIL_TO`).
