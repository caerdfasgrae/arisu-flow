"""Zero-dependency Firecrawl REST API v2 client for Arisu Computer Use.

Uses Python standard library (`urllib.request`) to keep core package lightweight (~15 MB).
API key is resolved from `FIRECRAWL_API_KEY` env var or user-space `config.json`, never logged.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

from arisu_cua.config import (
    FIRECRAWL_API_BASE,
    FIRECRAWL_DEFAULT_TIMEOUT_S,
    FIRECRAWL_MAX_MARKDOWN_CHARS,
    resolve_firecrawl_api_key,
)
from arisu_cua.safety.killswitch import ArisuError


class FirecrawlNotConfiguredError(ArisuError):
    def __init__(self) -> None:
        super().__init__(
            "FIRECRAWL_NOT_CONFIGURED",
            "FIRECRAWL_API_KEY is not set in environment or user config. "
            "Set FIRECRAWL_API_KEY, run 'arisu-cua-init', or fall back to "
            "Firecrawl MCP plugin / arisu_cu_browser_action(action='navigate' + 'snapshot').",
        )


class FirecrawlApiError(ArisuError):
    def __init__(self, message: str, code: str = "FIRECRAWL_API_ERROR") -> None:
        super().__init__(code, message)


def _redact_secret(text: str, secret: str | None) -> str:
    if not secret:
        return text
    return text.replace(secret, "[REDACTED]")


def _post_json(
    endpoint: str,
    payload: dict[str, Any],
    *,
    api_key: str,
    timeout_s: float = FIRECRAWL_DEFAULT_TIMEOUT_S,
    api_base: str = FIRECRAWL_API_BASE,
) -> dict[str, Any]:
    url = f"{api_base.rstrip('/')}/{endpoint.lstrip('/')}"
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "arisu-computer-use/2.3",
        },
        method="POST",
    )
    eff_timeout = min(max(float(timeout_s), 1.0), 60.0)
    try:
        with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise FirecrawlApiError("Unexpected non-object JSON response from Firecrawl API")
            return parsed
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            err_body = str(exc.reason)
        safe_detail = _redact_secret(err_body, api_key)
        raise FirecrawlApiError(
            f"Firecrawl HTTP {exc.code}: {safe_detail}",
            code=f"FIRECRAWL_HTTP_{exc.code}",
        ) from exc
    except urllib.error.URLError as exc:
        safe_reason = _redact_secret(str(exc.reason), api_key)
        raise FirecrawlApiError(
            f"Firecrawl network error: {safe_reason}",
            code="FIRECRAWL_NETWORK_ERROR",
        ) from exc
    except TimeoutError as exc:
        raise FirecrawlApiError(
            f"Firecrawl request timed out after {eff_timeout:.1f}s",
            code="FIRECRAWL_TIMEOUT",
        ) from exc


def scrape_url(
    url: str,
    *,
    api_key: str | None = None,
    timeout_s: float = FIRECRAWL_DEFAULT_TIMEOUT_S,
    only_main_content: bool = True,
    max_chars: int = FIRECRAWL_MAX_MARKDOWN_CHARS,
    api_base: str = FIRECRAWL_API_BASE,
) -> dict[str, Any]:
    """Scrape a public URL to clean markdown via Firecrawl REST API v2."""
    key = (api_key or "").strip() or resolve_firecrawl_api_key()
    if not key:
        raise FirecrawlNotConfiguredError()

    target_url = str(url or "").strip()
    if not target_url.startswith(("http://", "https://")):
        target_url = f"https://{target_url}"

    resp = _post_json(
        "scrape",
        {
            "url": target_url,
            "formats": ["markdown"],
            "onlyMainContent": bool(only_main_content),
        },
        api_key=key,
        timeout_s=timeout_s,
        api_base=api_base,
    )
    data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
    meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    markdown_full = str(data.get("markdown") or "")
    truncated = len(markdown_full) > max_chars
    markdown = markdown_full[:max_chars] if truncated else markdown_full

    return {
        "ok": True,
        "mode": "firecrawl_scrape",
        "url": str(meta.get("sourceURL") or target_url),
        "title": str(meta.get("title") or ""),
        "markdown": markdown,
        "markdown_chars": len(markdown_full),
        "truncated": truncated,
        "status_code": meta.get("statusCode"),
        "credits_used": resp.get("creditsUsed"),
    }


def search_web(
    query: str,
    *,
    api_key: str | None = None,
    limit: int = 5,
    timeout_s: float = FIRECRAWL_DEFAULT_TIMEOUT_S,
    api_base: str = FIRECRAWL_API_BASE,
) -> dict[str, Any]:
    """Search the web via Firecrawl REST API v2."""
    key = (api_key or "").strip() or resolve_firecrawl_api_key()
    if not key:
        raise FirecrawlNotConfiguredError()

    clean_query = str(query or "").strip()
    eff_limit = min(max(int(limit), 1), 10)
    resp = _post_json(
        "search",
        {"query": clean_query, "limit": eff_limit},
        api_key=key,
        timeout_s=timeout_s,
        api_base=api_base,
    )

    raw_data = resp.get("data")
    items: list[dict[str, Any]] = []
    if isinstance(raw_data, dict) and isinstance(raw_data.get("web"), list):
        items = raw_data["web"]
    elif isinstance(raw_data, list):
        items = raw_data

    results: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        results.append(
            {
                "url": str(item.get("url") or ""),
                "title": str(item.get("title") or ""),
                "description": str(item.get("description") or "")[:400],
            }
        )

    return {
        "ok": True,
        "mode": "firecrawl_search",
        "query": clean_query,
        "results": results,
        "count": len(results),
        "credits_used": resp.get("creditsUsed"),
    }
