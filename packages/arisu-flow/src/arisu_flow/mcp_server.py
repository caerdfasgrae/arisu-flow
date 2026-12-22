"""FastMCP stdio server for Arisu Flow (6 focused tools, safe dry_run defaults)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from arisu_flow.runtime import (
    build_engine,
    discover_flows,
    dispatch_one_off,
    run_doctor,
    validate_flow_file,
)
from arisu_flow.schema import load_flow

mcp = FastMCP("arisu-flow")


def _default_flows_dir() -> str:
    env_dir = (os.environ.get("ARISU_FLOW_DIR") or "").strip()
    if env_dir:
        return env_dir
    pkg_examples = Path(__file__).resolve().parents[2] / "examples"
    if pkg_examples.exists():
        return str(pkg_examples)
    return str(Path.cwd())


def _to_json(data: Any) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False)


@mcp.tool()
def arisu_flow_list(flows_dir: str | None = None) -> str:
    """List available `.flow.yaml` workflows, their triggers, and latest execution status."""
    eng = build_engine()
    target = flows_dir or _default_flows_dir()
    items = discover_flows(target, ledger=eng.ledger)
    return _to_json({"ok": True, "flows_dir": target, "count": len(items), "flows": items})


@mcp.tool()
def arisu_flow_validate(flow_path: str) -> str:
    """Validate a `.flow.yaml` file (schema, step refs, connectors, and required secrets)."""
    return _to_json(validate_flow_file(flow_path))


@mcp.tool()
async def arisu_flow_run(
    flow_path: str,
    dry_run: bool = True,
    vars_override: dict[str, Any] | None = None,
    state_file: str | None = None,
) -> str:
    """Execute a `.flow.yaml` workflow (defaults to `dry_run=True` for safe preview)."""
    eng = build_engine(state_file=state_file)
    try:
        flow = load_flow(flow_path)
        res = await eng.run_flow(flow, dry_run=dry_run, vars_override=vars_override)
        return _to_json(res)
    except Exception as exc:
        safe_err = eng.secrets.redactor.redact_str(f"{type(exc).__name__}: {exc}")
        return _to_json({"ok": False, "error": safe_err, "flow_path": flow_path})


@mcp.tool()
async def arisu_flow_dispatch(
    channel: str,
    payload: dict[str, Any],
    dry_run: bool = True,
) -> str:
    """Send an instant action via `telegram`, `email`, `discord`, `ntfy`, `multi`, or `http`.

    Defaults to `dry_run=True` so the agent previews the payload safely before sending live.
    """
    eng = build_engine()
    try:
        res = await dispatch_one_off(channel, payload, dry_run=dry_run, engine=eng)
        return _to_json(res)
    except Exception as exc:
        safe_err = eng.secrets.redactor.redact_str(f"{type(exc).__name__}: {exc}")
        return _to_json({"ok": False, "channel": channel, "error": safe_err})


@mcp.tool()
def arisu_flow_runs(limit: int = 10, flow_id: str | None = None, run_id: str | None = None) -> str:
    """Inspect recent workflow runs (and optional per-step traces when `run_id` is supplied)."""
    eng = build_engine()
    if run_id:
        steps = eng.ledger.get_run_steps(run_id)
        return _to_json({"ok": True, "run_id": run_id, "step_count": len(steps), "steps": steps})
    runs = eng.ledger.list_runs(limit=limit, flow_id=flow_id)
    return _to_json({"ok": True, "count": len(runs), "runs": runs})


@mcp.tool()
def arisu_flow_doctor() -> str:
    """Check runtime health, Arisu Lens availability, and channel configuration booleans."""
    return _to_json(run_doctor())


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
