"""Hybrid persistence: Git-friendly JSON KV store + zero-dep SQLite run ledger."""

from __future__ import annotations

import datetime
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from arisu_flow.secrets import SecretRedactor

UTC = datetime.UTC


def utc_now_iso() -> str:
    return datetime.datetime.now(UTC).replace(microsecond=0).isoformat()


class JsonKVStore:
    """Atomic, Git-diffable JSON key-value store (ideal for GitHub Actions & dedup)."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def _load_all(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        return {}

    def _save_all(self, data: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=".arisu_state_", suffix=".tmp", dir=str(self.path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(payload)
            os.replace(tmp_name, self.path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    def get_entry(self, key: str) -> dict[str, Any] | None:
        return self._load_all().get(key)

    def get(self, key: str, default: Any = None) -> Any:
        entry = self.get_entry(key)
        if not isinstance(entry, dict):
            return default
        return entry.get("value", default)

    def set(self, key: str, value: Any) -> dict[str, Any]:
        data = self._load_all()
        entry = {"value": value, "updated_at": utc_now_iso()}
        data[key] = entry
        self._save_all(data)
        return entry

    def delete(self, key: str) -> bool:
        data = self._load_all()
        if key not in data:
            return False
        del data[key]
        self._save_all(data)
        return True

    def keys(self) -> list[str]:
        return sorted(self._load_all().keys())


class SqliteRunLedger:
    """Zero-dependency SQLite execution ledger with automatic secret redaction."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    flow_id TEXT NOT NULL,
                    flow_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    duration_ms INTEGER,
                    summary_json TEXT
                );

                CREATE TABLE IF NOT EXISTS step_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    step_id TEXT NOT NULL,
                    uses TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempt INTEGER NOT NULL DEFAULT 1,
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    output_json TEXT,
                    error TEXT,
                    FOREIGN KEY (run_id) REFERENCES runs(run_id)
                );

                CREATE INDEX IF NOT EXISTS idx_runs_flow_started
                    ON runs(flow_id, started_at DESC);
                CREATE INDEX IF NOT EXISTS idx_step_runs_run_id
                    ON step_runs(run_id);
                """
            )

    def start_run(
        self,
        *,
        run_id: str,
        flow_id: str,
        flow_name: str,
        dry_run: bool,
        started_at: str,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runs (run_id, flow_id, flow_name, status, dry_run, started_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (run_id, flow_id, flow_name, "running", 1 if dry_run else 0, started_at),
            )

    def record_step(
        self,
        *,
        run_id: str,
        step_id: str,
        uses: str,
        status: str,
        attempt: int,
        duration_ms: int,
        output: Any = None,
        error: str | None = None,
        redactor: SecretRedactor | None = None,
    ) -> None:
        safe_output = redactor.redact_value(output) if redactor else output
        safe_error = redactor.redact_str(error) if (redactor and error) else error
        out_json = json.dumps(safe_output, ensure_ascii=False) if safe_output is not None else None
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO step_runs
                    (run_id, step_id, uses, status, attempt, duration_ms, output_json, error)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (run_id, step_id, uses, status, attempt, duration_ms, out_json, safe_error),
            )

    def finish_run(
        self,
        *,
        run_id: str,
        status: str,
        finished_at: str,
        duration_ms: int,
        summary: dict[str, Any],
        redactor: SecretRedactor | None = None,
    ) -> None:
        safe_summary = redactor.redact_value(summary) if redactor else summary
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE runs
                SET status = ?, finished_at = ?, duration_ms = ?, summary_json = ?
                WHERE run_id = ?
                """,
                (
                    status,
                    finished_at,
                    duration_ms,
                    json.dumps(safe_summary, ensure_ascii=False),
                    run_id,
                ),
            )

    def list_runs(self, *, limit: int = 20, flow_id: str | None = None) -> list[dict[str, Any]]:
        eff_limit = max(1, min(int(limit), 100))
        with self._connect() as conn:
            if flow_id:
                rows = conn.execute(
                    """
                    SELECT run_id, flow_id, flow_name, status, dry_run,
                           started_at, finished_at, duration_ms
                    FROM runs
                    WHERE flow_id = ?
                    ORDER BY started_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (flow_id, eff_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT run_id, flow_id, flow_name, status, dry_run,
                           started_at, finished_at, duration_ms
                    FROM runs
                    ORDER BY started_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (eff_limit,),
                ).fetchall()
        return [
            {
                "run_id": r["run_id"],
                "flow_id": r["flow_id"],
                "flow_name": r["flow_name"],
                "status": r["status"],
                "dry_run": bool(r["dry_run"]),
                "started_at": r["started_at"],
                "finished_at": r["finished_at"],
                "duration_ms": r["duration_ms"],
            }
            for r in rows
        ]

    def get_run_steps(self, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT step_id, uses, status, attempt, duration_ms, output_json, error
                FROM step_runs
                WHERE run_id = ?
                ORDER BY id ASC
                """,
                (run_id,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            parsed_out = None
            if r["output_json"]:
                try:
                    parsed_out = json.loads(r["output_json"])
                except Exception:
                    parsed_out = r["output_json"]
            out.append(
                {
                    "step_id": r["step_id"],
                    "uses": r["uses"],
                    "status": r["status"],
                    "attempt": r["attempt"],
                    "duration_ms": r["duration_ms"],
                    "output": parsed_out,
                    "error": r["error"],
                }
            )
        return out

    def last_run_for_flow(self, flow_id: str) -> dict[str, Any] | None:
        runs = self.list_runs(limit=1, flow_id=flow_id)
        return runs[0] if runs else None
