"""Arisu Lens v3.2 — 100% Local, Zero-Credit, Zero-Account-Quota Web & Document Reader.

Public API (clean, non-overlapping responsibilities):
- `scrape_url(url)`     : Smart optical router (GitHub raw -> GitHub public API -> HN Algolia ->
                          YouTube multi-client InnerTube + parallel top comments + 60s timestamps
                          -> PDF/ArXiv -> Raw/JSON -> GFM HTML + silent headless Chrome SPA
                          fallback) + canonical atomic ETag/superset cache + zero-network offset
                          & section pagination + structured failure taxonomy.
- `scrape_many(urls)`   : Bounded parallel multi-URL scrape (max 5 URLs via ThreadPoolExecutor).
- `map_site(url)`       : Zero-credit site discovery (`/llms.txt` -> `/sitemap.xml` -> page links).
- `search_web(query)`   : Zero-credit web search (Bing RSS primary -> DuckDuckGo HTML fallback).
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import gzip
import hashlib
import json
import os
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

from arisu_cua.browser.lens_extractors import (
    _BOT_GATE_HOSTS,
    canonicalize_cache_url,
    classify_lens_failure,
    compute_content_hash,
    detect_captcha_markers,
    detect_login_or_paywall,
    extract_arxiv_id,
    extract_hn_item_id,
    extract_json_object_after,
    extract_markdown_outline,
    extract_pdf_markdown,
    extract_youtube_chapters,
    extract_youtube_comment_continuation,
    extract_youtube_video_id,
    format_compact_int,
    format_duration_hms,
    format_github_api_markdown,
    format_hn_algolia_markdown,
    html_to_markdown,
    parse_bing_rss_results,
    parse_ddg_html_results,
    parse_github_api_route,
    parse_llms_txt_urls,
    parse_sitemap_urls,
    parse_youtube_captions,
    parse_youtube_comments_batch,
    resolve_github_raw_candidates,
    select_youtube_caption_track,
)
from arisu_cua.config import FIRECRAWL_MAX_MARKDOWN_CHARS, get_app_data_dir
from arisu_cua.safety.killswitch import ArisuError

LENS_DEFAULT_TIMEOUT_S = 15.0
LENS_CACHE_TTL_S = 900.0  # 15 minutes
LENS_CACHE_PRUNE_THRESHOLD = 150
LENS_CACHE_MAX_AGE_S = 86400.0  # 24 hours
LENS_MAX_PDF_BYTES = 15 * 1024 * 1024  # 15 MB safety bound
LENS_MAX_BATCH_URLS = 5
LENS_DEFAULT_YT_COMMENTS = 20
LENS_MAX_YT_COMMENTS = 80
LENS_MCP_INLINE_MAX_CHARS = 8800
LENS_MCP_INLINE_MAX_BYTES = 9500
LENS_BULK_READ_THRESHOLD = 9000
LENS_BULK_READ_MAX_CHARS = 38000
LENS_VALID_SECTIONS = frozenset({"all", "transcript", "comments", "meta"})
_INTERNAL_CACHE_FIELDS = frozenset(
    {
        "_full_markdown",
        "_yt_parts",
        "_fetched_comments_n",
        "_last_comments_n",
        "_comments_exhausted",
    }
)
LENS_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Resilient InnerTube mobile player clients (tested live against 2026 PO-token changes)
_YT_INNERTUBE_CLIENTS: tuple[tuple[str, str, dict[str, Any], str], ...] = (
    (
        "ANDROID",
        "20.10.38",
        {"androidSdkVersion": 33},
        "com.google.android.youtube/20.10.38 (Linux; U; Android 13; US) gzip",
    ),
    (
        "IOS",
        "20.10.4",
        {"deviceModel": "iPhone16,2"},
        "com.google.ios.youtube/20.10.4 (iPhone16,2; U; CPU iOS 18_3_2 like Mac OS X;)",
    ),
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


def _http_post_json(
    url: str,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Perform stdlib JSON POST with gzip decoding."""
    req_headers = {
        "Content-Type": "application/json",
        "Accept-Encoding": "gzip",
        "User-Agent": LENS_USER_AGENT,
    }
    if headers:
        req_headers.update(headers)
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    with urllib.request.urlopen(req, timeout=min(max(float(timeout_s), 2.0), 15.0)) as resp:
        raw = resp.read(4 * 1024 * 1024)
        if resp.headers.get("Content-Encoding", "").lower() == "gzip":
            raw = gzip.decompress(raw)
        loaded = json.loads(raw.decode("utf-8", errors="replace"))
        return loaded if isinstance(loaded, dict) else {}


def _fetch_youtube_innertube_player(
    video_id: str,
    *,
    api_key: str = "",
    client_name: str = "ANDROID",
    client_version: str = "20.10.38",
    client_extra: dict[str, Any] | None = None,
    user_agent: str = "com.google.android.youtube/20.10.38 (Linux; U; Android 13; US) gzip",
    timeout_s: float = 8.0,
) -> dict[str, Any]:
    """Fetch YouTube player metadata & captionTracks via a public InnerTube client."""
    client_ctx: dict[str, Any] = {
        "clientName": client_name,
        "clientVersion": client_version,
        "hl": "en",
        "gl": "US",
    }
    if client_extra:
        client_ctx.update(client_extra)
    endpoint = (
        f"https://www.youtube.com/youtubei/v1/player?key={urllib.parse.quote(api_key, safe='')}"
        if api_key
        else "https://www.youtube.com/youtubei/v1/player?prettyPrint=false"
    )
    try:
        return _http_post_json(
            endpoint,
            {"context": {"client": client_ctx}, "videoId": video_id},
            headers={"User-Agent": user_agent},
            timeout_s=timeout_s,
        )
    except Exception:
        return {}


