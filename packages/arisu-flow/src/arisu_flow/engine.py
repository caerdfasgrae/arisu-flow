"""Async workflow runner + pure-Python 5-field cron due matcher."""

from __future__ import annotations

import asyncio
import datetime
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from arisu_flow.connectors.base import ConnectorContext, ConnectorRegistry
from arisu_flow.schema import FlowSpec, validate_cron_fields
from arisu_flow.secrets import SecretStore
from arisu_flow.state import JsonKVStore, SqliteRunLedger, utc_now_iso
from arisu_flow.template import evaluate_when, render_value

UTC = datetime.UTC

# Fallback fixed-offset zones so Windows Python without `tzdata` still works deterministically
_FALLBACK_TZ_OFFSETS_H: dict[str, float] = {
    "UTC": 0.0,
    "Etc/UTC": 0.0,
    "Asia/Jakarta": 7.0,
    "Asia/Bangkok": 7.0,
    "Asia/Singapore": 8.0,
    "Asia/Makassar": 8.0,
    "Asia/Tokyo": 9.0,
    "Asia/Jayapura": 9.0,
    "Asia/Seoul": 9.0,
    "Asia/Kolkata": 5.5,
}


def resolve_timezone(tz_name: str) -> datetime.tzinfo:
    name = (tz_name or "UTC").strip()
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        if name in _FALLBACK_TZ_OFFSETS_H:
            return datetime.timezone(datetime.timedelta(hours=_FALLBACK_TZ_OFFSETS_H[name]))
        return UTC


def _expand_cron_field(field_str: str, lo: int, hi: int) -> set[int]:
    values: set[int] = set()
    for token in field_str.split(","):
        token = token.strip()
        step = 1
        if "/" in token:
            base, step_s = token.split("/", 1)
            step = int(step_s)
        else:
            base = token
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            s_str, e_str = base.split("-", 1)
            start, end = int(s_str), int(e_str)
        else:
            v = int(base)
            values.add(v)
            continue
        values.update(range(start, end + 1, step))
    return values


def cron_matches(schedule: str, dt: datetime.datetime) -> bool:
    """Return True if `dt` (truncated to minute) matches 5-field cron `schedule`."""
    validate_cron_fields(schedule)
    f_min, f_hour, f_dom, f_mon, f_dow = schedule.strip().split()
    mins = _expand_cron_field(f_min, 0, 59)
    hours = _expand_cron_field(f_hour, 0, 23)
    doms = _expand_cron_field(f_dom, 1, 31)
    mons = _expand_cron_field(f_mon, 1, 12)
    dows_raw = _expand_cron_field(f_dow, 0, 7)
    # Normalize Sunday=7 -> 0 (cron convention: 0=Sunday, 1=Monday..6=Saturday)
    dows = {0 if d == 7 else d for d in dows_raw}
    cron_dow = (dt.weekday() + 1) % 7

    return (
        dt.minute in mins
        and dt.hour in hours
        and dt.day in doms
        and dt.month in mons
        and cron_dow in dows
    )


def is_cron_due(
    schedule: str,
    *,
    now_utc: datetime.datetime | None = None,
    last_run_iso: str | None = None,
    timezone_name: str = "Asia/Jakarta",
    lookback_minutes: int = 60,
) -> bool:
    """Return True if at least one matching cron tick occurred since `last_run_iso` (within window).

    Designed for stateless GitHub Actions `run-due` invocations where runner wake-up
    can jitter by several minutes.
    """
    tz = resolve_timezone(timezone_name)
    now = (now_utc or datetime.datetime.now(UTC)).astimezone(tz).replace(second=0, microsecond=0)

    floor = now - datetime.timedelta(minutes=max(1, lookback_minutes))
    if last_run_iso:
        try:
            last_dt = datetime.datetime.fromisoformat(last_run_iso.replace("Z", "+00:00"))
            last_local = last_dt.astimezone(tz).replace(second=0, microsecond=0)
            if last_local >= now:
                return False
            floor = max(floor, last_local + datetime.timedelta(minutes=1))
        except Exception:
            pass

    cursor = now
    while cursor >= floor:
        if cron_matches(schedule, cursor):
            return True
        cursor -= datetime.timedelta(minutes=1)
    return False


