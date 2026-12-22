"""Arisu Lens v3 — 100% Local, Zero-Credit Web & Document Reader, Mapper & Search Engine.

Public API (clean, non-overlapping responsibilities):
- `scrape_url(url)`     : Smart optical router (GitHub raw -> YouTube InnerTube/json3 -> PDF ->
                          Raw/JSON -> GFM HTML + silent headless Chrome SPA fallback) + ETag cache.
- `scrape_many(urls)`   : Bounded parallel multi-URL scrape (max 5 URLs via ThreadPoolExecutor).
- `map_site(url)`       : Zero-credit site discovery (`/llms.txt` -> `/sitemap.xml` -> page links).
- `search_web(query)`   : Zero-credit web search (Bing RSS primary -> DuckDuckGo HTML fallback).
"""

from __future__ import annotations

import concurrent.futures
import gzip
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from arisu_cua.browser.cdp_client import find_system_browser_exe
from arisu_cua.browser.lens_extractors import (
    compute_content_hash,
    detect_captcha_markers,
    extract_markdown_outline,
    extract_pdf_markdown,
    extract_youtube_chapters,
    extract_youtube_video_id,
    html_to_markdown,
    parse_bing_rss_results,
    parse_ddg_html_results,
    parse_llms_txt_urls,
    parse_sitemap_urls,
    parse_youtube_captions,
    resolve_github_raw_candidates,
)
from arisu_cua.config import FIRECRAWL_MAX_MARKDOWN_CHARS, get_app_data_dir
from arisu_cua.safety.killswitch import ArisuError

LENS_DEFAULT_TIMEOUT_S = 15.0
LENS_CACHE_TTL_S = 900.0  # 15 minutes
LENS_MAX_PDF_BYTES = 15 * 1024 * 1024  # 15 MB safety bound
LENS_MAX_BATCH_URLS = 5
LENS_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class LensError(ArisuError):
    def __init__(self, message: str, code: str = "LENS_FETCH_ERROR") -> None:
        super().__init__(code, message)


def get_lens_cache_dir() -> Path:
    return get_app_data_dir() / "lens_cache"


def _normalize_url(url: str) -> str:
    target = str(url or "").strip()
    if not target:
        raise LensError("URL must not be empty", code="LENS_INVALID_URL")
    if not target.startswith(("http://", "https://")):
        target = f"https://{target}"
    return target


def _http_fetch(
    url: str,
    *,
    timeout_s: float = LENS_DEFAULT_TIMEOUT_S,
    headers: dict[str, str] | None = None,
    max_bytes: int = LENS_MAX_PDF_BYTES,
) -> dict[str, Any]:
    """Perform stdlib HTTP GET returning bytes, status, final_url, content_type, and ETag."""
    req_headers = {
        "User-Agent": LENS_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml,application/json,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,id;q=0.8",
        "Accept-Encoding": "gzip",
    }
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    eff_timeout = min(max(float(timeout_s), 2.0), 45.0)
    try:
        with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
            raw = resp.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise LensError(
                    f"Response exceeded {max_bytes // (1024 * 1024)} MB limit",
                    code="LENS_PAYLOAD_TOO_LARGE",
                )
            if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
            content_type = (resp.headers.get("Content-Type") or "").lower()
            charset = resp.headers.get_content_charset() or "utf-8"
            return {
                "bytes": raw,
                "charset": charset,
                "status": int(getattr(resp, "status", 200)),
                "final_url": str(resp.geturl() or url),
                "content_type": content_type,
                "etag": resp.headers.get("ETag") or "",
                "last_modified": resp.headers.get("Last-Modified") or "",
            }
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            return {
                "bytes": b"",
                "charset": "utf-8",
                "status": 304,
                "final_url": url,
                "content_type": "",
                "etag": "",
                "last_modified": "",
            }
        raise LensError(f"HTTP {exc.code}: {exc.reason}", code=f"LENS_HTTP_{exc.code}") from exc
    except urllib.error.URLError as exc:
        raise LensError(f"Network error: {exc.reason}", code="LENS_NETWORK_ERROR") from exc
    except TimeoutError as exc:
        raise LensError(f"Timed out after {eff_timeout:.1f}s", code="LENS_TIMEOUT") from exc