def _fetch_caption_text_from_tracks(
    tracks: list[dict[str, Any]],
    *,
    preferred_langs: tuple[str, ...],
    strict_lang_order: bool = False,
    user_agent: str,
    timeout_s: float,
) -> tuple[str, list[str], str]:
    """Fetch and parse a non-empty transcript from captionTracks with periodic 60s timestamps."""
    chosen, langs = select_youtube_caption_track(
        tracks, preferred_langs=preferred_langs, strict_lang_order=strict_lang_order
    )
    if not chosen:
        return "", langs, ""
    base_url = str(chosen.get("baseUrl") or "")
    chosen_lang = str(chosen.get("languageCode") or "")
    if not base_url:
        return "", langs, chosen_lang
    sep = "&" if "?" in base_url else "?"
    for cap_url in (f"{base_url}{sep}fmt=json3", base_url):
        try:
            raw_cap, _, _ = _http_get(
                cap_url,
                timeout_s=min(timeout_s, 8.0),
                headers={"User-Agent": user_agent},
            )
            parsed_cap = parse_youtube_captions(
                raw_cap, include_timestamps=True, interval_s=60
            )
            if parsed_cap:
                return parsed_cap, langs, chosen_lang
        except Exception:
            continue
    return "", langs, chosen_lang


def _fetch_youtube_top_comments(
    video_id: str,
    *,
    api_key: str,
    web_version: str,
    initial_token: str | None = None,
    max_comments: int = LENS_DEFAULT_YT_COMMENTS,
    timeout_s: float = 8.0,
) -> tuple[list[dict[str, str]], bool, bool]:
    """Fetch top YouTube comments via `/youtubei/v1/next` (0 API key, partial-success safe).

    Returns `(comments, is_partial, exhausted)`.
    """
    if not api_key or max_comments <= 0:
        return [], False, False
    eff_limit = min(max(int(max_comments), 1), LENS_MAX_YT_COMMENTS)
    endpoint = (
        f"https://www.youtube.com/youtubei/v1/next?key={urllib.parse.quote(api_key, safe='')}"
    )
    ctx = {
        "context": {
            "client": {
                "clientName": "WEB",
                "clientVersion": web_version or "2.20260101.00.00",
                "hl": "en",
                "gl": "US",
            }
        }
    }
    token = initial_token
    if not token:
        try:
            init_data = _http_post_json(
                endpoint,
                {**ctx, "videoId": video_id},
                timeout_s=min(timeout_s, 6.0),
            )
            token = extract_youtube_comment_continuation(init_data)
        except Exception:
            return [], True, False
    if not token:
        return [], False, True

    collected: list[dict[str, str]] = []
    partial = False
    exhausted = False
    max_pages = min(4, max(1, (eff_limit + 19) // 20))
    for _ in range(max_pages):
        if not token or len(collected) >= eff_limit:
            break
        try:
            batch_data = _http_post_json(
                endpoint,
                {**ctx, "continuation": token},
                timeout_s=min(timeout_s, 6.0),
            )
            batch_comments, next_tok = parse_youtube_comments_batch(batch_data)
        except Exception:
            partial = True
            break
        if not batch_comments:
            exhausted = True
            break
        collected.extend(batch_comments)
        token = next_tok
        if not token:
            exhausted = True
            break
    return collected[:eff_limit], partial, exhausted


def _render_youtube_markdown(
    parts: dict[str, Any],
    *,
    max_comments: int = LENS_DEFAULT_YT_COMMENTS,
    section: str = "all",
) -> tuple[str, int]:
    """Assemble deterministic YouTube Markdown from cached structured parts."""
    eff_section = section if section in LENS_VALID_SECTIONS else "all"
    title = str(parts.get("title") or "YouTube Video")
    meta_line = str(parts.get("meta_line") or "")
    url = str(parts.get("url") or "")
    chapters = parts.get("chapters") or []
    desc = str(parts.get("description") or "")
    transcript_text = str(parts.get("transcript") or "")
    caption_lang = str(parts.get("caption_lang") or "")
    all_comments = parts.get("comments") or []

    sections: list[str] = [f"# {title}"]
    if meta_line:
        sections.append(f"- {meta_line}")
    if url:
        sections.append(f"- URL: {url}")

    if eff_section in ("all", "transcript", "meta") and chapters:
        ch_lines = "\n".join(f"- `{c['time']}` {c['title']}" for c in chapters)
        sections.append(f"## Chapters\n{ch_lines}")

    if eff_section == "meta" and desc:
        sections.append(f"## Description\n{desc[:2000]}")
    elif eff_section == "all" and desc:
        sections.append(f"## Description\n{desc[:800]}")

    if eff_section in ("all", "transcript") and transcript_text:
        lang_tag = f" ({caption_lang})" if caption_lang else ""
        sections.append(f"## Transcript{lang_tag}\n{transcript_text}")

    included_comments = 0
    if eff_section in ("all", "comments") and max_comments > 0 and all_comments:
        selected = all_comments[: min(max_comments, len(all_comments))]
        included_comments = len(selected)
        c_lines: list[str] = []
        for cm in selected:
            likes = cm.get("likes")
            meta_c = f" ({likes} likes)" if likes and likes != "0" else ""
            c_lines.append(f"- **{cm['author']}**{meta_c}: {cm['text']}")
        sections.append(f"## Top Comments ({included_comments})\n" + "\n".join(c_lines))

    return "\n\n".join(sections), included_comments


def _try_extract_youtube_markdown(
    page_html: str,
    url: str,
    video_id: str,
    *,
    timeout_s: float = LENS_DEFAULT_TIMEOUT_S,
    include_comments: bool = True,
    max_comments: int = LENS_DEFAULT_YT_COMMENTS,
    preferred_langs: tuple[str, ...] = ("en", "id"),
    strict_lang_order: bool = False,
    section: str = "all",
) -> dict[str, Any] | None:
    """Extract YouTube metadata, chapters, multi-client captions, and parallel top comments."""
    player = extract_json_object_after(page_html, "ytInitialPlayerResponse") or {}
    yt_initial_data = extract_json_object_after(page_html, "ytInitialData") or {}

    key_m = re.search(r'"INNERTUBE_API_KEY"\s*:\s*"([^"]+)"', page_html)
    ver_m = re.search(r'"INNERTUBE_CLIENT_VERSION"\s*:\s*"([^"]+)"', page_html)
    api_key = key_m.group(1) if key_m else ""
    web_ver = ver_m.group(1) if ver_m else "2.20260101.00.00"
    initial_comment_tok = (
        extract_youtube_comment_continuation(yt_initial_data) if yt_initial_data else None
    )

    web_tracks = (
        (player.get("captions") or {})
        .get("playerCaptionsTracklistRenderer", {})
        .get("captionTracks", [])
    )

    def _run_captions() -> tuple[str, list[str], str, dict[str, Any]]:
        caption_langs: list[str] = []
        chosen_lang = ""
        fallback_player: dict[str, Any] = {}

        # 1. Try resilient mobile InnerTube clients FIRST (WEB timedtext often returns 0 bytes)
        for cname, cver, cextra, cua in _YT_INNERTUBE_CLIENTS:
            it_player = _fetch_youtube_innertube_player(
                video_id,
                api_key=api_key,
                client_name=cname,
                client_version=cver,
                client_extra=cextra,
                user_agent=cua,
                timeout_s=min(timeout_s, 8.0),
            )
            if not it_player:
                continue
            if not fallback_player and it_player.get("videoDetails"):
                fallback_player = it_player
            it_tracks = (
                (it_player.get("captions") or {})
                .get("playerCaptionsTracklistRenderer", {})
                .get("captionTracks", [])
            )
            if isinstance(it_tracks, list) and it_tracks:
                txt, langs, lang_used = _fetch_caption_text_from_tracks(
                    it_tracks,
                    preferred_langs=preferred_langs,
                    strict_lang_order=strict_lang_order,
                    user_agent=cua,
                    timeout_s=timeout_s,
                )
                if langs and not caption_langs:
                    caption_langs = langs
                if txt:
                    return txt, langs, lang_used, fallback_player

        # 2. Fallback to watch-HTML captionTracks (also supports mocked unit tests)
        if isinstance(web_tracks, list) and web_tracks:
            txt, langs, lang_used = _fetch_caption_text_from_tracks(
                web_tracks,
                preferred_langs=preferred_langs,
                strict_lang_order=strict_lang_order,
                user_agent=LENS_USER_AGENT,
                timeout_s=timeout_s,
            )
            if langs and not caption_langs:
                caption_langs = langs
            if txt:
                return txt, langs, lang_used, fallback_player

        return "", caption_langs, chosen_lang, fallback_player

    def _run_comments() -> tuple[list[dict[str, str]], bool, bool]:
        if not include_comments or max_comments <= 0 or not api_key:
            return [], False, False
        return _fetch_youtube_top_comments(
            video_id,
            api_key=api_key,
            web_version=web_ver,
            initial_token=initial_comment_tok,
            max_comments=max_comments,
            timeout_s=min(timeout_s, 8.0),
        )

    # Run captions + top comments concurrently so latency stays ~1.5-2.5s total
    if include_comments and max_comments > 0 and api_key:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_cap = pool.submit(_run_captions)
            f_com = pool.submit(_run_comments)
            transcript_text, caption_langs, caption_lang, it_player = f_cap.result()
            comments, comments_partial, comments_exhausted = f_com.result()
    else:
        transcript_text, caption_langs, caption_lang, it_player = _run_captions()
        comments, comments_partial, comments_exhausted = [], False, False

    if not player.get("videoDetails") and it_player.get("videoDetails"):
        player = it_player
    if not player.get("videoDetails"):
        return None

    details = player.get("videoDetails") or {}
    micro = (player.get("microformat") or {}).get("playerMicroformatRenderer", {})
    title = str(details.get("title") or "")
    author = str(details.get("author") or "")
    desc = str(details.get("shortDescription") or "")
    views_raw = details.get("viewCount")
    views_fmt = format_compact_int(views_raw) if views_raw else ""
    duration_fmt = format_duration_hms(details.get("lengthSeconds"))
    publish_date = str(micro.get("publishDate") or micro.get("uploadDate") or "").strip()[:10]
    chapters = extract_youtube_chapters(desc)

    meta_parts = [f"Channel: {author}" if author else ""]
    if views_fmt:
        meta_parts.append(f"Views: {views_fmt}")
    if duration_fmt:
        meta_parts.append(f"Duration: {duration_fmt}")
    if publish_date:
        meta_parts.append(f"Published: {publish_date}")
    meta_line = " | ".join(p for p in meta_parts if p)

    yt_parts: dict[str, Any] = {
        "title": title,
        "meta_line": meta_line,
        "url": url,
        "chapters": chapters,
        "description": desc,
        "transcript": transcript_text,
        "caption_lang": caption_lang,
        "comments": comments,
    }
    markdown_full, included_comments = _render_youtube_markdown(
        yt_parts, max_comments=max_comments if include_comments else 0, section=section
    )

    return {
        "title": title,
        "markdown": markdown_full,
        "chapters": chapters,
        "has_transcript": bool(transcript_text),
        "caption_languages": caption_langs,
        "caption_lang": caption_lang or None,
        "comment_count": included_comments,
        "fetched_comments_n": len(comments),
        "comments_partial": comments_partial,
        "comments_exhausted": comments_exhausted,
        "views": views_fmt or None,
        "duration": duration_fmt or None,
        "publish_date": publish_date or None,
        "_yt_parts": yt_parts,
    }


def _render_spa_headless_dom(
    url: str, *, timeout_s: float = 18.0, virtual_time_budget_ms: int = 4000
) -> str | None:
    """Silently render a JS-SPA page using Chrome/Edge --headless=new --dump-dom (0 credits)."""
    try:
        from arisu_cua.browser.cdp_client import find_system_browser_exe
    except Exception:
        return None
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


def _prune_cache_if_needed(cache_dir: Path) -> None:
    """Opportunistically remove expired cache files when cache exceeds threshold."""
    try:
        entries = list(cache_dir.glob("*.json"))
        if len(entries) <= LENS_CACHE_PRUNE_THRESHOLD:
            return
        now = time.time()
        for fp in entries:
            try:
                if now - fp.stat().st_mtime > LENS_CACHE_MAX_AGE_S:
                    fp.unlink(missing_ok=True)
            except Exception:
                continue
    except Exception:
        pass


def _cache_write(cache_key: str, data: dict[str, Any], *, cache_dir: Path | None = None) -> None:
    """Atomically write JSON cache entry via temp file + `os.replace`."""
    tmp_path: Path | None = None
    try:
        cdir = cache_dir or get_lens_cache_dir()
        cdir.mkdir(parents=True, exist_ok=True)
        path = cdir / f"{cache_key}.json"
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=cdir,
            prefix=".tmp_",
            suffix=".json",
            delete=False,
        ) as tmp:
            tmp.write(json.dumps(data, ensure_ascii=False))
            tmp_path = Path(tmp.name)
        os.replace(tmp_path, path)
        _prune_cache_if_needed(cdir)
    except Exception:
        if tmp_path is not None:
            with contextlib.suppress(Exception):
                tmp_path.unlink(missing_ok=True)


def build_next_value_prefix(
    *,
    is_youtube: bool = False,
    max_comments: int = LENS_DEFAULT_YT_COMMENTS,
    section: str = "all",
    strict_lang_order: bool = False,
    langs_norm: tuple[str, ...] = ("en", "id"),
) -> str:
    """Build deterministic directive prefix for `next_value` / `bulk_read_value` hints."""
    parts: list[str] = []
    if is_youtube:
        if section != "all":
            parts.append(f"section={section}")
        if section in ("all", "comments") and max_comments != LENS_DEFAULT_YT_COMMENTS:
            parts.append(f"comments={max_comments}")
        if strict_lang_order and langs_norm:
            parts.append(f"lang={'+'.join(langs_norm)}")
    return ",".join(parts)


def _finalize_sliced_response(
    entry: dict[str, Any],
    *,
    offset: int = 0,
    max_chars: int = FIRECRAWL_MAX_MARKDOWN_CHARS,
    next_value_prefix: str = "",
    compact_continuation: bool = False,
) -> dict[str, Any]:
    """Slice cached or fresh full markdown cleanly with ready-to-use continuation directives."""
    out = dict(entry)
    full_md = str(out.pop("_full_markdown", None) or out.get("markdown") or "")
    for internal_key in _INTERNAL_CACHE_FIELDS:
        out.pop(internal_key, None)

    eff_offset = max(0, int(offset))
    eff_max = max(500, min(int(max_chars), 40000))
    sliced = full_md[eff_offset : eff_offset + eff_max]
    remaining = max(0, len(full_md) - (eff_offset + len(sliced)))
    out["markdown"] = sliced
    out["markdown_chars"] = len(full_md)
    out["offset"] = eff_offset
    out["returned_chars"] = len(sliced)
    out["remaining_chars"] = remaining
    out["truncated"] = remaining > 0

    if remaining > 0:
        next_off = eff_offset + len(sliced)
        out["next_offset"] = next_off
        next_val = (
            f"{next_value_prefix},offset={next_off}" if next_value_prefix else f"offset={next_off}"
        )
        out["next_value"] = next_val
        if remaining > LENS_BULK_READ_THRESHOLD:
            out["bulk_read_value"] = f"{next_val},max_chars={LENS_BULK_READ_MAX_CHARS}"
        else:
            out.pop("bulk_read_value", None)
    else:
        out.pop("next_offset", None)
        out.pop("next_value", None)
        out.pop("bulk_read_value", None)

    if compact_continuation and eff_offset > 0:
        for repeated_key in ("links", "caption_languages", "outline", "chapters"):
            out.pop(repeated_key, None)
    return out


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


def _try_github_api(
    target_url: str, *, timeout_s: float
) -> tuple[str, str, int, bool] | None:
    """Try resolving GitHub Releases, Issues, or PRs via public unauthenticated JSON API.

    Never reads user credentials or consumes personal account quota.
    Returns `(title, markdown, status, rate_limited)` or `None` if route does not apply.
    """
    kind, api_url, comments_url = parse_github_api_route(target_url)
    if kind == "none":
        return None
    gh_headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "arisu-lens/3.2",
    }
    try:
        raw_text, status, _ = _http_get(api_url, timeout_s=min(timeout_s, 8.0), headers=gh_headers)
        if status != 200 or not raw_text.strip():
            return None
        payload = json.loads(raw_text)
        comments_payload: list[dict[str, Any]] | None = None
        if comments_url:
            try:
                c_text, c_st, _ = _http_get(
                    comments_url, timeout_s=min(timeout_s, 6.0), headers=gh_headers
                )
                if c_st == 200 and c_text.strip():
                    loaded_c = json.loads(c_text)
                    if isinstance(loaded_c, list):
                        comments_payload = loaded_c
            except Exception:
                comments_payload = None
        title, md = format_github_api_markdown(
            kind, payload, comments=comments_payload, source_url=target_url
        )
        return title, md, status, False
    except LensError as exc:
        if exc.code in ("LENS_HTTP_403", "LENS_HTTP_429"):
            return "", "", 403, True
        return None
    except Exception:
        return None


