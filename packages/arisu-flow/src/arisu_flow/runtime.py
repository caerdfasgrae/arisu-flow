"""Shared Single-Source-of-Truth runtime helpers for CLI and FastMCP server."""

from __future__ import annotations

import datetime
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from arisu_flow import __version__
from arisu_flow.connectors import ConnectorContext, ConnectorRegistry, build_default_registry
from arisu_flow.connectors.lens import is_arisu_lens_available
from arisu_flow.connectors.mcp_bridge import discover_mcp_servers
from arisu_flow.engine import FlowEngine, is_cron_due
from arisu_flow.schema import (
    extract_referenced_env,
    extract_referenced_secrets,
    load_flow,
)
from arisu_flow.secrets import SecretStore
from arisu_flow.state import JsonKVStore, SqliteRunLedger

UTC = datetime.UTC

CHANNEL_TO_CONNECTOR: dict[str, str] = {
    "telegram": "notify.telegram",
    "email": "notify.email",
    "discord": "notify.discord",
    "ntfy": "notify.ntfy",
    "multi": "notify.multi",
    "http": "http.request",
}


def default_state_dir() -> Path:
    env_dir = (os.environ.get("ARISU_FLOW_STATE_DIR") or "").strip()
    if env_dir:
        return Path(env_dir)
    return Path.cwd() / ".arisu-flow"


def default_dotenv_path(base_dir: Path | None = None) -> Path | None:
    env_file = (os.environ.get("ARISU_FLOW_ENV_FILE") or "").strip()
    if env_file:
        return Path(env_file)
    candidates = [
        (base_dir or Path.cwd()) / ".env",
        Path.cwd() / ".env",
        Path.home() / ".arisu-flow" / ".env",
    ]
    for cand in candidates:
        if cand.exists() and cand.is_file():
            return cand
    return None


def build_engine(
    *,
    state_dir: Path | str | None = None,
    state_file: Path | str | None = None,
    db_file: Path | str | None = None,
    dotenv_path: Path | str | None = None,
    registry: ConnectorRegistry | None = None,
    secrets: SecretStore | None = None,
) -> FlowEngine:
    sdir = Path(state_dir) if state_dir else default_state_dir()
    kv = JsonKVStore(state_file or (sdir / "state.json"))
    ledger = SqliteRunLedger(db_file or (sdir / "runs.db"))
    sec = secrets or SecretStore(dotenv_path=dotenv_path or default_dotenv_path())
    reg = registry or build_default_registry()
    return FlowEngine(registry=reg, kv_store=kv, ledger=ledger, secrets=sec, state_dir=sdir)


def validate_flow_file(
    flow_path: Path | str,
    *,
    registry: ConnectorRegistry | None = None,
    secrets: SecretStore | None = None,
) -> dict[str, Any]:
    reg = registry or build_default_registry()
    sec = secrets or SecretStore(dotenv_path=default_dotenv_path())
    p = Path(flow_path)
    try:
        flow = load_flow(p)
    except Exception as exc:
        return {
            "ok": False,
            "path": str(p),
            "errors": [f"{type(exc).__name__}: {exc}"],
            "warnings": [],
        }

    errors: list[str] = []
    warnings: list[str] = []
    for step in flow.steps:
        if not reg.has(step.uses):
            errors.append(f"Step {step.id!r} uses unknown connector {step.uses!r}")
        if step.uses.startswith("arisu_lens.") and not is_arisu_lens_available():
            warnings.append(
                f"Step {step.id!r} requires optional `arisu-cua` package (not currently importable)"
            )

    ref_secrets = sorted(extract_referenced_secrets(flow))
    missing_secrets = [name for name in ref_secrets if not sec.has(name)]
    if missing_secrets:
        warnings.append(
            f"Referenced secrets not currently set in env/.env: {', '.join(missing_secrets)}"
        )

    ref_env = sorted(extract_referenced_env(flow))
    return {
        "ok": len(errors) == 0,
        "path": str(p),
        "flow_id": flow.id,
        "flow_name": flow.name,
        "trigger": flow.trigger.model_dump(),
        "step_count": len(flow.steps),
        "referenced_secrets": ref_secrets,
        "missing_secrets": missing_secrets,
        "referenced_env": ref_env,
        "errors": errors,
        "warnings": warnings,
    }


