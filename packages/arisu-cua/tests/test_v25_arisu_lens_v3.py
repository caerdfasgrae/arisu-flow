"""Tests for Arisu Lens v3: Smart Optical Router, Map, Batch Scrape, PDF, GitHub & YouTube."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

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
    pypdf = pytest.importorskip("pypdf")
    # Build minimal valid in-memory PDF via pypdf
    writer = pypdf.PdfWriter()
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


def test_lens_v31_youtube_multiclient_comments_and_lang_priority(
    monkeypatch, tmp_path: Path
) -> None:
    # Balanced JSON extractor survives `};` inside strings
    tricky = 'var ytInitialPlayerResponse = {"videoDetails":{"title":"Code }; Test"}}; var x=1;'
    parsed = lens_extractors.extract_json_object_after(tricky, "ytInitialPlayerResponse")
    assert parsed == {"videoDetails": {"title": "Code }; Test"}}

    # Manual Indonesian track preferred over auto-generated English when manual exists
    tracks = [
        {"languageCode": "en", "kind": "asr", "baseUrl": "https://example.com/en-asr"},
        {"languageCode": "id", "baseUrl": "https://example.com/id-manual"},
    ]
    chosen, langs = lens_extractors.select_youtube_caption_track(tracks, ("en", "id"))
    assert chosen is not None and chosen["languageCode"] == "id"
    assert langs == ["en", "id"]

    # End-to-end YouTube scrape: WEB timedtext returns 0B, ANDROID 20.10 returns transcript,
    # and /youtubei/v1/next returns commentEntityPayload comments in parallel
    watch_html = (
        '<script>ytcfg.set({"INNERTUBE_API_KEY":"AIzaFakeKey123",'
        '"INNERTUBE_CLIENT_VERSION":"2.20261222.00.00"});</script>'
        '<script>var ytInitialPlayerResponse = {"videoDetails":{"title":"AI Agents 101",'
        '"author":"DevChannel","viewCount":"101893","lengthSeconds":"389",'
        '"shortDescription":"0:00 Intro\\n1:30 Deep Dive\\nGreat video."},'
        '"microformat":{"playerMicroformatRenderer":{"publishDate":"2026-12-20"}},'
        '"captions":{"playerCaptionsTracklistRenderer":{"captionTracks":['
        '{"languageCode":"en","baseUrl":"https://web.example.com/empty_cap"}]}}};</script>'
    )
    json3_body = json.dumps(
        {"events": [{"segs": [{"utf8": "Stop being a meat proxy and audit your code."}]}]}
    )

    def _fake_fetch(url: str, **_kw):
        if "youtube.com/watch" in url:
            return {
                "bytes": watch_html.encode("utf-8"),
                "charset": "utf-8",
                "status": 200,
                "final_url": url,
                "content_type": "text/html",
                "etag": "",
                "last_modified": "",
            }
        if "android.example.com/cap" in url:
            return {
                "bytes": json3_body.encode("utf-8"),
                "charset": "utf-8",
                "status": 200,
                "final_url": url,
                "content_type": "application/json",
                "etag": "",
                "last_modified": "",
            }
        return {
            "bytes": b"",
            "charset": "utf-8",
            "status": 200,
            "final_url": url,
            "content_type": "text/plain",
            "etag": "",
            "last_modified": "",
        }

    def _fake_post_json(url: str, payload: dict, **_kw):
        if "/youtubei/v1/player" in url:
            return {
                "captions": {
                    "playerCaptionsTracklistRenderer": {
                        "captionTracks": [
                            {
                                "languageCode": "en",
                                "baseUrl": "https://android.example.com/cap",
                            }
                        ]
                    }
                }
            }
        if "/youtubei/v1/next" in url and "videoId" in payload:
            return {
                "contents": {
                    "itemSectionRenderer": {
                        "sectionIdentifier": "comment-item-section",
                        "contents": [
                            {
                                "continuationItemRenderer": {
                                    "continuationEndpoint": {
                                        "continuationCommand": {"token": "TOK_COMMENTS_PAGE_1"}
                                    }
                                }
                            }
                        ],
                    }
                }
            }
        if "/youtubei/v1/next" in url and payload.get("continuation") == "TOK_COMMENTS_PAGE_1":
            return {
                "frameworkUpdates": {
                    "entityBatchUpdate": {
                        "mutations": [
                            {
                                "entityKey": "c1",
                                "payload": {
                                    "commentEntityPayload": {
                                        "author": {"displayName": "@alice"},
                                        "toolbar": {"likeCountNotliked": "128"},
                                        "properties": {
                                            "commentId": "c1",
                                            "content": {"content": "Spot on analysis!"},
                                            "publishedTime": "1 day ago",
                                        },
                                    }
                                },
                            }
                        ]
                    }
                }
            }
        return {}

    monkeypatch.setattr(lens_engine, "_http_fetch", _fake_fetch)
    monkeypatch.setattr(lens_engine, "_http_post_json", _fake_post_json)

    res = lens_engine.scrape_url(
        "https://www.youtube.com/watch?v=WSQU9ZlIP_Q", cache_dir=tmp_path
    )
    assert res["ok"] is True
    assert res["mode"] == "lens_youtube"
    assert res["has_transcript"] is True
    assert res["comment_count"] == 1
    assert res["views"] == "101,893"
    assert res["duration"] == "6:29"
    assert res["publish_date"] == "2026-12-20"
    assert "Stop being a meat proxy" in res["markdown"]
    assert "@alice" in res["markdown"]
    assert "128 likes" in res["markdown"]


def test_lens_v31_github_api_hn_arxiv_scanned_pdf_and_offset_cache(
    monkeypatch, tmp_path: Path
) -> None:
    # 1. GitHub Releases public API shortcut + offset cache pagination
    big_notes = "Release detail line.\n" * 60
    gh_json = json.dumps(
        [
            {
                "tag_name": "v0.14.0",
                "name": "v0.14.0",
                "published_at": "2026-12-17",
                "body": big_notes,
            }
        ]
    )
    calls = {"n": 0}

    def _fake_get(url: str, **_kw):
        calls["n"] += 1
        if "api.github.com/repos/astral-sh/uv/releases" in url:
            return gh_json, 200, url
        if "hn.algolia.com/api/v1/items/42" in url:
            return (
                json.dumps(
                    {
                        "id": 42,
                        "title": "Show HN: Arisu",
                        "author": "abyan",
                        "points": 99,
                        "children": [{"author": "bob", "text": "<p>Clean architecture!</p>"}],
                    }
                ),
                200,
                url,
            )
        return (
            "<html><head><title>Paper</title></head>"
            "<body><main>Abstract text.</main></body></html>",
            200,
            url,
        )

    monkeypatch.setattr(lens_engine, "_http_get", _fake_get)

    p1 = lens_engine.scrape_url(
        "https://github.com/astral-sh/uv/releases", max_chars=500, offset=0, cache_dir=tmp_path
    )
    assert p1["mode"] == "lens_github_api"
    assert p1["truncated"] is True
    assert p1["next_offset"] == 500
    assert calls["n"] == 1

    # Chunk 2 reads straight from disk cache with 0 extra HTTP requests
    p2 = lens_engine.scrape_url(
        "https://github.com/astral-sh/uv/releases", max_chars=500, offset=500, cache_dir=tmp_path
    )
    assert p2["cache_hit"] is True
    assert p2["offset"] == 500
    assert calls["n"] == 1

    # 2. HN Algolia shortcut
    hn = lens_engine.scrape_url("https://news.ycombinator.com/item?id=42", cache_dir=tmp_path)
    assert hn["mode"] == "lens_hn_api"
    assert "Clean architecture!" in hn["markdown"]

    # 3. ArXiv /abs/ enrichment
    arx = lens_engine.scrape_url("https://arxiv.org/abs/2602.11988", cache_dir=tmp_path)
    assert arx["arxiv_id"] == "2602.11988"
    assert arx["arxiv_html_url"] == "https://arxiv.org/html/2602.11988"

    # 4. Scanned/image-only PDF detection (when optional pypdf is installed)
    try:
        from pypdf import PdfWriter

        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        buf = io.BytesIO()
        writer.write(buf)
        pdf_out = lens_extractors.extract_pdf_markdown(
            buf.getvalue(), "https://example.com/scan.pdf"
        )
        assert pdf_out["scanned_pdf_detected"] is True
    except ImportError:
        pass

    # 5. Bot-gated host 403 fast classification (no 15s SPA hang)
    monkeypatch.undo()

    def _raise_403(*_a, **_kw):
        raise lens_engine.LensError("HTTP 403: Blocked", code="LENS_HTTP_403")

    monkeypatch.setattr(lens_engine, "_http_fetch", _raise_403)
    blk = lens_engine.scrape_url(
        "https://www.reddit.com/r/LocalLLaMA/comments/abc/test/", cache_dir=tmp_path
    )
    assert blk["ok"] is False
    assert blk["failure_class"] == "bot_403_blocked"
    assert blk["recommended_next_lane"] == "browser_subagent"

    # 6. Server directive parser
    opts = server._parse_lens_scrape_options("comments=50,offset=12000,lang=id+en")
    assert opts == {
        "max_comments": 50,
        "include_comments": True,
        "offset": 12000,
        "preferred_langs": ("id", "en"),
    }
    opts_v32 = server._parse_lens_scrape_options("section=comments,refresh=1")
    assert opts_v32 == {"section": "comments", "refresh": True}


def test_lens_v32_extractors_spacing_timestamps_lang_and_canonical_url() -> None:
    # 1. Inline HTML tag spacing preserved (no word-gluing across inline tags)
    sample = "<p>Use <code>foo</code> and <a href='https://a.com'>bar</a> <b>now</b>.</p>"
    md = lens_extractors.html_to_markdown(sample)["markdown"]
    assert md == "Use `foo` and [bar](https://a.com) now."

    # 2. Periodic 60s timestamps on JSON3 captions (opt-in keeps legacy default intact)
    json3_ts = json.dumps(
        {
            "events": [
                {"tStartMs": 0, "segs": [{"utf8": "Intro line."}]},
                {"tStartMs": 25000, "segs": [{"utf8": "Still minute zero."}]},
                {"tStartMs": 62000, "segs": [{"utf8": "Minute one starts."}]},
                {"tStartMs": 125000, "segs": [{"utf8": "Minute two starts."}]},
            ]
        }
    )
    ts_out = lens_extractors.parse_youtube_captions(
        json3_ts, include_timestamps=True, interval_s=60
    )
    assert "[0:00] Intro line. Still minute zero." in ts_out
    assert "[1:02] Minute one starts." in ts_out
    assert "[2:05] Minute two starts." in ts_out

    # 3. Explicit lang=id prefers id ASR over unrelated en manual track
    tracks = [
        {"languageCode": "en", "baseUrl": "https://example.com/en-manual"},
        {"languageCode": "id", "kind": "asr", "baseUrl": "https://example.com/id-asr"},
    ]
    strict_chosen, _ = lens_extractors.select_youtube_caption_track(
        tracks, ("id",), strict_lang_order=True
    )
    assert strict_chosen is not None and strict_chosen["languageCode"] == "id"

    # 4. Canonical URL deduplicates YouTube mirrors & tracking params
    c1 = lens_extractors.canonicalize_cache_url(
        "https://youtu.be/M7znDYBC70o?si=abc123&t=42"
    )
    c2 = lens_extractors.canonicalize_cache_url(
        "https://m.youtube.com/watch?v=M7znDYBC70o&feature=share"
    )
    assert c1 == c2 == "yt:M7znDYBC70o"
    u1 = lens_extractors.canonicalize_cache_url(
        "https://docs.example.com/guide/?utm_source=x&page=2#top"
    )
    u2 = lens_extractors.canonicalize_cache_url("https://docs.example.com/guide?page=2")
    assert u1 == u2


def test_lens_v32_youtube_superset_cache_partial_comments_and_mcp_inline_budget(
    monkeypatch, tmp_path: Path
) -> None:
    watch_html = (
        '<script>ytcfg.set({"INNERTUBE_API_KEY":"AIzaFakeKey123",'
        '"INNERTUBE_CLIENT_VERSION":"2.20261222.00.00"});</script>'
        '<script>var ytInitialPlayerResponse = {"videoDetails":{"title":"Deep Dive 🔥",'
        '"author":"CodeLab","viewCount":"50000","lengthSeconds":"600",'
        '"shortDescription":"Video overview text."},'
        '"microformat":{"playerMicroformatRenderer":{"publishDate":"2026-12-20"}},'
        '"captions":{"playerCaptionsTracklistRenderer":{"captionTracks":[]}}};</script>'
    )
    long_transcript = " ".join(f"Segment {i} discussing architecture." for i in range(280))
    json3_body = json.dumps(
        {
            "events": [
                {"tStartMs": 0, "segs": [{"utf8": long_transcript[:5000]}]},
                {"tStartMs": 65000, "segs": [{"utf8": long_transcript[5000:]}]},
            ]
        }
    )
    net_calls = {"watch": 0, "next": 0}

    def _fake_fetch(url: str, **_kw):
        if "youtube.com/watch" in url:
            net_calls["watch"] += 1
            return {
                "bytes": watch_html.encode("utf-8"),
                "charset": "utf-8",
                "status": 200,
                "final_url": url,
                "content_type": "text/html",
                "etag": "",
                "last_modified": "",
            }
        if "android.example.com/cap" in url:
            return {
                "bytes": json3_body.encode("utf-8"),
                "charset": "utf-8",
                "status": 200,
                "final_url": url,
                "content_type": "application/json",
                "etag": "",
                "last_modified": "",
            }
        return {
            "bytes": b"",
            "charset": "utf-8",
            "status": 200,
            "final_url": url,
            "content_type": "text/plain",
            "etag": "",
            "last_modified": "",
        }

    def _fake_post_json(url: str, payload: dict, **_kw):
        if "/youtubei/v1/player" in url:
            return {
                "captions": {
                    "playerCaptionsTracklistRenderer": {
                        "captionTracks": [
                            {
                                "languageCode": "en",
                                "baseUrl": "https://android.example.com/cap",
                            }
                        ]
                    }
                }
            }
        if "/youtubei/v1/next" in url:
            net_calls["next"] += 1
            if "videoId" in payload:
                return {
                    "contents": {
                        "itemSectionRenderer": {
                            "sectionIdentifier": "comment-item-section",
                            "contents": [
                                {
                                    "continuationItemRenderer": {
                                        "continuationEndpoint": {
                                            "continuationCommand": {"token": "TOK_P1"}
                                        }
                                    }
                                }
                            ],
                        }
                    }
                }
            if payload.get("continuation") == "TOK_P1":
                muts = [
                    {
                        "entityKey": f"c{i}",
                        "payload": {
                            "commentEntityPayload": {
                                "author": {"displayName": f"@user{i}"},
                                "toolbar": {"likeCountNotliked": str(100 - i)},
                                "properties": {
                                    "commentId": f"c{i}",
                                    "content": {
                                        "content": (
                                            f"Great video #{i} 🔥✨ — really clear explanation "
                                            "of architecture and performance!"
                                        )
                                    },
                                },
                            }
                        },
                    }
                    for i in range(20)
                ]
                return {
                    "frameworkUpdates": {"entityBatchUpdate": {"mutations": muts}},
                    "onResponseReceivedEndpoints": [
                        {
                            "reloadContinuationItemsCommand": {
                                "continuationItems": [
                                    {
                                        "continuationItemRenderer": {
                                            "continuationEndpoint": {
                                                "continuationCommand": {"token": "TOK_P2"}
                                            }
                                        }
                                    }
                                ]
                            }
                        }
                    ],
                }
            if payload.get("continuation") == "TOK_P2":
                # Simulate transient page-2 network failure: page-1 comments MUST be preserved
                raise TimeoutError("page 2 timeout")
        return {}

    monkeypatch.setattr(lens_engine, "_http_fetch", _fake_fetch)
    monkeypatch.setattr(lens_engine, "_http_post_json", _fake_post_json)
    monkeypatch.setattr(lens_engine, "get_lens_cache_dir", lambda: tmp_path)

    # 1. MCP scrape with comments=40: preserves 20 partial comments + fits <= 9,500 B UTF-8 JSON
    raw_mcp_1 = server.arisu_cu_browser_action(
        action="scrape",
        url="https://www.youtube.com/watch?v=M7znDYBC70o",
        value="comments=40",
    )
    json_text_1 = raw_mcp_1[0].text
    assert len(json_text_1.encode("utf-8")) <= lens_engine.LENS_MCP_INLINE_MAX_BYTES
    p1 = json.loads(json_text_1)
    assert p1["ok"] is True
    assert p1["comment_count"] == 20
    assert p1.get("comments_partial") is True
    assert p1["truncated"] is True
    assert "next_value" in p1
    assert "[0:00]" in p1["markdown"]
    assert p1["markdown"].index("## Transcript") > 0
    assert net_calls["watch"] == 1

    # 2. Continuation via ONLY offset=... (omitting comments=40) hits cache with 0 network & 0 gap
    next_off = p1["next_offset"]
    raw_mcp_2 = server.arisu_cu_browser_action(
        action="scrape",
        url="https://youtu.be/M7znDYBC70o?si=tracking123",
        value=f"offset={next_off}",
    )
    json_text_2 = raw_mcp_2[0].text
    assert len(json_text_2.encode("utf-8")) <= lens_engine.LENS_MCP_INLINE_MAX_BYTES
    p2 = json.loads(json_text_2)
    assert p2["cache_hit"] is True
    assert p2["offset"] == next_off
    assert p2["markdown_chars"] == p1["markdown_chars"]
    assert "links" not in p2 and "caption_languages" not in p2
    assert net_calls["watch"] == 1

    # 3. section=comments & comments=0 both serve from superset cache with 0 extra HTTP calls
    raw_mcp_c = server.arisu_cu_browser_action(
        action="scrape",
        url="https://www.youtube.com/watch?v=M7znDYBC70o",
        value="section=comments",
    )
    pc = json.loads(raw_mcp_c[0].text)
    assert pc["cache_hit"] is True
    assert pc["section"] == "comments"
    assert "## Top Comments (20)" in pc["markdown"]
    assert "## Transcript" not in pc["markdown"]
    assert net_calls["watch"] == 1

    # 4. refresh=1 forces a live re-fetch bypassing cache
    raw_mcp_ref = server.arisu_cu_browser_action(
        action="scrape",
        url="https://www.youtube.com/watch?v=M7znDYBC70o",
        value="comments=0,refresh=1",
    )
    pref = json.loads(raw_mcp_ref[0].text)
    assert pref["cache_hit"] is False
    assert pref["comment_count"] == 0
    assert net_calls["watch"] == 2

    # 5. Batch op='scrape' forwards per-step `value` options cleanly
    captured_batch: dict = {}

    def _fake_scrape_many(urls, **kw):
        captured_batch["urls"] = urls
        captured_batch["kw"] = kw
        return {
            "ok": True,
            "engine": "arisu_lens",
            "mode": "lens_batch_scrape",
            "credits_used": 0,
            "count": len(urls),
            "results": [{"ok": True, "url": u, "title": "OK", "markdown": "ok"} for u in urls],
        }

    monkeypatch.setattr(lens_engine, "scrape_many", _fake_scrape_many)
    server.arisu_cu_browser_action(
        action="batch",
        steps=[
            {"op": "scrape", "url": "https://example.com/a", "value": "comments=10,lang=id"},
            {"op": "scrape", "url": "https://example.com/b", "value": "section=transcript"},
        ],
    )
    per_opts = captured_batch["kw"]["per_url_options"]
    assert per_opts[0]["max_comments"] == 10
    assert per_opts[0]["strict_lang_order"] is True
    assert per_opts[1]["section"] == "transcript"
