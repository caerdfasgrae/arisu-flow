"""Tests for v2.3: Firecrawl client, adaptive skill renderer, and interactive setup wizard."""

from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path

import pytest

from arisu_cua import cli_init, server
from arisu_cua.browser import firecrawl_client, lens_engine
from arisu_cua.skill_renderer import (
    SetupPreferences,
    render_antigravity_skill,
    render_universal_agent_guide,
)


class _FakeHttpResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def test_firecrawl_scrape_and_search_success(monkeypatch) -> None:
    calls: list[tuple[str, dict, dict]] = []

    def _fake_urlopen(req, timeout=20.0):
        headers = {k.lower(): v for k, v in req.header_items()}
        payload = json.loads(req.data.decode("utf-8"))
        calls.append((req.full_url, headers, payload))
        if req.full_url.endswith("/scrape"):
            body = {
                "success": True,
                "creditsUsed": 1,
                "data": {
                    "markdown": "# Hello Arisu\nClean content",
                    "metadata": {
                        "title": "Hello Page",
                        "sourceURL": "https://example.com/hello",
                        "statusCode": 200,
                    },
                },
            }
        else:
            body = {
                "success": True,
                "creditsUsed": 1,
                "data": {
                    "web": [
                        {
                            "url": "https://example.com/docs",
                            "title": "Example Docs",
                            "description": "Fast reference",
                        }
                    ]
                },
            }
        return _FakeHttpResp(json.dumps(body).encode("utf-8"))

    monkeypatch.setattr(firecrawl_client.urllib.request, "urlopen", _fake_urlopen)

    scraped = firecrawl_client.scrape_url("example.com/hello", api_key="fc-test-secret")
    assert scraped["ok"] is True
    assert scraped["mode"] == "firecrawl_scrape"
    assert scraped["title"] == "Hello Page"
    assert "Hello Arisu" in scraped["markdown"]
    assert calls[0][0].endswith("/v2/scrape")
    assert calls[0][1]["authorization"] == "Bearer fc-test-secret"
    assert calls[0][2]["url"] == "https://example.com/hello"

    searched = firecrawl_client.search_web("arisu mcp", api_key="fc-test-secret", limit=3)
    assert searched["ok"] is True
    assert searched["mode"] == "firecrawl_search"
    assert searched["count"] == 1
    assert searched["results"][0]["url"] == "https://example.com/docs"
    assert calls[1][0].endswith("/v2/search")
    assert calls[1][2]["limit"] == 3


def test_firecrawl_missing_key_and_http_error_redaction(monkeypatch) -> None:
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
    monkeypatch.setattr(firecrawl_client, "resolve_firecrawl_api_key", lambda: None)

    with pytest.raises(firecrawl_client.FirecrawlNotConfiguredError) as exc_info:
        firecrawl_client.scrape_url("https://example.com")
    assert exc_info.value.code == "FIRECRAWL_NOT_CONFIGURED"

    def _fail_urlopen(_req, timeout=20.0):
        raise urllib.error.HTTPError(
            url="https://api.firecrawl.dev/v2/scrape",
            code=401,
            msg="Unauthorized",
            hdrs={},  # type: ignore[arg-type]
            fp=io.BytesIO(b"Invalid token fc-super-secret-123"),
        )

    monkeypatch.setattr(firecrawl_client.urllib.request, "urlopen", _fail_urlopen)
    with pytest.raises(firecrawl_client.FirecrawlApiError) as api_exc:
        firecrawl_client.scrape_url("https://example.com", api_key="fc-super-secret-123")
    assert api_exc.value.code == "FIRECRAWL_HTTP_401"
    assert "fc-super-secret-123" not in api_exc.value.message
    assert "[REDACTED]" in api_exc.value.message