def discover_flows(
    flows_dir: Path | str,
    *,
    ledger: SqliteRunLedger | None = None,
) -> list[dict[str, Any]]:
    root = Path(flows_dir)
    if not root.exists():
        return []
    files = sorted(
        list(root.rglob("*.flow.yaml")) + list(root.rglob("*.flow.yml")),
        key=lambda item: item.as_posix(),
    )
    items: list[dict[str, Any]] = []
    for fpath in files:
        try:
            flow = load_flow(fpath)
            last_run = ledger.last_run_for_flow(flow.id) if ledger else None
            items.append(
                {
                    "ok": True,
                    "path": str(fpath),
                    "flow_id": flow.id,
                    "flow_name": flow.name,
                    "trigger": flow.trigger.model_dump(),
                    "step_count": len(flow.steps),
                    "last_run": last_run,
                }
            )
        except Exception as exc:
            items.append(
                {
                    "ok": False,
                    "path": str(fpath),
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
    return items


async def run_due_flows(
    flows_dir: Path | str,
    *,
    engine: FlowEngine,
    dry_run: bool = False,
    now_utc: datetime.datetime | None = None,
    lookback_minutes: int = 60,
    force: bool = False,
) -> dict[str, Any]:
    now = now_utc or datetime.datetime.now(UTC)
    root = Path(flows_dir)
    files = sorted(
        list(root.rglob("*.flow.yaml")) + list(root.rglob("*.flow.yml")),
        key=lambda item: item.as_posix(),
    )
    executed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for fpath in files:
        flow = load_flow(fpath)
        if flow.trigger.type != "cron" or not flow.trigger.schedule:
            skipped.append({"flow_id": flow.id, "path": str(fpath), "reason": "not_cron"})
            continue
        last_run_iso = engine.kv_store.get(f"__cron_last_run__:{flow.id}")
        due = force or is_cron_due(
            flow.trigger.schedule,
            now_utc=now,
            last_run_iso=last_run_iso,
            timezone_name=flow.trigger.timezone,
            lookback_minutes=lookback_minutes,
        )
        if not due:
            skipped.append(
                {
                    "flow_id": flow.id,
                    "path": str(fpath),
                    "reason": "not_due",
                    "last_run": last_run_iso,
                }
            )
            continue
        res = await engine.run_flow(flow, dry_run=dry_run)
        executed.append(res)

    return {
        "ok": all(r.get("ok", False) for r in executed),
        "dry_run": dry_run,
        "executed_count": len(executed),
        "skipped_count": len(skipped),
        "executed": executed,
        "skipped": skipped,
    }


async def dispatch_one_off(
    channel: str,
    payload: Mapping[str, Any],
    *,
    dry_run: bool = True,
    engine: FlowEngine | None = None,
) -> dict[str, Any]:
    norm = channel.strip().lower()
    connector_name = CHANNEL_TO_CONNECTOR.get(norm)
    if connector_name is None:
        raise ValueError(
            f"Unsupported channel {channel!r}. Allowed: {sorted(CHANNEL_TO_CONNECTOR)}"
        )
    eng = engine or build_engine()
    ctx = ConnectorContext(
        kv_store=eng.kv_store,
        secrets=eng.secrets,
        dry_run=dry_run,
        run_id="dispatch",
        flow_id=f"dispatch:{norm}",
    )
    raw = await eng.registry.invoke(connector_name, dict(payload), ctx)
    return eng.secrets.redactor.redact_value(raw)


def run_doctor(
    *,
    state_dir: Path | str | None = None,
    dotenv_path: Path | str | None = None,
    secrets: SecretStore | None = None,
) -> dict[str, Any]:
    """Environment & channel readiness report (booleans only, zero secret values)."""
    sdir = Path(state_dir) if state_dir else default_state_dir()
    sec = secrets or SecretStore(dotenv_path=dotenv_path or default_dotenv_path())
    reg = build_default_registry()

    writable = False
    try:
        sdir.mkdir(parents=True, exist_ok=True)
        probe = sdir / ".doctor_write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        writable = True
    except Exception:
        writable = False

    channels = {
        "telegram": sec.has("TELEGRAM_BOT_TOKEN") and sec.has("TELEGRAM_CHAT_ID"),
        "email_smtp": sec.has("SMTP_USER") and sec.has("SMTP_PASSWORD"),
        "discord": sec.has("DISCORD_WEBHOOK_URL"),
        "ntfy": sec.has("NTFY_TOPIC"),
        "llm_byok": (
            sec.has("GEMINI_API_KEY")
            or sec.has("LLM_API_KEY")
            or sec.has("OPENAI_API_KEY")
            or sec.has("LLM_BASE_URL")
        ),
    }

    return {
        "ok": writable,
        "version": __version__,
        "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "state_dir": str(sdir),
        "state_dir_writable": writable,
        "arisu_lens_available": is_arisu_lens_available(),
        "mcp_servers_discovered": sorted(discover_mcp_servers().keys()),
        "connectors_registered": len(reg.list_connectors()),
        "channels_configured": channels,
    }