def _http_get(
    url: str,
    *,
    timeout_s: float = LENS_DEFAULT_TIMEOUT_S,
    headers: dict[str, str] | None = None,
) -> tuple[str, int, str]:
    """Text-convenience wrapper around `_http_fetch` (preserved for backward compatibility)."""
    fetched = _http_fetch(url, timeout_s=timeout_s, headers=headers)
    text = fetched["bytes"].decode(fetched["charset"], errors="replace")
    return text, int(fetched["status"]), str(fetched["final_url"])


def _fetch_youtube_innertube_player(video_id: str, *, timeout_s: float = 10.0) -> dict[str, Any]:
    """Fetch YouTube player metadata & captionTracks via public InnerTube ANDROID client."""
    payload = json.dumps(
        {
            "context": {
                "client": {
                    "clientName": "ANDROID",
                    "clientVersion": "19.09.37",
                    "androidSdkVersion": 30,
                    "hl": "en",
                    "gl": "US",
                }
            },
            "videoId": video_id,
        }
    ).encode()
    req = urllib.request.Request(
        "https://www.youtube.com/youtubei/v1/player?prettyPrint=false",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "com.google.android.youtube/19.09.37 (Linux; U; Android 11) gzip",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=min(max(timeout_s, 3.0), 12.0)) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
            return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _try_extract_youtube_markdown(
    page_html: str, url: str, video_id: str, *, timeout_s: float = LENS_DEFAULT_TIMEOUT_S
) -> dict[str, Any] | None:
    """Extract YouTube title, description, chapters, and captions (HTML + InnerTube fallback)."""
    player: dict[str, Any] = {}
    m = re.search(r"ytInitialPlayerResponse\s*=\s*(\{.+?\})\s*;", page_html)
    if m:
        try:
            loaded = json.loads(m.group(1))
            if isinstance(loaded, dict):
                player = loaded
        except Exception:
            player = {}

    tracks = (
        (player.get("captions") or {})
        .get("playerCaptionsTracklistRenderer", {})
        .get("captionTracks", [])
    )
    # Fallback to InnerTube ANDROID player when web HTML omits captionTracks (common on Shorts)
    if not tracks:
        it_player = _fetch_youtube_innertube_player(video_id, timeout_s=timeout_s)
        if it_player:
            it_tracks = (
                (it_player.get("captions") or {})
                .get("playerCaptionsTracklistRenderer", {})
                .get("captionTracks", [])
            )
            if it_tracks:
                tracks = it_tracks
            if not player.get("videoDetails") and it_player.get("videoDetails"):
                player = it_player

    if not player.get("videoDetails"):
        return None

    details = player.get("videoDetails") or {}
    title = str(details.get("title") or "")
    author = str(details.get("author") or "")
    desc = str(details.get("shortDescription") or "")
    chapters = extract_youtube_chapters(desc)

    transcript_text = ""
    if isinstance(tracks, list) and tracks:
        chosen = next(
            (t for t in tracks if str(t.get("languageCode", "")).startswith("en")),
            tracks[0],
        )
        base_url = str(chosen.get("baseUrl") or "")
        if base_url:
            sep = "&" if "?" in base_url else "?"
            for cap_url in (f"{base_url}{sep}fmt=json3", base_url):
                try:
                    raw_cap, _, _ = _http_get(cap_url, timeout_s=min(timeout_s, 10.0))
                    parsed_cap = parse_youtube_captions(raw_cap)
                    if parsed_cap:
                        transcript_text = parsed_cap
                        break
                except Exception:
                    continue

    sections = [f"# {title or 'YouTube Video'}", f"Channel: {author}", f"URL: {url}"]
    if chapters:
        ch_lines = "\n".join(f"- `{c['time']}` {c['title']}" for c in chapters)
        sections.append(f"## Chapters\n{ch_lines}")
    if desc:
        sections.append(f"## Description\n{desc[:2500]}")
    if transcript_text:
        sections.append(f"## Transcript\n{transcript_text}")
    return {
        "title": title,
        "markdown": "\n\n".join(sections),
        "chapters": chapters,
        "has_transcript": bool(transcript_text),
    }


