"""Arisu Lens v3 (0-credit) bridge + deterministic Radar Digest formatter."""

from __future__ import annotations

import asyncio
import importlib
from typing import Any

from arisu_flow.connectors.base import ConnectorContext, ConnectorRegistry


def is_arisu_lens_available() -> bool:
    try:
        importlib.import_module("arisu_cua.browser.lens_engine")
        return True
    except Exception:
        return False


def _import_lens_engine():
    try:
        return importlib.import_module("arisu_cua.browser.lens_engine")
    except Exception as exc:
        raise RuntimeError(
            "Arisu Lens requires the optional `arisu-cua` package "
            "(install with `uv sync --extra cua` or `pip install arisu-flow[cua]`)."
        ) from exc


async def lens_scrape(params: dict[str, Any], ctx: ConnectorContext) -> dict[str, Any]:
    url = str(params.get("url") or "").strip()
    if not url:
        raise ValueError("arisu_lens.scrape requires non-empty 'url'")
    lens = _import_lens_engine()
    kwargs: dict[str, Any] = {
        "timeout_s": float(params.get("timeout_s", 15.0)),
        "only_main_content": bool(params.get("only_main_content", True)),
        "max_chars": int(params.get("max_chars", 8000)),
        "auto_spa_fallback": bool(params.get("auto_spa_fallback", True)),
    }
    if "cache_ttl_s" in params:
        kwargs["cache_ttl_s"] = float(params["cache_ttl_s"])
    if "offset" in params:
        kwargs["offset"] = int(params["offset"])
    if "include_comments" in params:
        kwargs["include_comments"] = bool(params["include_comments"])
    if "max_comments" in params:
        kwargs["max_comments"] = int(params["max_comments"])
        kwargs["comments_explicit"] = True
    if "section" in params and params["section"]:
        kwargs["section"] = str(params["section"]).strip().lower()
    if "refresh" in params:
        kwargs["refresh"] = bool(params["refresh"])
    if "preferred_langs" in params and params["preferred_langs"]:
        langs = params["preferred_langs"]
        if isinstance(langs, str):
            kwargs["preferred_langs"] = tuple(x.strip() for x in langs.split(",") if x.strip())
        elif isinstance(langs, list | tuple):
            kwargs["preferred_langs"] = tuple(str(x).strip() for x in langs if str(x).strip())
        if kwargs.get("preferred_langs"):
            kwargs["strict_lang_order"] = True
    return await asyncio.to_thread(lens.scrape_url, url, **kwargs)


async def lens_scrape_many(params: dict[str, Any], ctx: ConnectorContext) -> dict[str, Any]:
    urls = params.get("urls")
    if not isinstance(urls, list) or not urls:
        raise ValueError("arisu_lens.scrape_many requires a non-empty list 'urls'")
    lens = _import_lens_engine()
    return await asyncio.to_thread(
        lens.scrape_many,
        [str(u) for u in urls],
        timeout_s=float(params.get("timeout_s", 15.0)),
        max_chars_each=int(params.get("max_chars", 6000)),
        auto_spa_fallback=bool(params.get("auto_spa_fallback", False)),
    )


async def lens_map(params: dict[str, Any], ctx: ConnectorContext) -> dict[str, Any]:
    url = str(params.get("url") or "").strip()
    if not url:
        raise ValueError("arisu_lens.map requires non-empty 'url'")
    lens = _import_lens_engine()
    query_val = str(params.get("query") or params.get("search_filter") or "") or None
    return await asyncio.to_thread(
        lens.map_site,
        url,
        limit=int(params.get("limit", 40)),
        query=query_val,
        timeout_s=float(params.get("timeout_s", 15.0)),
    )


async def lens_search(params: dict[str, Any], ctx: ConnectorContext) -> dict[str, Any]:
    query = str(params.get("query") or "").strip()
    if not query:
        raise ValueError("arisu_lens.search requires non-empty 'query'")
    lens = _import_lens_engine()
    return await asyncio.to_thread(
        lens.search_web,
        query,
        limit=int(params.get("limit", 5)),
        timeout_s=float(params.get("timeout_s", 15.0)),
    )


