"""Tests for notify (Telegram + Arisu HTML Email), HTTP, state, and Arisu Lens connectors."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from arisu_flow.connectors import ConnectorContext, build_default_registry
from arisu_flow.connectors import notify as notify_mod
from arisu_flow.connectors.notify import chunk_text, render_arisu_html_card
from arisu_flow.secrets import SecretStore
from arisu_flow.state import JsonKVStore


def _make_ctx(tmp_path: Path, env: dict[str, str], *, dry_run: bool = False) -> ConnectorContext:
    return ConnectorContext(
        kv_store=JsonKVStore(tmp_path / "state.json"),
        secrets=SecretStore(env=env),
        dry_run=dry_run,
        run_id="testrun",
        flow_id="testflow",
    )


def test_telegram_chunking_and_mocked_send(tmp_path: Path, monkeypatch) -> None:
    long_text = "\n".join([f"Line {i}: " + ("x" * 90) for i in range(60)])
    parts = chunk_text(long_text, limit=3900)
    assert len(parts) >= 2
    assert all(len(p) <= 3900 for p in parts)

    sent_calls: list[tuple[str, dict[str, Any]]] = []

    def fake_post(url: str, payload: dict[str, Any], timeout_s: float = 20.0):
        sent_calls.append((url, payload))
        return 200, '{"ok": true}'

    monkeypatch.setattr(notify_mod, "_http_post_json", fake_post)

    reg = build_default_registry()
    ctx = _make_ctx(
        tmp_path,
        {"TELEGRAM_BOT_TOKEN": "123456789:test_bot_token_abc", "TELEGRAM_CHAT_ID": "998877"},
        dry_run=False,
    )
    res = asyncio.run(reg.invoke("notify.telegram", {"text": long_text}, ctx))
    assert res["ok"] is True
    assert res["chunks_sent"] == len(parts)
    assert len(sent_calls) == len(parts)
    assert sent_calls[0][1]["chat_id"] == "998877"


def test_arisu_html_email_renderer_and_mocked_smtp(tmp_path: Path, monkeypatch) -> None:
    html_out = render_arisu_html_card(
        "[Release Radar] Update: uv v0.9",
        (
            "## uv v0.9\n- Source: https://github.com/astral-sh/uv/releases\n"
            "## Highlights\n- Faster sync"
        ),
        source_label="Release Radar",
    )
    assert "#1C3F7A" in html_out
    assert "Arisu AI" in html_out
    assert "https://github.com/astral-sh/uv/releases" in html_out

    captured: dict[str, Any] = {}

    class FakeSMTPSSL:
        def __init__(self, host: str, port: int, timeout: int = 25) -> None:
            captured["host"] = host
            captured["port"] = port

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def login(self, user: str, password: str) -> None:
            captured["user"] = user
            captured["password"] = password

        def send_message(self, msg) -> None:
            captured["subject"] = msg["Subject"]
            captured["to"] = msg["To"]
            captured["parts"] = len(list(msg.iter_parts()))

    monkeypatch.setattr(notify_mod.smtplib, "SMTP_SSL", FakeSMTPSSL)

    reg = build_default_registry()
    ctx = _make_ctx(
        tmp_path,
        {
            "SMTP_HOST": "smtp.gmail.com",
            "SMTP_PORT": "465",
            "SMTP_USER": "bot@example.com",
            "SMTP_PASSWORD": "abcd efgh ijkl mnop",
            "NOTIFY_EMAIL_TO": "user@example.com",
        },
    )
    res = asyncio.run(
        reg.invoke("notify.email", {"subject": "Test Radar", "text": "## Hello\n- Item 1"}, ctx)
    )
    assert res["ok"] is True
    assert captured["password"] == "abcdefghijklmnop"  # Gmail 16-char spaces stripped
    assert captured["parts"] == 2  # plain + HTML card
    assert captured["to"] == "user@example.com"


def test_http_request_dry_run_skips_mutating_network_call(tmp_path: Path) -> None:
    reg = build_default_registry()
    ctx = _make_ctx(tmp_path, {}, dry_run=True)
    res = asyncio.run(
        reg.invoke(
            "http.request",
            {
                "method": "POST",
                "url": "https://httpbin.org/post",
                "headers": {"Authorization": "Bearer super_secret_bearer_token"},
                "json": {"hello": "world"},
            },
            ctx,
        )
    )
    assert res["ok"] is True
    assert res["dry_run"] is True
    assert res["headers"]["Authorization"] == "***REDACTED***"


def test_format_radar_digest_deterministic(tmp_path: Path) -> None:
    reg = build_default_registry()
    ctx = _make_ctx(tmp_path, {}, dry_run=False)
    res = asyncio.run(
        reg.invoke(
            "format.radar_digest",
            {
                "label": "Release Radar",
                "title": "uv Releases",
                "url": "https://github.com/astral-sh/uv/releases",
                "outline": ["v0.9.0", "Breaking Changes"],
                "markdown": "# Heading\nFirst real paragraph with release notes.\nSecond line.",
            },
            ctx,
        )
    )
    assert res["ok"] is True
    assert res["subject"] == "[Release Radar] Update: uv Releases"
    assert "- v0.9.0" in res["text"]
    assert "First real paragraph with release notes." in res["text"]


def test_arisu_lens_scrape_many_and_map_match_real_engine_signatures(
    tmp_path: Path, monkeypatch
) -> None:
    """Regression test ensuring arisu-flow lens bridge matches real lens_engine signatures."""
    import importlib

    lens_mod = importlib.import_module("arisu_cua.browser.lens_engine")
    monkeypatch.setattr(
        lens_mod,
        "_http_get",
        lambda url, **_kw: ("<html><head><title>Doc</title></head><body>Hi</body></html>", 200, url),  # noqa: E501
    )
    monkeypatch.setattr(
        lens_mod,
        "_http_fetch",
        lambda url, **_kw: {
            "bytes": b"<html><head><title>Doc</title></head><body><main>Hello</main></body></html>",
            "charset": "utf-8",
            "status": 200,
            "final_url": url,
            "content_type": "text/html",
            "etag": "",
            "last_modified": "",
        },
    )

    reg = build_default_registry()
    ctx = _make_ctx(tmp_path, {}, dry_run=False)

    batch_res = asyncio.run(
        reg.invoke(
            "arisu_lens.scrape_many",
            {"urls": ["https://example.com/a", "https://example.com/b"], "max_chars": 1000},
            ctx,
        )
    )
    assert batch_res["ok"] is True
    assert batch_res["count"] == 2

    map_res = asyncio.run(
        reg.invoke(
            "arisu_lens.map",
            {"url": "https://example.com/", "search_filter": "example", "limit": 5},
            ctx,
        )
    )
    assert map_res["ok"] is True