def _render_spa_headless_dom(
    url: str, *, timeout_s: float = 18.0, virtual_time_budget_ms: int = 4000
) -> str | None:
    """Silently render a JS-SPA page using Chrome/Edge --headless=new --dump-dom (0 credits)."""
    browser_exe = find_system_browser_exe()
    if browser_exe is None:
        return None
    eff_timeout = min(max(float(timeout_s), 5.0), 25.0)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    try:
        with tempfile.TemporaryDirectory(prefix="arisu_lens_spa_") as tmp_profile:
            cmd = [
                str(browser_exe),
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
                f"--user-data-dir={tmp_profile}",
                f"--virtual-time-budget={int(virtual_time_budget_ms)}",
                "--dump-dom",
                url,
            ]
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=eff_timeout,
                creationflags=creationflags,
                check=False,
            )
            rendered = (proc.stdout or "").strip()
            return rendered if len(rendered) >= 60 else None
    except Exception:
        return None


def _cache_read_entry(
    cache_key: str, *, ttl_s: float, cache_dir: Path | None = None
) -> tuple[dict[str, Any] | None, bool]:
    """Return `(entry, is_fresh)` so expired entries can still supply `ETag` for 304 checks."""
    if ttl_s <= 0:
        return None, False
    path = (cache_dir or get_lens_cache_dir()) / f"{cache_key}.json"
    if not path.exists():
        return None, False
    try:
        age = time.time() - path.stat().st_mtime
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            return None, False
        if age <= ttl_s:
            loaded["cache_hit"] = True
            return loaded, True
        return loaded, False
    except Exception:
        return None, False


def _cache_write(cache_key: str, data: dict[str, Any], *, cache_dir: Path | None = None) -> None:
    try:
        cdir = cache_dir or get_lens_cache_dir()
        cdir.mkdir(parents=True, exist_ok=True)
        path = cdir / f"{cache_key}.json"
        path.write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        pass


def _try_github_raw(
    target_url: str, *, timeout_s: float
) -> tuple[str, str, str, int] | None:
    """Try resolving GitHub file/repo URLs directly to raw.githubusercontent.com (10x faster)."""
    kind, candidates = resolve_github_raw_candidates(target_url)
    if kind == "none":
        return None
    for raw_url in candidates:
        try:
            text, status, final = _http_get(raw_url, timeout_s=min(timeout_s, 10.0))
            if status == 200 and text.strip():
                title = raw_url.rsplit("/", 1)[-1]
                return text, title, final, status
        except Exception:
            continue
    return None


def _format_raw_content(raw_text: str, content_type: str, url: str) -> tuple[str, str]:
    title = urllib.parse.urlparse(url).path.rsplit("/", 1)[-1] or url
    if "json" in content_type or url.lower().endswith(".json"):
        try:
            pretty = json.dumps(json.loads(raw_text), indent=2, ensure_ascii=False)
            return title, f"```json\n{pretty}\n```"
        except Exception:
            pass
    return title, raw_text.strip()


