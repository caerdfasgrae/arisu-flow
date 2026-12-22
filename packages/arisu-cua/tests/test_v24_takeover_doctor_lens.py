"""Tests for v2.4: Physical Keyboard Takeover, Modifier Release, Doctor CLI & Arisu Lens v2."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from arisu_cua import doctor
from arisu_cua.browser import lens_engine
from arisu_cua.safety import killswitch


def test_physical_keyboard_takeover_ignores_injected_and_pauses_on_physical(monkeypatch) -> None:
    killswitch.reset_abort()
    killswitch.set_paused(False)
    released = {"count": 0}

    def _fake_release() -> int:
        released["count"] += 1
        return 1

    monkeypatch.setattr(killswitch, "release_all_modifier_keys", _fake_release)

    events: list[int] = []
    mon = killswitch.PhysicalKeyboardTakeoverMonitor(on_trigger=events.append)

    # 1) Unarmed physical keypress must NOT trigger takeover
    assert mon.handle_key_event(0x41, flags=0x00, is_keydown=True) is False
    assert not killswitch.PAUSED_EVENT.is_set()

    # 2) Armed injected SendInput keypress (LLKHF_INJECTED = 0x10) must be ignored
    with mon.armed():
        assert mon.handle_key_event(0x41, flags=killswitch.LLKHF_INJECTED, is_keydown=True) is False
        assert not killswitch.PAUSED_EVENT.is_set()

        # 3) Escape key is left to DoubleEscInterruptMonitor
        assert mon.handle_key_event(killswitch.VK_ESCAPE, flags=0x00, is_keydown=True) is False
        assert not killswitch.PAUSED_EVENT.is_set()

        # 4) Physical human keypress while armed pauses, releases modifiers, & raises contention
        assert mon.handle_key_event(0x41, flags=0x00, is_keydown=True) is True
        assert events == [0x41]
        assert killswitch.PAUSED_EVENT.is_set()
        assert released["count"] >= 1
        with pytest.raises(killswitch.UserKeyboardContentionError) as exc_info:
            killswitch.check_ready()
        assert exc_info.value.code == "USER_KEYBOARD_CONTENTION_YIELD"

    # Cleanup for downstream tests
    killswitch.set_paused(False)
    killswitch.reset_abort()


def test_trigger_abort_releases_modifiers(monkeypatch) -> None:
    killswitch.reset_abort()
    released = {"count": 0}
    monkeypatch.setattr(
        killswitch,
        "release_all_modifier_keys",
        lambda: released.__setitem__("count", released["count"] + 1) or 2,
    )
    killswitch.trigger_abort("test abort")
    assert killswitch.ABORT_EVENT.is_set()
    assert released["count"] == 1
    killswitch.reset_abort()


def test_doctor_reports_health_validates_policy_and_redacts_secrets(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "firecrawl_api_key": "fc-never-leak-me",
                "setup_preferences": {"agent": "antigravity", "firecrawl_mode": "lens"},
            }
        ),
        encoding="utf-8",
    )
    # Register a fake Claude MCP config
    (tmp_path / ".claude.json").write_text(
        json.dumps({"mcpServers": {"arisu-cua": {"command": "python"}}}),
        encoding="utf-8",
    )
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")

    report = doctor.run_doctor(
        home_dir=tmp_path,
        config_path=cfg_path,
        policy_path=policy_path,
        check_network=False,
    )
    assert report["ok"] is True
    assert report["version"] == "2.4.0"
    assert "fc-never-leak-me" not in json.dumps(report)

    mcp_chk = next(c for c in report["checks"] if c["name"] == "mcp_registrations")
    assert "claude" in mcp_chk["registered_harnesses"]

    # Corrupt policy.json must fail doctor check cleanly
    bad_policy = tmp_path / "bad_policy.json"
    bad_policy.write_text("{not valid json", encoding="utf-8")
    bad_report = doctor.run_doctor(
        home_dir=tmp_path,
        config_path=cfg_path,
        policy_path=bad_policy,
        check_network=False,
    )
    assert bad_report["ok"] is False
    assert "policy_json" in bad_report["failed_checks"]


def test_arisu_lens_v2_gfm_tables_headless_spa_and_captcha_flag(
    monkeypatch, tmp_path: Path
) -> None:
    # 1) GFM Table rendering
    table_html = (
        "<html><head><title>Pricing</title></head><body><main>"
        "<h1>Plans</h1>"
        "<table><thead><tr><th>Plan</th><th>Price</th></tr></thead>"
        "<tbody><tr><td>Local</td><td>$0</td></tr>"
        "<tr><td>Cloud</td><td>$19</td></tr></tbody></table>"
        "</main></body></html>"
    )
    parsed = lens_engine.html_to_markdown(table_html)
    assert "| Plan | Price |" in parsed["markdown"]
    assert "| --- | --- |" in parsed["markdown"]
    assert "| Local | $0 |" in parsed["markdown"]

    # 2) Silent Headless SPA Auto-Fallback
    spa_shell = (
        "<html><head><title>SPA App</title></head>"
        "<body><div id='root'></div><script src='/bundle.js'></script></body></html>"
    )
    spa_rendered = (
        "<html><head><title>Loaded SPA</title></head>"
        "<body><main><h1>Dynamic Dashboard</h1>"
        "<p>Rendered cleanly via silent headless Chrome without credits.</p></main></body></html>"
    )
    monkeypatch.setattr(lens_engine, "_http_get", lambda url, **_kw: (spa_shell, 200, url))
    monkeypatch.setattr(lens_engine, "_render_spa_headless_dom", lambda _u, **_kw: spa_rendered)

    res = lens_engine.scrape_url("https://spa.example.com/app", cache_dir=tmp_path)
    assert res["ok"] is True
    assert res["mode"] == "lens_headless_spa"
    assert res["credits_used"] == 0
    assert res["title"] == "Loaded SPA"
    assert "Dynamic Dashboard" in res["markdown"]

    # 3) Transparent CAPTCHA detection (never bypassed, not cached)
    captcha_html = (
        "<html><head><title>Just a moment...</title></head>"
        "<body><main><p>Please verify you are human to continue.</p></main></body></html>"
    )
    monkeypatch.setattr(lens_engine, "_http_get", lambda url, **_kw: (captcha_html, 200, url))
    monkeypatch.setattr(lens_engine, "_render_spa_headless_dom", lambda _u, **_kw: None)

    cap_res = lens_engine.scrape_url("https://gated.example.com/", cache_dir=tmp_path)
    assert cap_res["captcha_detected"] is True
    assert "warning" in cap_res
