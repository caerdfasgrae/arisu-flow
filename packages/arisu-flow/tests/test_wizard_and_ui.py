"""Tests for atomic env manager, CLI init wizard, and localhost-only Starlette Web UI."""

from __future__ import annotations

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from arisu_flow.env_manager import (
    apply_env_update,
    get_channel_config_status,
    preview_env_update,
)
from arisu_flow.secrets import REDACTED
from arisu_flow.web_ui import create_ui_app, serve_ui
from arisu_flow.wizard import run_interactive_init

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RADAR_FLOW = PROJECT_ROOT / "examples" / "web_release_radar.flow.yaml"


def test_env_manager_preserves_unrelated_lines_and_masks_secrets(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("# User comment\nCUSTOM_FLAG=keep_me\n", encoding="utf-8")

    fake_tok = "123456789" + ":" + "secret_wizard_token_value_12345"
    preview = preview_env_update(
        env_file,
        {"TELEGRAM_BOT_TOKEN": fake_tok, "TELEGRAM_CHAT_ID": "777888"},
    )
    assert preview["ok"] is True
    assert preview["change_count"] == 2
    by_key = {c["key"]: c for c in preview["changes"]}
    assert by_key["TELEGRAM_BOT_TOKEN"]["preview_value"] == REDACTED
    assert by_key["TELEGRAM_CHAT_ID"]["preview_value"] == "777888"

    saved = apply_env_update(
        env_file,
        {"TELEGRAM_BOT_TOKEN": fake_tok, "TELEGRAM_CHAT_ID": "777888"},
    )
    assert saved["ok"] is True
    raw_text = env_file.read_text(encoding="utf-8")
    assert "# User comment" in raw_text
    assert "CUSTOM_FLAG=keep_me" in raw_text
    assert "TELEGRAM_CHAT_ID=777888" in raw_text

    # Status never returns raw secret value
    status = get_channel_config_status(env_file, env={})
    assert status["channels"]["telegram"]["configured"] is True
    tg_fields = {f["key"]: f for f in status["channels"]["telegram"]["fields"]}
    assert tg_fields["TELEGRAM_BOT_TOKEN"]["is_set"] is True
    assert tg_fields["TELEGRAM_BOT_TOKEN"]["value"] == ""
    assert tg_fields["TELEGRAM_CHAT_ID"]["value"] == "777888"


def test_cli_wizard_respects_user_cancel_and_confirm(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    # Cancel flow: configure telegram, skip email/discord/ntfy/llm, then say "n" at final confirm
    answers = iter(["y", "112233", "n", "n", "n", "n", "n"])
    secrets = iter(["123456789" + ":" + "cancelled_tok_9999"])
    rc_cancel = run_interactive_init(
        env_path=env_file,
        input_fn=lambda _p: next(answers),
        secret_fn=lambda _p: next(secrets),
        print_fn=lambda _m: None,
    )
    assert rc_cancel == 0
    assert not env_file.exists()

    # Confirm flow: skip telegram/email/discord, configure ntfy, skip llm, confirm "y"
    answers_ok = iter(["n", "n", "n", "y", "my-arisu-topic", "", "n", "y"])
    rc_ok = run_interactive_init(
        env_path=env_file,
        input_fn=lambda _p: next(answers_ok),
        secret_fn=lambda _p: "",
        print_fn=lambda _m: None,
    )
    assert rc_ok == 0
    assert env_file.exists()
    assert "NTFY_TOPIC=my-arisu-topic" in env_file.read_text(encoding="utf-8")


def test_web_ui_security_token_redaction_and_endpoints(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    app, token = create_ui_app(
        state_dir=tmp_path / "state",
        env_path=env_file,
        flows_dir=PROJECT_ROOT / "examples",
    )
    client = TestClient(app)

    # 1. HTML page serves cleanly in English with Arisu Blue minimal UI & tooltip hooks
    resp_html = client.get("/")
    assert resp_html.status_code == 200
    html_text = resp_html.text
    assert '<html lang="en"' in html_text
    assert token in html_text
    assert "—" not in html_text
    assert "user-scalable=no" not in html_text
    assert 'class="info-btn"' in html_text
    assert 'id="tooltip-popover"' in html_text
    assert "Siap Dipakai" not in html_text
    assert "Pratinjau" not in html_text

    # 2. Mutating POST without token is rejected with 403
    denied = client.post("/api/env/preview", json={"updates": {"NTFY_TOPIC": "demo"}})
    assert denied.status_code == 403

    # 3. Preview + Save with valid token works & masks secret
    headers = {"X-Arisu-Token": token}
    secret_pw = "app_pass_secret_123456"
    prev = client.post(
        "/api/env/preview",
        headers=headers,
        json={"updates": {"SMTP_USER": "demo@example.com", "SMTP_PASSWORD": secret_pw}},
    )
    assert prev.status_code == 200
    assert secret_pw not in prev.text
    assert REDACTED in prev.text

    save = client.post(
        "/api/env/save",
        headers=headers,
        json={"updates": {"SMTP_USER": "demo@example.com", "SMTP_PASSWORD": secret_pw}},
    )
    assert save.status_code == 200
    assert secret_pw not in save.text

    # 4. Overview never leaks raw secret
    ov = client.get("/api/overview")
    assert ov.status_code == 200
    assert secret_pw not in ov.text
    assert ov.json()["config"]["channels"]["email"]["configured"] is True

    # 5. Validate flow + Dry-run dispatch via Web API
    val = client.post(
        "/api/flows/validate",
        headers=headers,
        json={"flow_path": str(RADAR_FLOW)},
    )
    assert val.status_code == 200
    assert val.json()["ok"] is True

    disp = client.post(
        "/api/dispatch",
        headers=headers,
        json={"channel": "email", "dry_run": True, "payload": {"subject": "Hi", "text": "Test"}},
    )
    assert disp.status_code == 200
    assert disp.json()["ok"] is True
    assert disp.json()["dry_run"] is True
    assert secret_pw not in disp.text


def test_serve_ui_refuses_non_loopback_host() -> None:
    with pytest.raises(ValueError, match="non-loopback"):
        serve_ui(host="0.0.0.0", port=8765, open_browser=False)