class FlowEngine:
    """Executes validated `FlowSpec` definitions deterministically with redaction & state."""

    def __init__(
        self,
        *,
        registry: ConnectorRegistry,
        kv_store: JsonKVStore | None = None,
        ledger: SqliteRunLedger | None = None,
        secrets: SecretStore | None = None,
        state_dir: Path | str = ".arisu-flow",
    ) -> None:
        base_dir = Path(state_dir)
        self.registry = registry
        self.kv_store = kv_store or JsonKVStore(base_dir / "state.json")
        self.ledger = ledger or SqliteRunLedger(base_dir / "runs.db")
        self.secrets = secrets or SecretStore()

    async def run_flow(
        self,
        flow: FlowSpec,
        *,
        dry_run: bool = False,
        vars_override: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        run_id = uuid.uuid4().hex[:12]
        started_at = utc_now_iso()
        t_run_start = time.perf_counter()

        self.ledger.start_run(
            run_id=run_id,
            flow_id=flow.id,
            flow_name=flow.name,
            dry_run=dry_run,
            started_at=started_at,
        )

        merged_vars = dict(flow.vars)
        if vars_override:
            merged_vars.update(vars_override)

        steps_ctx: dict[str, dict[str, Any]] = {}
        base_ctx: dict[str, Any] = {
            "vars": merged_vars,
            "env": self.secrets.env_map(),
            "secrets": self.secrets.secret_proxy(),
            "run": {"id": run_id, "started_at": started_at, "dry_run": dry_run},
            "steps": steps_ctx,
        }
        # Allow vars themselves to reference env/secrets safely
        base_ctx["vars"] = render_value(merged_vars, base_ctx)

        step_results: list[dict[str, Any]] = []
        final_status = "success"
        stopped_reason: str | None = None

        conn_ctx = ConnectorContext(
            kv_store=self.kv_store,
            secrets=self.secrets,
            dry_run=dry_run,
            run_id=run_id,
            flow_id=flow.id,
        )

        for step in flow.steps:
            t_step_start = time.perf_counter()
            try:
                should_run = evaluate_when(step.when, base_ctx)
            except Exception as exc:
                err_msg = f"Invalid `when` expression: {exc}"
                dur_ms = int((time.perf_counter() - t_step_start) * 1000)
                self.ledger.record_step(
                    run_id=run_id,
                    step_id=step.id,
                    uses=step.uses,
                    status="failed",
                    attempt=1,
                    duration_ms=dur_ms,
                    error=err_msg,
                    redactor=self.secrets.redactor,
                )
                step_results.append(
                    {"step_id": step.id, "uses": step.uses, "status": "failed", "error": err_msg}
                )
                final_status = "failed"
                break

            if not should_run:
                dur_ms = int((time.perf_counter() - t_step_start) * 1000)
                steps_ctx[step.id] = {"status": "skipped", "output": {}}
                self.ledger.record_step(
                    run_id=run_id,
                    step_id=step.id,
                    uses=step.uses,
                    status="skipped",
                    attempt=0,
                    duration_ms=dur_ms,
                    output={"reason": "when_false"},
                    redactor=self.secrets.redactor,
                )
                step_results.append({"step_id": step.id, "uses": step.uses, "status": "skipped"})
                continue

            try:
                resolved_params = render_value(step.with_, base_ctx)
            except Exception as exc:
                err_msg = f"Template error in step {step.id!r}: {exc}"
                dur_ms = int((time.perf_counter() - t_step_start) * 1000)
                self.ledger.record_step(
                    run_id=run_id,
                    step_id=step.id,
                    uses=step.uses,
                    status="failed",
                    attempt=1,
                    duration_ms=dur_ms,
                    error=err_msg,
                    redactor=self.secrets.redactor,
                )
                step_results.append(
                    {"step_id": step.id, "uses": step.uses, "status": "failed", "error": err_msg}
                )
                if step.on_error == "continue":
                    steps_ctx[step.id] = {"status": "failed", "output": {}, "error": err_msg}
                    continue
                final_status = "failed"
                break

            output: dict[str, Any] | None = None
            last_error: str | None = None
            attempts_used = 0

            for attempt in range(1, step.retry.max_attempts + 1):
                attempts_used = attempt
                try:
                    raw_out = await asyncio.wait_for(
                        self.registry.invoke(step.uses, resolved_params, conn_ctx),
                        timeout=step.timeout_s,
                    )
                    output = raw_out if isinstance(raw_out, dict) else {"value": raw_out}
                    last_error = None
                    break
                except Exception as exc:
                    last_error = f"{type(exc).__name__}: {exc}"
                    if attempt < step.retry.max_attempts:
                        await asyncio.sleep(step.retry.backoff_s * attempt)

            dur_ms = int((time.perf_counter() - t_step_start) * 1000)

            if last_error is not None:
                steps_ctx[step.id] = {"status": "failed", "output": {}, "error": last_error}
                self.ledger.record_step(
                    run_id=run_id,
                    step_id=step.id,
                    uses=step.uses,
                    status="failed",
                    attempt=attempts_used,
                    duration_ms=dur_ms,
                    error=last_error,
                    redactor=self.secrets.redactor,
                )
                step_results.append(
                    {
                        "step_id": step.id,
                        "uses": step.uses,
                        "status": "failed",
                        "attempt": attempts_used,
                        "duration_ms": dur_ms,
                        "error": self.secrets.redactor.redact_str(last_error),
                    }
                )
                if step.on_error == "continue":
                    continue
                final_status = "failed"
                break

            assert output is not None
            steps_ctx[step.id] = {"status": "success", "output": output}
            self.ledger.record_step(
                run_id=run_id,
                step_id=step.id,
                uses=step.uses,
                status="success",
                attempt=attempts_used,
                duration_ms=dur_ms,
                output=output,
                redactor=self.secrets.redactor,
            )
            step_results.append(
                {
                    "step_id": step.id,
                    "uses": step.uses,
                    "status": "success",
                    "attempt": attempts_used,
                    "duration_ms": dur_ms,
                    "output": self.secrets.redactor.redact_value(output),
                }
            )

            if step.stop_if_unchanged and output.get("changed") is False:
                final_status = "skipped_unchanged"
                stopped_reason = f"Step {step.id!r} reported unchanged state"
                break

        finished_at = utc_now_iso()
        total_ms = int((time.perf_counter() - t_run_start) * 1000)

        if not dry_run and final_status in ("success", "skipped_unchanged"):
            self.kv_store.set(f"__cron_last_run__:{flow.id}", finished_at)

        summary: dict[str, Any] = {
            "ok": final_status in ("success", "skipped_unchanged"),
            "run_id": run_id,
            "flow_id": flow.id,
            "flow_name": flow.name,
            "status": final_status,
            "dry_run": dry_run,
            "started_at": started_at,
            "finished_at": finished_at,
            "duration_ms": total_ms,
            "steps": step_results,
        }
        if stopped_reason:
            summary["stopped_reason"] = stopped_reason

        safe_summary = self.secrets.redactor.redact_value(summary)
        self.ledger.finish_run(
            run_id=run_id,
            status=final_status,
            finished_at=finished_at,
            duration_ms=total_ms,
            summary=safe_summary,
            redactor=self.secrets.redactor,
        )
        return safe_summary
