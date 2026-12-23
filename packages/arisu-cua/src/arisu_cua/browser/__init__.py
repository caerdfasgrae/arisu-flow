"""Browser & Web Extraction Layer for Arisu Computer Use.

Clear, non-overlapping module boundaries:
- `cdp_client.py`       : Interactive Chrome CDP WebSocket pool (tabs, click, fill, snapshot).
- `lens_engine.py`      : Arisu Lens v3.1 (100% local, 0-credit web reader, mapper, search & cache).
- `lens_extractors.py`  : Pure stateless parsers (GFM HTML->Markdown, GitHub, PDF, YouTube, XML).
- `firecrawl_client.py` : Optional paid Firecrawl REST API v2 adapter (opt-in `value="firecrawl"`).
"""

from __future__ import annotations

from typing import Any

from arisu_cua.browser import firecrawl_client, lens_engine, lens_extractors

_CDP_EXPORTS = frozenset(
    {"CdpBrowserClient", "CdpTabInfo", "find_system_browser_exe", "get_cdp_client"}
)


def __getattr__(name: str) -> Any:
    if name in _CDP_EXPORTS:
        from arisu_cua.browser import cdp_client

        return getattr(cdp_client, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "CdpBrowserClient",
    "CdpTabInfo",
    "find_system_browser_exe",
    "firecrawl_client",
    "get_cdp_client",
    "lens_engine",
    "lens_extractors",
]
