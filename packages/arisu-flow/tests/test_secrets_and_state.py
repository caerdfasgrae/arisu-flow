"""Tests for secret redaction, `.env` precedence, hybrid JSON/SQLite state, and cron math."""

from __future__ import annotations

import datetime
from pathlib import Path

from arisu_flow.engine import UTC, cron_matches, is_cron_due
from arisu_flow.secrets import REDACTED, SecretStore
from arisu_flow.state import JsonKVStore, SqliteRunLedger


def test_secret_store_env_precedence_and_recursive_redaction(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        'TELEGRAM_BOT_TOKEN="999999999:dotenv_secret_token_value"\n'
        "SMTP_PASSWORD=dotenv_app_password_1234\n",
        encoding="utf-8",
    )
    os_env = {"TELEGRAM_BOT_TOKEN": "123456789:os_env_override_secret_value"}
    store = SecretStore(env=os_env, dotenv_path=dotenv)

    assert store.get("TELEGRAM_BOT_TOKEN") == "123456789:os_env_override_secret_value"
    assert store.get("SMTP_PASSWORD") == "dotenv_app_password_1234"

    leaky_payload = {
        "bot_token": "123456789:os_env_override_secret_value",
        "nested": [
            "Error calling https://api.telegram.org/bot123456789:os_env_override_secret_value/send",
            {"note": "pwd was dotenv_app_password_1234"},
        ],
    }
    scrubbed = store.redactor.redact_value(leaky_payload)
    assert scrubbed["bot_token"] == REDACTED
    assert "os_env_override_secret_value" not in scrubbed["nested"][0]
    assert "dotenv_app_password_1234" not in scrubbed["nested"][1]["note"]


def test_json_kv_store_atomic_roundtrip(tmp_path: Path) -> None:
    kv = JsonKVStore(tmp_path / "state.json")
    assert kv.get("radar:uv") is None
    kv.set("radar:uv", "hash_v1")
    assert kv.get("radar:uv") == "hash_v1"
    assert kv.keys() == ["radar:uv"]
    assert kv.delete("radar:uv") is True
    assert kv.get("radar:uv") is None


def test_sqlite_ledger_redacts_secrets_before_persist(tmp_path: Path) -> None:
    store = SecretStore(env={"API_TOKEN": "super_secret_token_98765"})
    ledger = SqliteRunLedger(tmp_path / "runs.db")
    ledger.start_run(
        run_id="run001",
        flow_id="demo",
        flow_name="Demo",
        dry_run=False,
        started_at="2026-12-22T01:00:00+00:00",
    )
    ledger.record_step(
        run_id="run001",
        step_id="notify",
        uses="notify.telegram",
        status="failed",
        attempt=1,
        duration_ms=42,
        output={"api_token": "super_secret_token_98765"},
        error="HTTP 401 with token super_secret_token_98765",
        redactor=store.redactor,
    )
    ledger.finish_run(
        run_id="run001",
        status="failed",
        finished_at="2026-12-22T01:00:01+00:00",
        duration_ms=42,
        summary={"msg": "leaked super_secret_token_98765"},
        redactor=store.redactor,
    )

    steps = ledger.get_run_steps("run001")
    assert len(steps) == 1
    assert steps[0]["output"]["api_token"] == REDACTED
    assert "super_secret_token_98765" not in (steps[0]["error"] or "")

    # Verify raw sqlite file text does not contain the secret
    raw_bytes = (tmp_path / "runs.db").read_bytes()
    assert b"super_secret_token_98765" not in raw_bytes


def test_sqlite_ledger_orders_same_second_runs_newest_first(tmp_path: Path) -> None:
    ledger = SqliteRunLedger(tmp_path / "runs.db")
    ts = "2026-12-23T02:00:00+00:00"
    for rid, st in (("run_first", "success"), ("run_second", "skipped_unchanged")):
        ledger.start_run(
            run_id=rid,
            flow_id="same-sec",
            flow_name="Same Sec",
            dry_run=False,
            started_at=ts,
        )
        ledger.finish_run(run_id=rid, status=st, finished_at=ts, duration_ms=1, summary={})

    rows = ledger.list_runs(limit=5, flow_id="same-sec")
    assert [r["run_id"] for r in rows] == ["run_second", "run_first"]
    last = ledger.last_run_for_flow("same-sec")
    assert last is not None and last["run_id"] == "run_second"


def test_cron_matcher_and_due_window() -> None:
    # 08:00 WIB == 01:00 UTC
    dt_wib_8am = datetime.datetime(
        2026, 12, 22, 8, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7))
    )
    assert cron_matches("0 8 * * *", dt_wib_8am) is True
    assert cron_matches("30 8 * * *", dt_wib_8am) is False

    # GitHub Actions wakes up 12 minutes late (01:12 UTC = 08:12 WIB) -> still due!
    now_late = datetime.datetime(2026, 12, 22, 1, 12, tzinfo=UTC)
    assert (
        is_cron_due("0 8 * * *", now_utc=now_late, last_run_iso=None, timezone_name="Asia/Jakarta")
        is True
    )

    # Already ran at 01:05 UTC (08:05 WIB) -> NOT due again today
    assert (
        is_cron_due(
            "0 8 * * *",
            now_utc=now_late,
            last_run_iso="2026-12-22T01:05:00+00:00",
            timezone_name="Asia/Jakarta",
        )
        is False
    )