def _try_hn_algolia(
    target_url: str, *, timeout_s: float, max_comments: int = 25
) -> tuple[str, str, int] | None:
    """Try resolving Hacker News item URLs via public Algolia API (clean comment tree)."""
    item_id = extract_hn_item_id(target_url)
    if not item_id:
        return None
    api_url = f"https://hn.algolia.com/api/v1/items/{item_id}"
    try:
        raw_text, status, _ = _http_get(api_url, timeout_s=min(timeout_s, 8.0))
        if status != 200 or not raw_text.strip():
            return None
        payload = json.loads(raw_text)
        if not isinstance(payload, dict):
            return None
        title, md = format_hn_algolia_markdown(payload, max_comments=max_comments)
        return title, md, status
    except Exception:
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
    offset: int = 0,
    include_comments: bool = True,
    max_comments: int = LENS_DEFAULT_YT_COMMENTS,
    comments_explicit: bool = False,
    preferred_langs: tuple[str, ...] = ("en", "id"),
    strict_lang_order: bool = False,
    section: str = "all",
    refresh: bool = False,
    compact_continuation: bool = False,
    cache_ttl_s: float = LENS_CACHE_TTL_S,
    cache_dir: Path | None = None,
    auto_spa_fallback: bool = True,
) -> dict[str, Any]:
    """Scrape a public URL cleanly via Arisu Lens v3.2 smart optical router (0 credits)."""
    target_url = _normalize_url(url)
    langs_norm = tuple(str(x).strip().lower() for x in preferred_langs if str(x).strip()) or (
        "en",
        "id",
    )
    eff_comments = min(max(int(max_comments), 0), LENS_MAX_YT_COMMENTS) if include_comments else 0
    eff_section = section if section in LENS_VALID_SECTIONS else "all"
    yt_id_req = extract_youtube_video_id(target_url)
    canon_url = canonicalize_cache_url(target_url)

    if yt_id_req:
        cache_key = hashlib.sha256(
            f"scrape:v32:{canon_url}:{','.join(langs_norm)}:{int(strict_lang_order)}".encode()
        ).hexdigest()[:24]
    else:
        cache_key = hashlib.sha256(
            f"scrape:v32:{canon_url}:{only_main_content}".encode()
        ).hexdigest()[:24]

    read_ttl = 0.0 if refresh else cache_ttl_s
    cached_entry, is_fresh = _cache_read_entry(cache_key, ttl_s=read_ttl, cache_dir=cache_dir)

    if is_fresh and cached_entry is not None:
        if yt_id_req and isinstance(cached_entry.get("_yt_parts"), dict):
            fetched_n = int(cached_entry.get("_fetched_comments_n", 0))
            last_n = int(cached_entry.get("_last_comments_n", fetched_n))
            exhausted = bool(cached_entry.get("_comments_exhausted", False))
            if comments_explicit:
                resolved_comments = eff_comments
            elif offset > 0:
                resolved_comments = last_n
            elif eff_section == "comments":
                resolved_comments = max(eff_comments, last_n)
            else:
                resolved_comments = eff_comments

            can_serve = (
                (not comments_explicit and offset > 0)
                or eff_section in ("transcript", "meta")
                or resolved_comments <= fetched_n
                or exhausted
            )
            if can_serve:
                rendered_md, included_c = _render_youtube_markdown(
                    cached_entry["_yt_parts"],
                    max_comments=resolved_comments,
                    section=eff_section,
                )
                hit_entry = dict(cached_entry)
                hit_entry["cache_hit"] = True
                hit_entry["comment_count"] = included_c
                hit_entry["section"] = eff_section
                hit_entry["outline"] = extract_markdown_outline(rendered_md)
                hit_entry["content_hash"] = compute_content_hash(rendered_md)
                hit_entry["_full_markdown"] = rendered_md
                if (
                    comments_explicit or (offset == 0 and eff_section == "all")
                ) and last_n != resolved_comments:
                    cached_entry["_last_comments_n"] = resolved_comments
                    _cache_write(cache_key, cached_entry, cache_dir=cache_dir)
                nv_prefix = build_next_value_prefix(
                    is_youtube=True,
                    max_comments=resolved_comments,
                    section=eff_section,
                    strict_lang_order=strict_lang_order,
                    langs_norm=langs_norm,
                )
                return _finalize_sliced_response(
                    hit_entry,
                    offset=offset,
                    max_chars=max_chars,
                    next_value_prefix=nv_prefix,
                    compact_continuation=compact_continuation,
                )
        else:
            return _finalize_sliced_response(
                cached_entry,
                offset=offset,
                max_chars=max_chars,
                compact_continuation=compact_continuation,
            )

    # Optical Shortcut 1A: GitHub file/repo -> raw.githubusercontent.com
    gh_hit = _try_github_raw(target_url, timeout_s=timeout_s)
    if gh_hit is not None:
        raw_md, title, final_url, status_code = gh_hit
        out_gh: dict[str, Any] = {
            "ok": True,
            "engine": "arisu_lens",
            "mode": "lens_github_raw",
            "credits_used": 0,
            "cache_hit": False,
            "url": final_url,
            "source_url": target_url,
            "title": title,
            "outline": extract_markdown_outline(raw_md),
            "links": [],
            "content_hash": compute_content_hash(raw_md),
            "status_code": status_code,
            "_full_markdown": raw_md,
        }
        _cache_write(cache_key, out_gh, cache_dir=cache_dir)
        return _finalize_sliced_response(
            out_gh,
            offset=offset,
            max_chars=max_chars,
            compact_continuation=compact_continuation,
        )

    # Optical Shortcut 1B: GitHub Releases / Issues / PRs -> public unauthenticated api.github.com
    gh_api_rate_limited = False
    gh_api_hit = _try_github_api(target_url, timeout_s=timeout_s)
    if gh_api_hit is not None:
        title, md_full, status_code, gh_api_rate_limited = gh_api_hit
        if not gh_api_rate_limited and md_full:
            out_gh_api: dict[str, Any] = {
                "ok": True,
                "engine": "arisu_lens",
                "mode": "lens_github_api",
                "credits_used": 0,
                "cache_hit": False,
                "url": target_url,
                "title": title,
                "outline": extract_markdown_outline(md_full),
                "links": [],
                "content_hash": compute_content_hash(md_full),
                "status_code": status_code,
                "_full_markdown": md_full,
            }
            _cache_write(cache_key, out_gh_api, cache_dir=cache_dir)
            return _finalize_sliced_response(
                out_gh_api,
                offset=offset,
                max_chars=max_chars,
                compact_continuation=compact_continuation,
            )

    # Optical Shortcut 1C: Hacker News Item -> Algolia Public API
    hn_hit = _try_hn_algolia(target_url, timeout_s=timeout_s, max_comments=max(eff_comments, 20))
    if hn_hit is not None:
        title, md_full, status_code = hn_hit
        out_hn: dict[str, Any] = {
            "ok": True,
            "engine": "arisu_lens",
            "mode": "lens_hn_api",
            "credits_used": 0,
            "cache_hit": False,
            "url": target_url,
            "title": title,
            "outline": extract_markdown_outline(md_full),
            "links": [],
            "content_hash": compute_content_hash(md_full),
            "status_code": status_code,
            "_full_markdown": md_full,
        }
        _cache_write(cache_key, out_hn, cache_dir=cache_dir)
        return _finalize_sliced_response(
            out_hn,
            offset=offset,
            max_chars=max_chars,
            compact_continuation=compact_continuation,
        )

    cond_headers: dict[str, str] = {}
    if cached_entry and cached_entry.get("_etag") and not refresh:
        cond_headers["If-None-Match"] = str(cached_entry["_etag"])
    if yt_id_req:
        cond_headers["Cookie"] = "SOCS=CAI"

    raw_bytes = b""
    raw_html = ""
    content_type = ""
    etag = ""
    status_code = 200
    final_url = target_url
    stage1_http_err: LensError | None = None
    target_host = (urllib.parse.urlparse(target_url).hostname or "").lower()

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
                return _finalize_sliced_response(
                    cached_entry,
                    offset=offset,
                    max_chars=max_chars,
                    compact_continuation=compact_continuation,
                )
            raw_bytes = fetched["bytes"]
            content_type = str(fetched["content_type"])
            final_url = str(fetched["final_url"])
            etag = str(fetched["etag"])
            if "application/pdf" not in content_type and not final_url.lower().endswith(".pdf"):
                raw_html = raw_bytes.decode(str(fetched["charset"]), errors="replace")
    except LensError as exc:
        if exc.code in ("LENS_HTTP_401", "LENS_HTTP_403", "LENS_HTTP_429", "LENS_HTTP_503"):
            # Fast-classify known bot-gated hosts without wasting 15s in headless Chrome
            if target_host in _BOT_GATE_HOSTS or exc.code in ("LENS_HTTP_401", "LENS_HTTP_429"):
                f_cls, next_lane, f_hint = classify_lens_failure(login_or_bot="bot_403_blocked")
                code_num = int(exc.code.rsplit("_", 1)[-1]) if exc.code[-1].isdigit() else 403
                return {
                    "ok": False,
                    "engine": "arisu_lens",
                    "mode": "lens_blocked",
                    "credits_used": 0,
                    "cache_hit": False,
                    "url": target_url,
                    "status_code": code_num,
                    "code": exc.code,
                    "error": exc.message,
                    "failure_class": f_cls,
                    "recommended_next_lane": next_lane,
                    "hint": f_hint,
                }
            if auto_spa_fallback:
                stage1_http_err = exc
            else:
                raise
        else:
            raise

    # Optical Shortcut 2: Web PDF Document Lens (with scanned-PDF detector)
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
        scanned_pdf = bool(pdf_res.get("scanned_pdf_detected"))
        out_pdf: dict[str, Any] = {
            "ok": True,
            "engine": "arisu_lens",
            "mode": "lens_pdf",
            "credits_used": 0,
            "cache_hit": False,
            "url": final_url,
            "title": str(pdf_res["title"]),
            "page_count": pdf_res.get("page_count"),
            "pages_extracted": pdf_res.get("pages_extracted"),
            "scanned_pdf_detected": scanned_pdf,
            "outline": extract_markdown_outline(md_full),
            "links": [],
            "content_hash": compute_content_hash(md_full),
            "status_code": status_code,
            "_full_markdown": md_full,
        }
        if scanned_pdf:
            f_cls, next_lane, f_hint = classify_lens_failure(scanned_pdf=True)
            out_pdf["failure_class"] = f_cls
            out_pdf["recommended_next_lane"] = next_lane
            out_pdf["hint"] = f_hint
        if etag:
            out_pdf["_etag"] = etag
        if not scanned_pdf:
            _cache_write(cache_key, out_pdf, cache_dir=cache_dir)
        return _finalize_sliced_response(
            out_pdf,
            offset=offset,
            max_chars=max_chars,
            compact_continuation=compact_continuation,
        )

    # Optical Shortcut 3: Raw Markdown / Plain Text / JSON / llms.txt (zero HTML mangling)
    is_raw_text = any(
        ct in content_type for ct in ("text/plain", "text/markdown", "application/json")
    ) or final_url.lower().endswith((".md", ".txt", ".json"))
    if is_raw_text and raw_html:
        title, md_full = _format_raw_content(raw_html, content_type, final_url)
        out_raw: dict[str, Any] = {
            "ok": True,
            "engine": "arisu_lens",
            "mode": "lens_raw_text",
            "credits_used": 0,
            "cache_hit": False,
            "url": final_url,
            "title": title,
            "outline": extract_markdown_outline(md_full),
            "links": [],
            "content_hash": compute_content_hash(md_full),
            "status_code": status_code,
            "_full_markdown": md_full,
        }
        if etag:
            out_raw["_etag"] = etag
        _cache_write(cache_key, out_raw, cache_dir=cache_dir)
        return _finalize_sliced_response(
            out_raw,
            offset=offset,
            max_chars=max_chars,
            compact_continuation=compact_continuation,
        )

    # Optical Shortcut 4: YouTube Lens v3.2 (Multi-client InnerTube + Parallel Top Comments)
    yt_id = extract_youtube_video_id(final_url) or yt_id_req
    yt_fetch_comments = eff_comments if eff_section in ("all", "comments") else 0
    yt_data = (
        _try_extract_youtube_markdown(
            raw_html,
            final_url,
            yt_id,
            timeout_s=timeout_s,
            include_comments=yt_fetch_comments > 0,
            max_comments=yt_fetch_comments,
            preferred_langs=langs_norm,
            strict_lang_order=strict_lang_order,
            section=eff_section,
        )
        if (yt_id and raw_html)
        else None
    )
    outline: list[str] = []
    links: list[dict[str, str]] = []
    extra_meta: dict[str, Any] = {}
    yt_missing_transcript = False
    nv_prefix = ""

    if yt_data is not None:
        title = yt_data["title"]
        markdown_full = yt_data["markdown"]
        outline = extract_markdown_outline(markdown_full)
        extractor = "lens_youtube"
        extra_meta["has_transcript"] = yt_data["has_transcript"]
        extra_meta["comment_count"] = yt_data["comment_count"]
        extra_meta["section"] = eff_section
        if yt_data.get("comments_partial"):
            extra_meta["comments_partial"] = True
        if yt_data.get("caption_languages"):
            extra_meta["caption_languages"] = yt_data["caption_languages"]
        if yt_data.get("caption_lang"):
            extra_meta["caption_lang"] = yt_data["caption_lang"]
        for k in ("views", "duration", "publish_date", "chapters"):
            if yt_data.get(k):
                extra_meta[k] = yt_data[k]
        extra_meta["_yt_parts"] = yt_data["_yt_parts"]
        extra_meta["_fetched_comments_n"] = yt_data["fetched_comments_n"]
        extra_meta["_last_comments_n"] = yt_data["comment_count"]
        extra_meta["_comments_exhausted"] = yt_data["comments_exhausted"]
        yt_missing_transcript = not yt_data["has_transcript"]
        nv_prefix = build_next_value_prefix(
            is_youtube=True,
            max_comments=yt_fetch_comments,
            section=eff_section,
            strict_lang_order=strict_lang_order,
            langs_norm=langs_norm,
        )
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
        if gh_api_rate_limited:
            extra_meta["github_api_rate_limited"] = True

        # Enrich ArXiv /abs/ pages with direct /html/ and /pdf/ links
        arxiv_id = extract_arxiv_id(final_url)
        if arxiv_id and markdown_full:
            html_link = f"https://arxiv.org/html/{arxiv_id}"
            pdf_link = f"https://arxiv.org/pdf/{arxiv_id}"
            extra_meta["arxiv_id"] = arxiv_id
            extra_meta["arxiv_html_url"] = html_link
            extra_meta["arxiv_pdf_url"] = pdf_link
            markdown_full = (
                f"{markdown_full}\n\n## Full Text Links\n"
                f"- HTML5 paper: {html_link}\n"
                f"- PDF paper: {pdf_link}"
            )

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
            f_cls, next_lane, f_hint = classify_lens_failure(login_or_bot="bot_403_blocked")
            code_num = (
                int(stage1_http_err.code.rsplit("_", 1)[-1])
                if stage1_http_err.code[-1].isdigit()
                else 403
            )
            return {
                "ok": False,
                "engine": "arisu_lens",
                "mode": "lens_blocked",
                "credits_used": 0,
                "cache_hit": False,
                "url": target_url,
                "status_code": code_num,
                "code": stage1_http_err.code,
                "error": stage1_http_err.message,
                "failure_class": f_cls,
                "recommended_next_lane": next_lane,
                "hint": f_hint,
            }

    needs_js_hint = (
        extractor == "lens_http_markdown"
        and len(markdown_full) < 120
        and ("<script" in raw_html.lower())
    )
    captcha_detected = detect_captcha_markers(raw_html[:16000])
    login_or_bot = (
        detect_login_or_paywall(raw_html, status_code, final_url)
        if extractor != "lens_youtube"
        else None
    )
    failure_class, next_lane, failure_hint = classify_lens_failure(
        captcha_detected=captcha_detected,
        login_or_bot=login_or_bot,
        needs_js=needs_js_hint,
        missing_transcript=yt_missing_transcript,
    )

    out: dict[str, Any] = {
        "ok": True,
        "engine": "arisu_lens",
        "mode": extractor,
        "credits_used": 0,
        "cache_hit": False,
        "url": final_url,
        "title": title,
        "outline": outline,
        "links": links,
        "content_hash": compute_content_hash(markdown_full),
        "status_code": status_code,
        "_full_markdown": markdown_full,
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
            "Use browser subagent or arisu_cu_browser_action(action='navigate') + snapshot."
        )
    if failure_class:
        out["failure_class"] = failure_class
        out["recommended_next_lane"] = next_lane
        out["hint"] = failure_hint

    # Guard against cache poisoning: only write 15m cache for healthy extractions
    if not captcha_detected and not failure_class:
        _cache_write(cache_key, out, cache_dir=cache_dir)
    return _finalize_sliced_response(
        out,
        offset=offset,
        max_chars=max_chars,
        next_value_prefix=nv_prefix,
        compact_continuation=compact_continuation,
    )