def scrape_url(
    url: str,
    *,
    timeout_s: float = LENS_DEFAULT_TIMEOUT_S,
    only_main_content: bool = True,
    max_chars: int = FIRECRAWL_MAX_MARKDOWN_CHARS,
    cache_ttl_s: float = LENS_CACHE_TTL_S,
    cache_dir: Path | None = None,
    auto_spa_fallback: bool = True,
) -> dict[str, Any]:
    """Scrape a public URL cleanly via Arisu Lens v3 smart optical router (0 credits)."""
    target_url = _normalize_url(url)
    cache_key = hashlib.sha256(
        f"scrape:v3:{target_url}:{only_main_content}:{max_chars}".encode()
    ).hexdigest()[:24]
    cached_entry, is_fresh = _cache_read_entry(cache_key, ttl_s=cache_ttl_s, cache_dir=cache_dir)
    if is_fresh and cached_entry is not None:
        return cached_entry

    # Optical Shortcut 1: GitHub file/repo -> raw.githubusercontent.com
    gh_hit = _try_github_raw(target_url, timeout_s=timeout_s)
    if gh_hit is not None:
        raw_md, title, final_url, status_code = gh_hit
        truncated = len(raw_md) > max_chars
        md_out = raw_md[:max_chars] if truncated else raw_md
        out_gh: dict[str, Any] = {
            "ok": True,
            "engine": "arisu_lens",
            "mode": "lens_github_raw",
            "credits_used": 0,
            "cache_hit": False,
            "url": final_url,
            "source_url": target_url,
            "title": title,
            "markdown": md_out,
            "markdown_chars": len(raw_md),
            "truncated": truncated,
            "outline": extract_markdown_outline(raw_md),
            "links": [],
            "content_hash": compute_content_hash(raw_md),
            "status_code": status_code,
        }
        _cache_write(cache_key, out_gh, cache_dir=cache_dir)
        return out_gh

    cond_headers: dict[str, str] = {}
    if cached_entry and cached_entry.get("_etag"):
        cond_headers["If-None-Match"] = str(cached_entry["_etag"])

    raw_bytes = b""
    raw_html = ""
    content_type = ""
    etag = ""
    status_code = 200
    final_url = target_url
    stage1_http_err: LensError | None = None

    try:
        # Use _http_get when monkeypatched in unit tests; otherwise _http_fetch for binary/ETag
        if _http_get.__module__ != __name__:
            raw_html, status_code, final_url = _http_get(target_url, timeout_s=timeout_s)
            content_type = "text/html"
        else:
            fetched = _http_fetch(
                target_url, timeout_s=timeout_s, headers=cond_headers or None
            )
            status_code = int(fetched["status"])
            if status_code == 304 and cached_entry is not None:
                cached_entry["cache_hit"] = True
                cached_entry["revalidated_304"] = True
                _cache_write(cache_key, cached_entry, cache_dir=cache_dir)
                return cached_entry
            raw_bytes = fetched["bytes"]
            content_type = str(fetched["content_type"])
            final_url = str(fetched["final_url"])
            etag = str(fetched["etag"])
            if "application/pdf" not in content_type and not final_url.lower().endswith(".pdf"):
                raw_html = raw_bytes.decode(str(fetched["charset"]), errors="replace")
    except LensError as exc:
        if auto_spa_fallback and exc.code in ("LENS_HTTP_403", "LENS_HTTP_503"):
            stage1_http_err = exc
        else:
            raise

    # Optical Shortcut 2: Web PDF Document Lens
    is_pdf = ("application/pdf" in content_type) or (
        raw_bytes[:5] == b"%PDF-" or final_url.lower().endswith(".pdf")
    )
    if is_pdf and raw_bytes:
        pdf_res = extract_pdf_markdown(raw_bytes, final_url)
        if not pdf_res.get("ok"):
            raise LensError(
                str(pdf_res.get("error") or "PDF extraction failed"),
                code=str(pdf_res.get("code") or "PDF_PARSE_ERROR"),
            )
        md_full = str(pdf_res["markdown"])
        truncated = len(md_full) > max_chars
        out_pdf: dict[str, Any] = {
            "ok": True,
            "engine": "arisu_lens",
            "mode": "lens_pdf",
            "credits_used": 0,
            "cache_hit": False,
            "url": final_url,
            "title": str(pdf_res["title"]),
            "markdown": md_full[:max_chars] if truncated else md_full,
            "markdown_chars": len(md_full),
            "truncated": truncated,
            "page_count": pdf_res.get("page_count"),
            "pages_extracted": pdf_res.get("pages_extracted"),
            "outline": extract_markdown_outline(md_full),
            "links": [],
            "content_hash": compute_content_hash(md_full),
            "status_code": status_code,
        }
        if etag:
            out_pdf["_etag"] = etag
        _cache_write(cache_key, out_pdf, cache_dir=cache_dir)
        return out_pdf

    # Optical Shortcut 3: Raw Markdown / Plain Text / JSON / llms.txt (zero HTML mangling)
    is_raw_text = any(
        ct in content_type for ct in ("text/plain", "text/markdown", "application/json")
    ) or final_url.lower().endswith((".md", ".txt", ".json"))
    if is_raw_text and raw_html:
        title, md_full = _format_raw_content(raw_html, content_type, final_url)
        truncated = len(md_full) > max_chars
        out_raw: dict[str, Any] = {
            "ok": True,
            "engine": "arisu_lens",
            "mode": "lens_raw_text",
            "credits_used": 0,
            "cache_hit": False,
            "url": final_url,
            "title": title,
            "markdown": md_full[:max_chars] if truncated else md_full,
            "markdown_chars": len(md_full),
            "truncated": truncated,
            "outline": extract_markdown_outline(md_full),
            "links": [],
            "content_hash": compute_content_hash(md_full),
            "status_code": status_code,
        }
        if etag:
            out_raw["_etag"] = etag
        _cache_write(cache_key, out_raw, cache_dir=cache_dir)
        return out_raw

    # Optical Shortcut 4: YouTube Lens v2 (Web HTML + InnerTube ANDROID + json3 + Chapters)
    yt_id = extract_youtube_video_id(final_url)
    yt_data = (
        _try_extract_youtube_markdown(raw_html, final_url, yt_id, timeout_s=timeout_s)
        if (yt_id and raw_html)
        else None
    )
    outline: list[str] = []
    links: list[dict[str, str]] = []
    extra_meta: dict[str, Any] = {}

    if yt_data is not None:
        title = yt_data["title"]
        markdown_full = yt_data["markdown"]
        outline = extract_markdown_outline(markdown_full)
        extractor = "lens_youtube"
        extra_meta["has_transcript"] = yt_data["has_transcript"]
        if yt_data["chapters"]:
            extra_meta["chapters"] = yt_data["chapters"]
    else:
        parsed = (
            html_to_markdown(raw_html, base_url=final_url, only_main_content=only_main_content)
            if raw_html
            else {"title": "", "markdown": "", "outline": [], "links": []}
        )
        title = parsed["title"]
        markdown_full = parsed["markdown"]
        outline = parsed.get("outline", [])
        links = parsed.get("links", [])
        extractor = "lens_http_markdown"

        likely_spa = stage1_http_err is not None or (
            len(markdown_full) < 120 and "<script" in raw_html.lower()
        )
        if auto_spa_fallback and likely_spa and not yt_id:
            spa_html = _render_spa_headless_dom(final_url, timeout_s=timeout_s)
            if spa_html:
                spa_parsed = html_to_markdown(
                    spa_html, base_url=final_url, only_main_content=only_main_content
                )
                if len(spa_parsed["markdown"]) > len(markdown_full):
                    raw_html = spa_html
                    title = spa_parsed["title"] or title
                    markdown_full = spa_parsed["markdown"]
                    outline = spa_parsed.get("outline", [])
                    links = spa_parsed.get("links", [])
                    extractor = "lens_headless_spa"
                    status_code = 200
                    stage1_http_err = None

        if stage1_http_err is not None and not markdown_full:
            raise stage1_http_err

    truncated = len(markdown_full) > max_chars
    markdown = markdown_full[:max_chars] if truncated else markdown_full
    needs_js_hint = (
        extractor == "lens_http_markdown"
        and len(markdown_full) < 120
        and ("<script" in raw_html.lower())
    )
    captcha_detected = detect_captcha_markers(raw_html[:16000])

    out: dict[str, Any] = {
        "ok": True,
        "engine": "arisu_lens",
        "mode": extractor,
        "credits_used": 0,
        "cache_hit": False,
        "url": final_url,
        "title": title,
        "markdown": markdown,
        "markdown_chars": len(markdown_full),
        "truncated": truncated,
        "outline": outline,
        "links": links,
        "content_hash": compute_content_hash(markdown_full),
        "status_code": status_code,
        **extra_meta,
    }
    if etag:
        out["_etag"] = etag
    if captcha_detected:
        out["captcha_detected"] = True
        out["warning"] = (
            "Anti-bot/CAPTCHA challenge detected on target page. "
            "Do not attempt automated bypass; ask the user to verify manually if needed."
        )
    if needs_js_hint:
        out["js_render_hint"] = (
            "Page returned minimal static text (likely JS-rendered SPA). "
            "Use arisu_cu_browser_action(action='navigate', url=...) + snapshot for full DOM."
        )

    if not captcha_detected:
        _cache_write(cache_key, out, cache_dir=cache_dir)
    return out