def test_arisu_lens_scrape_youtube_search_and_cache(monkeypatch, tmp_path: Path) -> None:
    sample_html = (
        "<html><head><title>Lens Test Page</title></head>"
        "<body><nav>Skip Nav Menu</nav><main><h1>Hello Lens</h1>"
        "<p>Fast local <a href='/docs'>documentation</a> with zero credits.</p>"
        "</main><footer>Skip Footer</footer></body></html>"
    )
    ddg_html = (
        '<div class="result"><a class="result__a" '
        'href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Flens">'
        'Arisu Lens Docs</a>'
        '<a class="result__snippet">Zero-credit local web extractor.</a></div>'
    )
    hits = {"get": 0}

    def _fake_http_get(url: str, *, timeout_s=15.0, headers=None):
        hits["get"] += 1
        if "duckduckgo.com" in url:
            return ddg_html, 200, url
        return sample_html, 200, url

    monkeypatch.setattr(lens_engine, "_http_get", _fake_http_get)

    res1 = lens_engine.scrape_url("example.com/test", cache_dir=tmp_path)
    assert res1["ok"] is True
    assert res1["engine"] == "arisu_lens"
    assert res1["credits_used"] == 0
    assert res1["cache_hit"] is False
    assert res1["title"] == "Lens Test Page"
    assert "# Hello Lens" in res1["markdown"]
    assert "[documentation](https://example.com/docs)" in res1["markdown"]
    assert "Skip Nav Menu" not in res1["markdown"]
    assert hits["get"] == 1

    # Second call hits local TTL cache without HTTP
    res2 = lens_engine.scrape_url("example.com/test", cache_dir=tmp_path)
    assert res2["cache_hit"] is True
    assert hits["get"] == 1

    # Zero-key search
    sres = lens_engine.search_web("arisu lens", cache_dir=tmp_path)
    assert sres["ok"] is True
    assert sres["credits_used"] == 0
    assert sres["count"] == 1
    assert sres["results"][0]["url"] == "https://example.com/lens"

    # YouTube ID extraction
    yt_url = "https://www.youtube.com/watch?v=H6ugqc5uy0k"
    assert lens_engine.extract_youtube_video_id(yt_url) == "H6ugqc5uy0k"
    assert lens_engine.extract_youtube_video_id("https://youtu.be/H6ugqc5uy0k") == "H6ugqc5uy0k"


def test_mcp_browser_action_scrape_enforces_denylist_and_fallback(monkeypatch) -> None:
    called = {"http": False}

    def _boom(*_a, **_kw):
        called["http"] = True
        raise AssertionError("HTTP should not be called for denylisted URL")

    monkeypatch.setattr(lens_engine, "scrape_url", _boom)
    monkeypatch.setattr(firecrawl_client, "scrape_url", _boom)

    # 1) Denylisted URL must be blocked BEFORE outbound HTTP
    res_denied = server.arisu_cu_browser_action(
        action="scrape", url="https://1password.com/vault"
    )
    payload_denied = json.loads(res_denied[0].text)
    assert payload_denied["ok"] is False
    assert payload_denied["code"] == "WINDOW_BLOCKED_BY_POLICY"
    assert called["http"] is False

    # 2) Default scrape uses Arisu Lens (0 credits)
    monkeypatch.setattr(
        lens_engine,
        "scrape_url",
        lambda *_a, **_kw: {
            "ok": True,
            "engine": "arisu_lens",
            "mode": "lens_http_markdown",
            "credits_used": 0,
            "url": "https://example.com/public",
            "title": "Public",
            "markdown": "# Public",
            "markdown_chars": 8,
            "truncated": False,
        },
    )
    res_lens = server.arisu_cu_browser_action(
        action="scrape", url="https://example.com/public"
    )
    payload_lens = json.loads(res_lens[0].text)
    assert payload_lens["ok"] is True
    assert payload_lens["engine"] == "arisu_lens"
    assert payload_lens["credits_used"] == 0

    # 3) Explicit opt-in value='firecrawl' with missing key returns structured fallback_hint
    def _not_configured(*_a, **_kw):
        raise firecrawl_client.FirecrawlNotConfiguredError()

    monkeypatch.setattr(firecrawl_client, "scrape_url", _not_configured)
    res_fallback = server.arisu_cu_browser_action(
        action="scrape", url="https://example.com/public", value="firecrawl"
    )
    payload_fb = json.loads(res_fallback[0].text)
    assert payload_fb["ok"] is False
    assert payload_fb["code"] == "FIRECRAWL_NOT_CONFIGURED"
    assert "fallback_hint" in payload_fb

    # 4) Default search uses Arisu Lens and filters denylisted results
    monkeypatch.setattr(
        lens_engine,
        "search_web",
        lambda *_a, **_kw: {
            "ok": True,
            "engine": "arisu_lens",
            "mode": "lens_search",
            "credits_used": 0,
            "query": "test",
            "results": [
                {"url": "https://example.com/ok", "title": "OK", "description": "Safe"},
                {"url": "https://bitwarden.com/vault", "title": "Vault", "description": "Secret"},
            ],
            "count": 2,
        },
    )
    res_search = server.arisu_cu_browser_action(action="search", text="test")
    payload_search = json.loads(res_search[0].text)
    assert payload_search["ok"] is True
    assert payload_search["engine"] == "arisu_lens"
    assert payload_search["count"] == 1
    assert payload_search["filtered_by_policy"] == 1
    assert payload_search["results"][0]["url"] == "https://example.com/ok"


