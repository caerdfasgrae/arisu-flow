"""Generic stdlib REST / Webhook connector (`http.request`)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from arisu_flow.connectors.base import ConnectorContext, ConnectorRegistry

ALLOWED_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"})
MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MB safety cap


def _execute_http_sync(
    *,
    method: str,
    url: str,
    headers: dict[str, str],
    body_bytes: bytes | None,
    timeout_s: float,
    fail_on_status: bool,
) -> dict[str, Any]:
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read(MAX_RESPONSE_BYTES)
            status = int(getattr(resp, "status", 200))
            ctype = (resp.headers.get("Content-Type") or "").lower()
            text = raw.decode("utf-8", errors="replace")
            parsed_json: Any = None
            if "json" in ctype or (text.strip().startswith(("{", "[")) and len(text) < 512_000):
                try:
                    parsed_json = json.loads(text)
                except Exception:
                    parsed_json = None
            return {
                "ok": 200 <= status < 400,
                "status_code": status,
                "url": str(resp.geturl() or url),
                "content_type": ctype,
                "text": text[:20_000],
                "json": parsed_json,
            }
    except urllib.error.HTTPError as exc:
        err_body = ""
        with contextlib.suppress(Exception):
            err_body = exc.read(8192).decode("utf-8", errors="replace")
        if fail_on_status:
            raise RuntimeError(f"HTTP {exc.code} for {method} {url}: {err_body[:300]}") from exc
        return {
            "ok": False,
            "status_code": int(exc.code),
            "url": url,
            "text": err_body,
            "json": None,
        }


async def http_request(params: dict[str, Any], ctx: ConnectorContext) -> dict[str, Any]:
    method = str(params.get("method") or "GET").strip().upper()
    if method not in ALLOWED_METHODS:
        raise ValueError(f"Unsupported HTTP method {method!r}; allowed: {sorted(ALLOWED_METHODS)}")
    url = str(params.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        raise ValueError("http.request 'url' must start with http:// or https://")

    query = params.get("query")
    if isinstance(query, dict) and query:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}{urllib.parse.urlencode(query)}"

    headers: dict[str, str] = {"User-Agent": "Arisu-Flow/0.1"}
    if isinstance(params.get("headers"), dict):
        for k, v in params["headers"].items():
            headers[str(k)] = str(v)

    body_bytes: bytes | None = None
    json_body = params.get("json")
    raw_body = params.get("body")
    if json_body is not None:
        headers.setdefault("Content-Type", "application/json")
        body_bytes = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
    elif raw_body is not None:
        body_bytes = str(raw_body).encode("utf-8")

    is_mutating = method not in ("GET", "HEAD")
    allow_read_in_dry_run = bool(params.get("allow_in_dry_run", not is_mutating))

    if ctx.dry_run and (is_mutating or not allow_read_in_dry_run):
        return {
            "ok": True,
            "dry_run": True,
            "method": method,
            "url": url,
            "headers": ctx.secrets.redactor.redact_value(headers),
            "has_body": body_bytes is not None,
        }

    timeout_s = min(max(float(params.get("timeout_s", 20.0)), 1.0), 120.0)
    fail_on_status = bool(params.get("fail_on_status", True))
    return await asyncio.to_thread(
        _execute_http_sync,
        method=method,
        url=url,
        headers=headers,
        body_bytes=body_bytes,
        timeout_s=timeout_s,
        fail_on_status=fail_on_status,
    )


def register_http_connectors(registry: ConnectorRegistry) -> None:
    registry.register(
        "http.request",
        http_request,
        mutating=True,
        description="Execute generic REST/Webhook HTTP request (GET/POST/PUT/PATCH/DELETE)",
    )