_CHROME_NOISE_EXACT = frozenset(
    {
        "skip to content",
        "filter",
        "loading",
        "compare",
        "dismiss alert",
        "uh oh!",
        "no results found",
        "choose a tag to compare",
        "sorry, something went wrong.",
        "there was an error while loading. please reload this page.",
    }
)
_CHROME_NOISE_SUBSTRINGS = (
    "you signed in with another tab or window",
    "you signed out in another tab or window",
    "you switched accounts on another tab or window",
)


def _is_chrome_noise(line: str) -> bool:
    low = line.strip().lower()
    if not low or low in _CHROME_NOISE_EXACT:
        return True
    return any(marker in low for marker in _CHROME_NOISE_SUBSTRINGS)


async def format_radar_digest(params: dict[str, Any], ctx: ConnectorContext) -> dict[str, Any]:
    """Deterministically format Arisu Lens output into clean Telegram & Email digest text."""
    title = str(params.get("title") or "Untitled Page").strip()
    url = str(params.get("url") or "").strip()
    outline = params.get("outline") or []
    markdown = str(params.get("markdown") or "").strip()
    label = str(params.get("label") or "Web Radar").strip()
    max_outline = max(1, min(int(params.get("max_outline", 6)), 15))
    max_excerpt_chars = max(100, min(int(params.get("max_excerpt_chars", 650)), 2500))

    outline_items: list[str] = []
    seen_outline: set[str] = set()
    for item in outline:
        cleaned = str(item).strip().lstrip("#").strip()
        if not cleaned or _is_chrome_noise(cleaned):
            continue
        key = cleaned.lower()
        if key in seen_outline:
            continue
        seen_outline.add(key)
        outline_items.append(cleaned)
        if len(outline_items) >= max_outline:
            break

    # Extract clean non-heading excerpt lines from markdown
    excerpt_lines: list[str] = []
    char_count = 0
    for raw_ln in markdown.splitlines():
        ln = raw_ln.strip()
        if not ln or ln.startswith(("#", "```", "|", "---", "![")) or _is_chrome_noise(ln):
            continue
        if char_count + len(ln) > max_excerpt_chars and excerpt_lines:
            break
        excerpt_lines.append(ln)
        char_count += len(ln) + 1
    excerpt = "\n".join(excerpt_lines).strip()
    if len(excerpt) > max_excerpt_chars:
        excerpt = excerpt[: max_excerpt_chars - 1].rstrip() + "…"

    subject = f"[{label}] Update: {title}"
    lines: list[str] = [f"## {title}"]
    if url:
        lines.append(f"- Source: {url}")
    if outline_items:
        lines.append("## Highlights")
        for heading in outline_items:
            lines.append(f"- {heading}")
    if excerpt:
        lines.append("## Excerpt")
        lines.append(excerpt)

    body = "\n".join(lines).strip()
    return {
        "ok": True,
        "subject": subject,
        "text": body,
        "outline_count": len(outline_items),
        "chars": len(body),
    }


def register_lens_connectors(registry: ConnectorRegistry) -> None:
    registry.register(
        "arisu_lens.scrape",
        lens_scrape,
        mutating=False,
        description="Scrape public URL/GitHub/YouTube/PDF locally via Arisu Lens v3 (0 credits)",
    )
    registry.register(
        "arisu_lens.scrape_many",
        lens_scrape_many,
        mutating=False,
        description="Bounded parallel multi-URL scrape via Arisu Lens v3 (max 5 URLs, 0 credits)",
    )
    registry.register(
        "arisu_lens.map",
        lens_map,
        mutating=False,
        description="Discover site URLs via /llms.txt, /sitemap.xml, and links (0 credits)",
    )
    registry.register(
        "arisu_lens.search",
        lens_search,
        mutating=False,
        description="Zero-credit web search via Bing RSS / DuckDuckGo fallback",
    )
    registry.register(
        "format.radar_digest",
        format_radar_digest,
        mutating=False,
        description="Deterministic formatter turning Arisu Lens output into Telegram/Email digest",
    )