def test_skill_renderer_variants_and_universal_guide() -> None:
    # Default: flash + windows-headless + lens (0 credits)
    sk_default = render_antigravity_skill(SetupPreferences())
    assert 'Model="flash"' in sk_default
    assert "Accuracy & User Confirmation First" in sk_default
    assert "Arisu Lens" in sk_default
    assert "Headless / Server Mode (`windows-headless`)" in sk_default

    # Explicit Gemini Helium (Medium) + windows-hud + off
    sk_helium = render_antigravity_skill(
        SetupPreferences(
            environment_mode="windows-hud",
            model_policy="helium-medium",
            firecrawl_mode="off",
        )
    )
    assert 'Model="Gemini Helium (Medium)"' in sk_helium
    assert "Mandatory Arisu 2D HUD Lifecycle" in sk_helium
    assert "Tier 1B" not in sk_helium

    # Universal guide must not leak Antigravity-only internals
    guide = render_universal_agent_guide(
        SetupPreferences(
            agent="claude",
            environment_mode="windows-headless",
            firecrawl_mode="lens",
        )
    )
    assert "invoke_subagent" not in guide
    assert "BROWSER_HOST_FACTS" not in guide
    assert "Arisu Lens" in guide


def test_interactive_wizard_accept_and_cancel(tmp_path: Path) -> None:
    cfg_file = tmp_path / "user_cfg" / "config.json"
    # Select Antigravity (1), Headless (1), Helium Medium (2), Both/Firecrawl opt-in (2), key, Y
    answers = iter(["1", "1", "2", "2", "fc-local-only-key", "y"])
    logs: list[str] = []

    res = cli_init.run_interactive_wizard(
        home_dir=tmp_path,
        config_path=cfg_file,
        prompt_fn=lambda _p: next(answers),
        out_fn=logs.append,
    )
    assert res["ok"] is True
    assert res["firecrawl_key_configured"] is True
    assert res["preferences"]["environment_mode"] == "windows-headless"
    # Key must NEVER be echoed in result JSON or mcp_config.json
    assert "fc-local-only-key" not in json.dumps(res)
    skill_text = Path(res["skill_path"]).read_text(encoding="utf-8")
    assert 'Model="Gemini Helium (Medium)"' in skill_text
    # Key is stored only in user-space config.json
    saved_cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert saved_cfg["firecrawl_api_key"] == "fc-local-only-key"
    assert saved_cfg["setup_preferences"]["model_policy"] == "helium-medium"

    # Zero-credit default flow (pressing Enter on every prompt) asks NO API key
    zero_home = tmp_path / "zero_home"
    zero_cfg = zero_home / "config.json"
    zero_answers = iter(["", "", "", "", "y"])
    res_zero = cli_init.run_interactive_wizard(
        home_dir=zero_home,
        config_path=zero_cfg,
        prompt_fn=lambda _p: next(zero_answers),
        out_fn=lambda _s: None,
    )
    assert res_zero["ok"] is True
    assert res_zero["preferences"]["environment_mode"] == "windows-headless"
    assert res_zero["preferences"]["firecrawl_mode"] == "lens"
    assert res_zero["firecrawl_key_configured"] is False

    # Cancel flow writes nothing
    cancel_home = tmp_path / "cancel_home"
    cancel_cfg = cancel_home / "config.json"
    cancel_answers = iter(["2", "1", "1", "n"])
    res_cancel = cli_init.run_interactive_wizard(
        home_dir=cancel_home,
        config_path=cancel_cfg,
        prompt_fn=lambda _p: next(cancel_answers),
        out_fn=lambda _s: None,
    )
    assert res_cancel["ok"] is False
    assert res_cancel["cancelled"] is True
    assert not cancel_cfg.exists()