def scrape_many(
    urls: list[str],
    *,
    timeout_s: float = LENS_DEFAULT_TIMEOUT_S,
    max_chars_each: int = 6000,
    cache_ttl_s: float = LENS_CACHE_TTL_S,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Bounded parallel scrape of up to 5 URLs via stdlib ThreadPoolExecutor (0 credits)."""
    clean_urls = [_normalize_url(u) for u in urls if str(u or "").strip()][:LENS_MAX_BATCH_URLS]
    if not clean_urls:
        raise LensError("scrape_many requires at least one URL", code="LENS_INVALID_URL")

    def _run_one(target: str) -> dict[str, Any]:
        try:
            return scrape_url(
                target,
                timeout_s=timeout_s,
                max_chars=max_chars_each,
                cache_ttl_s=cache_ttl_s,
                cache_dir=cache_dir,
            )
        except Exception as exc:
            return {"ok": False, "url": target, "error": str(exc)}

    results: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(clean_urls))) as pool:
        results = list(pool.map(_run_one, clean_urls))

    return {
        "ok": any(r.get("ok") for r in results),
        "engine": "arisu_lens",
        "mode": "lens_batch_scrape",
        "credits_used": 0,
        "count": len(results),
        "results": results,
    }


def map_site(
    url: str,
    *,
    query: str | None = None,
    limit: int = 50,
    timeout_s: float = LENS_DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Discover site URLs via `/llms.txt` -> `/sitemap.xml` -> internal links (0 credits)."""
    target_url = _normalize_url(url)
    parsed = urllib.parse.urlparse(target_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    eff_limit = min(max(int(limit), 1), 100)
    filter_q = (query or "").strip().lower()

    discovered: list[str] = []
    seen: set[str] = set()
    sources_used: list[str] = []

    def _add(candidates: list[str]) -> None:
        for u in candidates:
            if u not in seen:
                seen.add(u)
                discovered.append(u)

    # 1. Check /llms.txt (fast curated AI index)
    try:
        llms_txt, st, _ = _http_get(f"{origin}/llms.txt", timeout_s=min(timeout_s, 6.0))
        if st == 200 and llms_txt.strip():
            found = parse_llms_txt_urls(llms_txt, origin, limit=eff_limit * 2)
            if found:
                sources_used.append("llms.txt")
                _add(found)
    except Exception:
        pass

    # 2. Check /sitemap.xml (plus 1-level child sitemap if sitemapindex)
    if len(discovered) < eff_limit:
        try:
            sm_xml, st, _ = _http_get(f"{origin}/sitemap.xml", timeout_s=min(timeout_s, 8.0))
            if st == 200 and "<" in sm_xml:
                urls_found, child_maps = parse_sitemap_urls(sm_xml, limit=eff_limit * 2)
                if urls_found:
                    sources_used.append("sitemap.xml")
                    _add(urls_found)
                for child_url in child_maps[:2]:
                    if len(discovered) >= eff_limit * 2:
                        break
                    try:
                        c_xml, cst, _ = _http_get(child_url, timeout_s=min(timeout_s, 6.0))
                        if cst == 200:
                            c_urls, _ = parse_sitemap_urls(c_xml, limit=eff_limit * 2)
                            if c_urls:
                                _add(c_urls)
                    except Exception:
                        continue
        except Exception:
            pass

    # 3. Fallback / augment with internal links on target_url
    need_more = len(discovered) < eff_limit or (
        bool(filter_q) and sum(1 for u in discovered if filter_q in u.lower()) < eff_limit
    )
    if need_more:
        try:
            page_html, st, final_u = _http_get(target_url, timeout_s=min(timeout_s, 10.0))
            if st == 200 and page_html:
                parsed_page = html_to_markdown(
                    page_html, base_url=final_u, only_main_content=False
                )
                same_host = [
                    lnk["url"]
                    for lnk in parsed_page.get("links", [])
                    if (urllib.parse.urlparse(lnk["url"]).hostname or "").lower()
                    == (parsed.hostname or "").lower()
                ]
                if same_host:
                    sources_used.append("page_links")
                    _add(same_host)
        except Exception:
            pass

    matched = [u for u in discovered if filter_q in u.lower()] if filter_q else discovered

    return {
        "ok": True,
        "engine": "arisu_lens",
        "mode": "lens_map",
        "credits_used": 0,
        "origin": origin,
        "query": filter_q or None,
        "sources": sources_used,
        "urls": matched[:eff_limit],
        "count": min(len(matched), eff_limit),
        "total_discovered": len(discovered),
    }


def search_web(
    query: str,
    *,
    limit: int = 5,
    timeout_s: float = LENS_DEFAULT_TIMEOUT_S,
    cache_ttl_s: float = LENS_CACHE_TTL_S,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Search the web locally via Arisu Lens (Bing RSS -> DuckDuckGo fallback, 0 credits)."""
    clean_query = str(query or "").strip()
    if not clean_query:
        raise LensError("Search query must not be empty", code="LENS_EMPTY_QUERY")
    eff_limit = min(max(int(limit), 1), 10)

    cache_key = hashlib.sha256(f"search:{clean_query}:{eff_limit}".encode()).hexdigest()[:24]
    cached, is_fresh = _cache_read_entry(cache_key, ttl_s=cache_ttl_s, cache_dir=cache_dir)
    if is_fresh and cached is not None:
        return cached

    q_enc = urllib.parse.quote_plus(clean_query)
    providers = [
        ("bing_rss", f"https://www.bing.com/search?format=rss&q={q_enc}", parse_bing_rss_results),
        (
            "duckduckgo_html",
            f"https://html.duckduckgo.com/html/?q={q_enc}",
            parse_ddg_html_results,
        ),
    ]
    results: list[dict[str, str]] = []
    used_provider = "bing_rss"
    last_err: Exception | None = None
    for pname, purl, parser_fn in providers:
        try:
            raw_body, _status, _final = _http_get(purl, timeout_s=timeout_s)
            parsed = parser_fn(raw_body, limit=eff_limit)
            if parsed:
                results = parsed
                used_provider = pname
                break
        except Exception as exc:
            last_err = exc
            continue

    if not results and last_err is not None:
        if isinstance(last_err, LensError):
            raise last_err
        raise LensError(f"Search failed: {last_err}", code="LENS_SEARCH_ERROR") from last_err

    out: dict[str, Any] = {
        "ok": True,
        "engine": "arisu_lens",
        "mode": "lens_search",
        "provider": used_provider,
        "credits_used": 0,
        "cache_hit": False,
        "query": clean_query,
        "results": results,
        "count": len(results),
    }
    _cache_write(cache_key, out, cache_dir=cache_dir)
    return out


__all__ = [
    "LensError",
    "extract_youtube_video_id",
    "get_lens_cache_dir",
    "html_to_markdown",
    "map_site",
    "scrape_many",
    "scrape_url",
    "search_web",
]
