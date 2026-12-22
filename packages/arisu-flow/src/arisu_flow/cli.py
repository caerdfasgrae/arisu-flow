"""CLI entrypoint for Arisu Flow (`arisu-flow`)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from arisu_flow.runtime import (
    CHANNEL_TO_CONNECTOR,
    build_engine,
    discover_flows,
    dispatch_one_off,
    run_doctor,
    run_due_flows,
    validate_flow_file,
)
from arisu_flow.schema import load_flow


def _parse_kv_pairs(pairs: list[str] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in pairs or []:
        if "=" not in item:
            raise ValueError(f"Expected KEY=VALUE for --var, got: {item!r}")
        k, v = item.split("=", 1)
        out[k.strip()] = v
    return out


def _print_json(data: Any) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(json.dumps(data, indent=2, ensure_ascii=False))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="arisu-flow",
        description="Local-first Python, YAML, and MCP workflow automation engine.",
    )
    parser.add_argument("--state-dir", default=None, help="Directory for state.json and runs.db")
    parser.add_argument(
        "--state-file", default=None, help="Explicit path to state.json"
    )
    parser.add_argument("--env-file", default=None, help="Path to .env file")

    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="Check runtime, Arisu Lens, MCP servers, and channels")
    p_doc.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output")

    p_val = sub.add_parser("validate", help="Validate a .flow.yaml file without running it")
    p_val.add_argument("flow", help="Path to .flow.yaml")

    p_list = sub.add_parser("list", help="List .flow.yaml files in a directory")
    p_list.add_argument("flows_dir", nargs="?", default="examples", help="Directory to scan")

    p_run = sub.add_parser("run", help="Run a single .flow.yaml workflow")
    p_run.add_argument("flow", help="Path to .flow.yaml")
    p_run.add_argument(
        "--dry-run", action="store_true", help="Preview steps without sending or writing state"
    )
    p_run.add_argument(
        "--var", action="append", dest="vars", help="Override a flow var (KEY=VALUE)"
    )

    p_due = sub.add_parser(
        "run-due", help="Run due cron workflows in a directory (for GitHub Actions or cron)"
    )
    p_due.add_argument("flows_dir", help="Directory containing .flow.yaml files")
    p_due.add_argument(
        "--dry-run", action="store_true", help="Preview without mutating state or sending"
    )
    p_due.add_argument(
        "--force", action="store_true", help="Run all cron flows regardless of schedule"
    )
    p_due.add_argument("--lookback-minutes", type=int, default=60)

    p_disp = sub.add_parser(
        "dispatch", help="Send a one-off action (telegram, email, discord, ntfy, multi, http)"
    )
    p_disp.add_argument("channel", choices=sorted(CHANNEL_TO_CONNECTOR))
    p_disp.add_argument("--text", default="", help="Message body")
    p_disp.add_argument(
        "--subject", default="Arisu Flow Notification", help="Email or ntfy subject"
    )
    p_disp.add_argument("--to", default="", help="Override email recipient")
    p_disp.add_argument("--url", default="", help="Target URL for http channel")
    p_disp.add_argument("--method", default="GET", help="HTTP method for http channel")
    p_disp.add_argument("--json-body", default="", help="JSON payload string for http channel")
    p_disp.add_argument("--dry-run", action="store_true", help="Preview without sending")

    p_runs = sub.add_parser("runs", help="Show recent run history from the SQLite ledger")
    p_runs.add_argument("--limit", type=int, default=15)
    p_runs.add_argument("--flow-id", default=None)

    sub.add_parser("init", help="Interactive setup wizard for ~/.arisu-flow/.env")

    p_ui = sub.add_parser("ui", help="Start the local web UI on 127.0.0.1")
    p_ui.add_argument("--host", default="127.0.0.1", help="Loopback bind host (default: 127.0.0.1)")
    p_ui.add_argument("--port", type=int, default=8765, help="Local port (default: 8765)")
    p_ui.add_argument("--flows-dir", default=None, help="Directory of .flow.yaml files")
    p_ui.add_argument(
        "--no-open", action="store_true", help="Do not open a browser tab automatically"
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "doctor":
        report = run_doctor(state_dir=args.state_dir, dotenv_path=args.env_file)
        _print_json(report)
        return 0 if report["ok"] else 1

    if args.command == "init":
        from arisu_flow.wizard import run_interactive_init

        return run_interactive_init(env_path=args.env_file)

    if args.command == "ui":
        from arisu_flow.web_ui import serve_ui

        return serve_ui(
            host=args.host,
            port=args.port,
            state_dir=args.state_dir,
            env_path=args.env_file,
            flows_dir=args.flows_dir,
            open_browser=not args.no_open,
        )

    if args.command == "validate":
        res = validate_flow_file(args.flow)
        _print_json(res)
        return 0 if res["ok"] else 1

    engine = build_engine(
        state_dir=args.state_dir,
        state_file=args.state_file,
        dotenv_path=args.env_file,
    )

    if args.command == "list":
        items = discover_flows(args.flows_dir, ledger=engine.ledger)
        _print_json({"ok": True, "count": len(items), "flows": items})
        return 0

    if args.command == "runs":
        rows = engine.ledger.list_runs(limit=args.limit, flow_id=args.flow_id)
        _print_json({"ok": True, "count": len(rows), "runs": rows})
        return 0

    if args.command == "run":
        flow = load_flow(Path(args.flow))
        vars_override = _parse_kv_pairs(args.vars)
        res = asyncio.run(engine.run_flow(flow, dry_run=args.dry_run, vars_override=vars_override))
        _print_json(res)
        return 0 if res["ok"] else 1

    if args.command == "run-due":
        res = asyncio.run(
            run_due_flows(
                args.flows_dir,
                engine=engine,
                dry_run=args.dry_run,
                lookback_minutes=args.lookback_minutes,
                force=args.force,
            )
        )
        _print_json(res)
        return 0 if res["ok"] else 1

    if args.command == "dispatch":
        payload: dict[str, Any] = {}
        if args.channel == "http":
            payload["url"] = args.url
            payload["method"] = args.method
            if args.json_body:
                payload["json"] = json.loads(args.json_body)
            elif args.text:
                payload["body"] = args.text
        else:
            payload["text"] = args.text
            if args.subject:
                payload["subject"] = args.subject
                payload["title"] = args.subject
            if args.to:
                payload["to"] = args.to
        res = asyncio.run(
            dispatch_one_off(args.channel, payload, dry_run=args.dry_run, engine=engine)
        )
        _print_json(res)
        return 0 if res.get("ok") else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
