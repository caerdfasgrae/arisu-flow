"""Tests for Arisu Lens v3: Smart Optical Router, Map, Batch Scrape, PDF, GitHub & YouTube."""

from __future__ import annotations

import io
import json
from pathlib import Path

from pypdf import PdfWriter

from arisu_cua import server
from arisu_cua.browser import lens_engine, lens_extractors


def test_html_code_fence_lang_outline_and_labeled_links() -> None:
    sample = (
        "<html><head><title>API Guide</title></head><body><main>"
        "<h1>Overview</h1>"
        "<p>See <a href='/auth'>Auth Docs</a> and <a href='/auth'>Duplicate</a>.</p>"
        "<h2>Python Example</h2>"
        "<pre><code class='language-python'>def greet():\n    return 'hi'\n</code></pre>"
        "</main></body></html>"
    )
    res = lens_extractors.html_to_markdown(sample, base_url="https://docs.example.com/start")
    assert "```python\ndef greet():\n    return 'hi'\n```" in res["markdown"]
    assert res["outline"] == ["# Overview", "## Python Example"]
    assert res["links"] == [{"text": "Auth Docs", "url": "https://docs.example.com/auth"}]


def test_github_auto_raw_and_raw_json_bypass(monkeypatch, tmp_path: Path) -> None:
    kind, cands = lens_extractors.resolve_github_raw_candidates(
        "https://github.com/octocat/hello/blob/main/src/app.py"
    )
    assert kind == "file"
    assert cands == ["https://raw.githubusercontent.com/octocat/hello/main/src/app.py"]

    def _fake_get(url: str, *, timeout_s=15.0, headers=None):
        assert "raw.githubusercontent.com/octocat/hello/main/src/app.py" in url
        return "print('hello from raw')\n", 200, url

    monkeypatch.setattr(lens_engine, "_http_get", _fake_get)
    gh_res = lens_engine.scrape_url(
        "https://github.com/octocat/hello/blob/main/src/app.py", cache_dir=tmp_path
    )
    assert gh_res["ok"] is True
    assert gh_res["mode"] == "lens_github_raw"
    assert gh_res["credits_used"] == 0
    assert "print('hello from raw')" in gh_res["markdown"]
    assert len(gh_res["content_hash"]) == 16

    # Raw JSON bypass via _http_fetch (unpatched _http_get)
    monkeypatch.undo()

    def _fake_fetch(url: str, *, timeout_s=15.0, headers=None, max_bytes=15_000_000):
        return {
            "bytes": b'{"name":"arisu","version":"2.4"}',
            "charset": "utf-8",
            "status": 200,
            "final_url": url,
            "content_type": "application/json",
            "etag": '"abc123"',
            "last_modified": "",
        }

    monkeypatch.setattr(lens_engine, "_http_fetch", _fake_fetch)
    json_res = lens_engine.scrape_url("https://api.example.com/spec.json", cache_dir=tmp_path)
    assert json_res["mode"] == "lens_raw_text"
    assert "```json" in json_res["markdown"]
    assert '"name": "arisu"' in json_res["markdown"]
    assert json_res["_etag"] == '"abc123"'


def test_pdf_document_lens_and_youtube_json3_chapters(monkeypatch, tmp_path: Path) -> None:
    # Build minimal valid in-memory PDF via pypdf
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": "Arisu Paper"})
    buf = io.BytesIO()
    writer.write(buf)
    pdf_bytes = buf.getvalue()

    pdf_out = lens_extractors.extract_pdf_markdown(pdf_bytes, "https://example.com/paper.pdf")
    assert pdf_out["ok"] is True
    assert pdf_out["title"] == "Arisu Paper"
    assert pdf_out["page_count"] == 1

    # YouTube json3 caption & chapters parser
    json3_payload = json.dumps(
        {
            "events": [
                {"segs": [{"utf8": "Hello "}, {"utf8": "Arisu "}]},
                {"segs": [{"utf8": "Lens v3!"}]},
            ]
        }
    )
    assert lens_extractors.parse_youtube_captions(json3_payload) == "Hello Arisu Lens v3!"

    chapters = lens_extractors.extract_youtube_chapters(
        "0:00 Intro\n1:25 Benchmark\n10:05 Final Verdict"
    )
    assert len(chapters) == 3
    assert chapters[1] == {"time": "1:25", "title": "Benchmark"}


def test_map_site_and_mcp_map_plus_batch_scrape(monkeypatch, tmp_path: Path) -> None:
    llms_txt = (
        "# Docs\n"
        "- [Auth](https://docs.example.com/auth)\n"
        "- [Billing](/billing)\n"
        "- [Vault](https://1password.com/vault)\n"
    )
    sitemap_xml = (
        '<?xml version="1.0"?>'
        "<urlset><url><loc>https://docs.example.com/auth/oauth</loc></url>"
        "<url><loc>https://docs.example.com/getting-started</loc></url></urlset>"
    )

    def _fake_get(url: str, *, timeout_s=15.0, headers=None):
        if url.endswith("/llms.txt"):
            return llms_txt, 200, url
        if url.endswith("/sitemap.xml"):
            return sitemap_xml, 200, url
        return "<html><body><a href='/extra'>Extra</a></body></html>", 200, url

    monkeypatch.setattr(lens_engine, "_http_get", _fake_get)

    mapped = lens_engine.map_site("https://docs.example.com/", query="auth", limit=10)
    assert mapped["ok"] is True
    assert mapped["credits_used"] == 0
    assert "llms.txt" in mapped["sources"]
    assert "sitemap.xml" in mapped["sources"]
    assert "https://docs.example.com/auth" in mapped["urls"]
    assert "https://docs.example.com/auth/oauth" in mapped["urls"]

    # MCP action='map' filters denylisted URLs cleanly
    res_map = server.arisu_cu_browser_action(action="map", url="https://docs.example.com/")
    payload_map = json.loads(res_map[0].text)
    assert payload_map["ok"] is True
    assert payload_map["filtered_by_policy"] == 1
    assert all("1password.com" not in u for u in payload_map["urls"])

    # MCP action='batch' with op='scrape' runs via Arisu Lens parallel batch (no CDP launch)
    monkeypatch.setattr(
        lens_engine,
        "scrape_many",
        lambda urls, **_kw: {
            "ok": True,
            "engine": "arisu_lens",
            "mode": "lens_batch_scrape",
            "credits_used": 0,
            "count": len(urls),
            "results": [
                {"ok": True, "url": u, "title": "Doc", "markdown": "# Doc"} for u in urls
            ],
        },
    )
    res_batch = server.arisu_cu_browser_action(
        action="batch",
        steps=[
            {"op": "scrape", "url": "https://docs.example.com/a"},
            {"op": "scrape", "url": "https://docs.example.com/b"},
        ],
    )
    payload_batch = json.loads(res_batch[0].text)
    assert payload_batch["ok"] is True
    assert payload_batch["mode"] == "lens_batch_scrape"
    assert payload_batch["count"] == 2
