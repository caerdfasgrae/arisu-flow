"""End-to-end tests for FlowEngine + flagship `web_release_radar.flow.yaml`."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from arisu_flow.connectors import build_default_registry
from arisu_flow.connectors import lens as lens_mod
from arisu_flow.connectors import notify as notify_mod
from arisu_flow.engine import FlowEngine
from arisu_flow.schema import load_flow
from arisu_flow.secrets import SecretStore
from arisu_flow.state import JsonKVStore, SqliteRunLedger

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RADAR_FLOW_PATH = PROJECT_ROOT / "examples" / "web_release_radar.flow.yaml"


def test_radar_flow_e2e_dedup_dry_run_and_change_detection(tmp_path: Path, monkeypatch) -> None:
    page_state = {
        "hash": "sha256_release_v1",
        "title": "uv v0.9.0",
        "markdown": "Added blazing fast workspace features.",
    }
    telegram_sent: list[str] = []

    class FakeLens:
        @staticmethod
        def scrape_url(url: str, **_kwargs) -> dict[str, Any]:
            return {
                "ok": True,
                "engine": "arisu_lens",
                "credits_used": 0,
                "url": url,
                "title": page_state["title"],
                "markdown": page_state["markdown"],
                "outline": [page_state["title"], "Install"],
                "content_hash": page_state["hash"],
            }

    def fake_tg_post(url: str, payload: dict[str, Any], timeout_s: float = 20.0):
        telegram_sent.append(payload["text"])
        return 200, '{"ok": true}'

    monkeypatch.setattr(lens_mod, "_import_lens_engine", lambda: FakeLens)
    monkeypatch.setattr(notify_mod, "_http_post_json", fake_tg_post)

    flow = load_flow(RADAR_FLOW_PATH)
    engine = FlowEngine(
        registry=build_default_registry(),
        kv_store=JsonKVStore(tmp_path / "state.json"),
        ledger=SqliteRunLedger(tmp_path / "runs.db"),
        secrets=SecretStore(
            env={
                "TELEGRAM_BOT_TOKEN": "123456789:radar_test_secret_token",
                "TELEGRAM_CHAT_ID": "111222",
            }
        ),
        state_dir=tmp_path,
    )

    # 1. Dry-run previews cleanly without sending or mutating state.json
    dry = asyncio.run(engine.run_flow(flow, dry_run=True))
    assert dry["ok"] is True
    assert dry["status"] == "success"
    assert telegram_sent == []
    assert engine.kv_store.get("radar:astral-uv-releases") is None

    # 2. First live run detects new content, commits hash, and sends Telegram
    run1 = asyncio.run(engine.run_flow(flow, dry_run=False))
    assert run1["ok"] is True
    assert run1["status"] == "success"
    assert len(telegram_sent) == 1
    assert "uv v0.9.0" in telegram_sent[0]
    assert engine.kv_store.get("radar:astral-uv-releases") == "sha256_release_v1"

    # 3. Second live run with identical content exits early -> zero duplicate alert!
    run2 = asyncio.run(engine.run_flow(flow, dry_run=False))
    assert run2["ok"] is True
    assert run2["status"] == "skipped_unchanged"
    assert len(telegram_sent) == 1

    # 4. Page updates -> sends fresh alert!
    page_state["hash"] = "sha256_release_v2"
    page_state["title"] = "uv v0.10.0"
    run3 = asyncio.run(engine.run_flow(flow, dry_run=False))
    assert run3["ok"] is True
    assert run3["status"] == "success"
    assert len(telegram_sent) == 2
    assert "uv v0.10.0" in telegram_sent[1]

    # Ledger recorded all 4 runs
    history = engine.ledger.list_runs(limit=10)
    assert len(history) == 4
