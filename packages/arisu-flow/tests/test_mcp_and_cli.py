"""Tests for FastMCP tool contracts (`dry_run=True` default, redaction) and CLI subcommands."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from arisu_flow import cli, mcp_server

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RADAR_FLOW = PROJECT_ROOT / "examples" / "web_release_radar.flow.yaml"


def test_mcp_doctor_validate_list_and_dry_run_dispatch(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ARISU_FLOW_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:super_secret_mcp_token_xyz")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "555666")

    # Doctor reports boolean readiness only — NEVER prints raw token
    doc_raw = mcp_server.arisu_flow_doctor()
    assert "super_secret_mcp_token_xyz" not in doc_raw
    doc = json.loads(doc_raw)
    assert doc["ok"] is True
    assert doc["channels_configured"]["telegram"] is True

    # Validate bundled radar flow
    val = json.loads(mcp_server.arisu_flow_validate(str(RADAR_FLOW)))
    assert val["ok"] is True
    assert val["flow_id"] == "web-release-radar"

    # List bundled flows
    listed = json.loads(mcp_server.arisu_flow_list(str(PROJECT_ROOT / "examples")))
    assert listed["ok"] is True
    assert listed["count"] >= 1

    # Dispatch defaults to dry_run=True (safe preview, zero network calls)
    disp_raw = asyncio.run(
        mcp_server.arisu_flow_dispatch("telegram", {"text": "Hello from MCP test"})
    )
    assert "super_secret_mcp_token_xyz" not in disp_raw
    disp = json.loads(disp_raw)
    assert disp["ok"] is True
    assert disp["dry_run"] is True
    assert disp["configured"] is True


def test_cli_doctor_validate_and_dispatch_dry_run(tmp_path: Path, capsys) -> None:
    rc_doc = cli.main(["--state-dir", str(tmp_path), "doctor", "--json"])
    assert rc_doc == 0
    doc_out = json.loads(capsys.readouterr().out)
    assert doc_out["ok"] is True

    rc_val = cli.main(["--state-dir", str(tmp_path), "validate", str(RADAR_FLOW)])
    assert rc_val == 0
    val_out = json.loads(capsys.readouterr().out)
    assert val_out["ok"] is True

    rc_disp = cli.main(
        [
            "--state-dir",
            str(tmp_path),
            "dispatch",
            "email",
            "--subject",
            "CLI Preview",
            "--text",
            "Testing dry run email",
            "--dry-run",
        ]
    )
    assert rc_disp == 0
    disp_out = json.loads(capsys.readouterr().out)
    assert disp_out["ok"] is True
    assert disp_out["dry_run"] is True