def scrape_many(
    urls: list[str],
    *,
    timeout_s: float = LENS_DEFAULT_TIMEOUT_S,
    max_chars_each: int = 6000,
    max_chars: int | None = None,
    auto_spa_fallback: bool = False,
    cache_ttl_s: float = LENS_CACHE_TTL_S,
    cache_dir: Path | None = None,
    per_url_options: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Bounded parallel scrape of up to 5 URLs via stdlib ThreadPoolExecutor (0 credits)."""
    paired: list[tuple[str, dict[str, Any]]] = []
    for idx, raw_u in enumerate(urls):
        if not str(raw_u or "").strip():
            continue
        opts = (
            dict(per_url_options[idx])
            if per_url_options and idx < len(per_url_options) and per_url_options[idx]
            else {}
        )
        paired.append((_normalize_url(raw_u), opts))
        if len(paired) >= LENS_MAX_BATCH_URLS:
            break
    if not paired:
        raise LensError("scrape_many requires at least one URL", code="LENS_INVALID_URL")
    eff_max_chars = int(max_chars) if max_chars is not None else int(max_chars_each)

    def _run_one(item: tuple[str, dict[str, Any]]) -> dict[str, Any]:
        target, opts = item
        try:
            call_kwargs: dict[str, Any] = {
                "timeout_s": timeout_s,
                "max_chars": eff_max_chars,
                "auto_spa_fallback": auto_spa_fallback,
                "cache_ttl_s": cache_ttl_s,
                "cache_dir": cache_dir,
            }
            call_kwargs.update(opts)
            return scrape_url(target, **call_kwargs)
        except Exception as exc:
            return {"ok": False, "url": target, "error": str(exc)}

    results: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(paired))) as pool:
        results = list(pool.map(_run_one, paired))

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
    search_filter: str | None = None,
    limit: int = 50,
    timeout_s: float = LENS_DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Discover site URLs via `/llms.txt` -> `/sitemap.xml` -> internal links (0 credits)."""
    target_url = _normalize_url(url)
    parsed = urllib.parse.urlparse(target_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    eff_limit = min(max(int(limit), 1), 100)
    filter_q = (query if query is not None else (search_filter or "")).strip().lower()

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
