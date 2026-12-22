"""Stateless content extractors for Arisu Lens v3 (pure Python, zero network side effects).

Module responsibility boundary:
- `lens_extractors.py` : Pure parsing & formatting (HTML->GFM Markdown, code fence language
                         detection, outline, labeled links, GitHub raw URL resolution,
                         PDF text via optional `pypdf`, YouTube chapters & json3/XML captions,
                         sitemap/llms.txt/RSS parsers, CAPTCHA & content hash helpers).
- `lens_engine.py`     : Network I/O, ETag TTL cache, YouTube InnerTube fetch, silent headless
                         Chrome SPA rendering, and public `scrape_url`/`scrape_many`/`map_site`/
                         `search_web` orchestration.
"""

from __future__ import annotations

import hashlib
import html
import io
import json
import re
import urllib.parse
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from typing import Any

_SKIP_TAGS = frozenset(
    {
        "script",
        "style",
        "noscript",
        "svg",
        "iframe",
        "template",
        "canvas",
        "audio",
        "video",
    }
)
_BOILERPLATE_TAGS = frozenset({"nav", "header", "footer", "aside", "form"})

_CAPTCHA_MARKERS: tuple[str, ...] = (
    "verify you are human",
    "checking your browser",
    "just a moment...",
    "cf-turnstile",
    "g-recaptcha",
    "hcaptcha",
    "are you a robot",
)

_LANG_CLASS_RE = re.compile(
    r"(?:language|lang|highlight-source)-([a-zA-Z0-9_+#.-]+)", re.IGNORECASE
)


def compute_content_hash(text: str) -> str:
    """Return compact 16-char SHA-256 fingerprint for change detection."""
    return hashlib.sha256((text or "").encode()).hexdigest()[:16]


def detect_captcha_markers(text: str) -> bool:
    """Detect common anti-bot/CAPTCHA interstitial markers (never bypassed)."""
    low = (text or "").lower()
    return any(marker in low for marker in _CAPTCHA_MARKERS)


def _extract_code_lang(class_attr: str) -> str:
    m = _LANG_CLASS_RE.search(class_attr or "")
    if not m:
        return ""
    lang = m.group(1).lower().strip(".")
    return lang if lang not in ("none", "plaintext", "text", "nohighlight") else ""


class _HtmlToMarkdownParser(HTMLParser):
    """Readability-aware HTML->GFM Markdown parser with code-fence language, outline, and links."""

    def __init__(self, base_url: str = "", *, only_main_content: bool = True) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.only_main_content = only_main_content
        self.title: str = ""
        self.description: str = ""
        self._in_title = False
        self._skip_depth = 0
        self._boilerplate_depth = 0
        self._in_pre = False
        self._pre_lang = ""
        self._pre_buf: list[str] = []
        self._in_code = False
        self._heading_level: int = 0
        self._heading_buf: list[str] = []
        self._link_href: str | None = None
        self._link_buf: list[str] = []
        self._in_table = False
        self._table_rows: list[list[str]] = []
        self._current_row: list[str] | None = None
        self._current_cell: list[str] | None = None
        self._out: list[str] = []
        self.outline: list[str] = []
        self.links: list[dict[str, str]] = []
        self._seen_links: set[str] = set()

    def _emit(self, text: str) -> None:
        if self._in_pre:
            self._pre_buf.append(text)
        elif self._heading_level > 0:
            self._heading_buf.append(text)
        elif self._link_href is not None:
            self._link_buf.append(text)
        elif self._current_cell is not None:
            self._current_cell.append(text)
        else:
            self._out.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if t == "meta":
            name = (attr_map.get("name") or attr_map.get("property") or "").lower()
            if name in ("description", "og:description") and not self.description:
                self.description = attr_map.get("content", "").strip()
            return

        if t == "title":
            self._in_title = True
            return

        if t in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return

        if self.only_main_content and t in _BOILERPLATE_TAGS:
            self._boilerplate_depth += 1
            return
        if self._boilerplate_depth > 0:
            return

        if t in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._heading_level = int(t[1])
            self._heading_buf = []
        elif t in ("p", "div", "section", "article", "main"):
            self._emit("\n\n")
        elif t == "br":
            self._emit("\n")
        elif t == "li":
            self._emit("\n- ")
        elif t == "blockquote":
            self._emit("\n> ")
        elif t == "pre":
            self._in_pre = True
            self._pre_lang = _extract_code_lang(
                attr_map.get("class", "") + " " + attr_map.get("data-lang", "")
            )
            self._pre_buf = []
        elif t == "code":
            if self._in_pre:
                if not self._pre_lang:
                    self._pre_lang = _extract_code_lang(attr_map.get("class", ""))
            else:
                self._in_code = True
                self._emit("`")
        elif t == "table":
            self._in_table = True
            self._table_rows = []
            self._current_row = None
            self._current_cell = None
        elif t == "tr" and self._in_table:
            self._current_row = []
        elif t in ("td", "th") and self._in_table:
            if self._current_row is None:
                self._current_row = []
            self._current_cell = []
        elif t == "a":
            href = attr_map.get("href", "").strip()
            if href and not href.startswith(("javascript:", "mailto:", "#")):
                abs_href = urllib.parse.urljoin(self.base_url, href) if self.base_url else href
                self._link_href = abs_href
                self._link_buf = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
            return
        if t in _SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if self.only_main_content and t in _BOILERPLATE_TAGS and self._boilerplate_depth > 0:
            self._boilerplate_depth -= 1
            return
        if self._boilerplate_depth > 0:
            return

        if t == "pre" and self._in_pre:
            code_body = "".join(self._pre_buf).strip("\n")
            fence = f"```{self._pre_lang}" if self._pre_lang else "```"
            self._in_pre = False
            self._pre_lang = ""
            self._pre_buf = []
            if code_body:
                self._out.append(f"\n\n{fence}\n{code_body}\n```\n\n")
        elif t == "code" and self._in_code:
            self._in_code = False
            self._emit("`")
        elif t in ("h1", "h2", "h3", "h4", "h5", "h6") and self._heading_level > 0:
            heading_text = " ".join("".join(self._heading_buf).split()).strip()
            level = self._heading_level
            self._heading_level = 0
            self._heading_buf = []
            if heading_text:
                line = f"{'#' * level} {heading_text}"
                self._out.append(f"\n\n{line}\n")
                if len(self.outline) < 30:
                    self.outline.append(line)
        elif t == "a" and self._link_href is not None:
            label = " ".join("".join(self._link_buf).split()).strip()
            href = self._link_href
            self._link_href = None
            self._link_buf = []
            if label:
                rendered = f"[{label}]({href})"
                if self._heading_level > 0:
                    self._heading_buf.append(label)
                elif self._current_cell is not None:
                    self._current_cell.append(rendered)
                else:
                    self._out.append(rendered)
                if href not in self._seen_links and len(self.links) < 40:
                    self._seen_links.add(href)
                    self.links.append({"text": label[:120], "url": href})
        elif t in ("td", "th") and self._in_table and self._current_cell is not None:
            cell_text = " ".join("".join(self._current_cell).split()).replace("|", "\\|").strip()
            if self._current_row is not None:
                self._current_row.append(cell_text)
            self._current_cell = None
        elif t == "tr" and self._in_table and self._current_row is not None:
            if any(c for c in self._current_row):
                self._table_rows.append(self._current_row)
            self._current_row = None
        elif t == "table" and self._in_table:
            if self._table_rows:
                max_cols = max(len(r) for r in self._table_rows)
                norm_rows = [r + [""] * (max_cols - len(r)) for r in self._table_rows]
                header = norm_rows[0]
                divider = ["---"] * max_cols
                lines_tbl = [
                    "| " + " | ".join(header) + " |",
                    "| " + " | ".join(divider) + " |",
                ]
                for row in norm_rows[1:]:
                    lines_tbl.append("| " + " | ".join(row) + " |")
                self._out.append("\n\n" + "\n".join(lines_tbl) + "\n\n")
            self._in_table = False
            self._table_rows = []
            self._current_row = None
            self._current_cell = None
        elif t == "p":
            self._emit("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
            return
        if self._skip_depth > 0 or self._boilerplate_depth > 0:
            return
        if self._in_pre:
            self._emit(data)
        else:
            cleaned = re.sub(r"[ \t\r\n]+", " ", data)
            if cleaned.strip():
                self._emit(cleaned)

    def get_markdown(self) -> str:
        raw = "".join(self._out)
        lines = [line.rstrip() for line in raw.splitlines()]
        collapsed = "\n".join(lines)
        collapsed = re.sub(r"\n{3,}", "\n\n", collapsed)
        return collapsed.strip()


def html_to_markdown(
    html_text: str, *, base_url: str = "", only_main_content: bool = True
) -> dict[str, Any]:
    """Convert raw HTML into GFM Markdown plus heading outline and labeled links."""
    parser = _HtmlToMarkdownParser(base_url=base_url, only_main_content=only_main_content)
    parser.feed(html_text)
    md = parser.get_markdown()
    if only_main_content and len(md) < 40:
        fallback = _HtmlToMarkdownParser(base_url=base_url, only_main_content=False)
        fallback.feed(html_text)
        md_full = fallback.get_markdown()
        if len(md_full) > len(md):
            parser = fallback
            md = md_full
    return {
        "title": " ".join(parser.title.split()).strip(),
        "description": parser.description,
        "markdown": md,
        "outline": parser.outline,
        "links": parser.links,
        "links_count": len(parser.links),
    }


def extract_markdown_outline(markdown_text: str, max_items: int = 30) -> list[str]:
    """Extract Markdown heading lines (`# ...`) while skipping fenced code blocks."""
    outline: list[str] = []
    in_fence = False
    for raw_line in (markdown_text or "").splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if re.match(r"^#{1,6}\s+\S", stripped):
            outline.append(stripped[:160])
            if len(outline) >= max_items:
                break
    return outline


def resolve_github_raw_candidates(url: str) -> tuple[str, list[str]]:
    """Map GitHub file or repo root URLs to direct raw.githubusercontent.com candidates.

    Returns `(kind, candidate_urls)` where `kind` is `'file'`, `'repo'`, or `'none'`.
    """
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if host not in ("github.com", "www.github.com"):
        return "none", []
    parts = [p for p in parsed.path.strip("/").split("/") if p]
    if len(parts) >= 4 and parts[2] == "blob":
        owner, repo, _blob, branch = parts[0], parts[1], parts[2], parts[3]
        file_path = "/".join(parts[4:])
        if file_path:
            return "file", [f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{file_path}"]
    if len(parts) == 2 and parts[0] not in (
        "features",
        "topics",
        "explore",
        "settings",
        "organizations",
        "marketplace",
        "sponsors",
    ):
        owner, repo = parts[0], parts[1].removesuffix(".git")
        return "repo", [
            f"https://raw.githubusercontent.com/{owner}/{repo}/main/README.md",
            f"https://raw.githubusercontent.com/{owner}/{repo}/master/README.md",
        ]
    return "none", []


def extract_pdf_markdown(pdf_bytes: bytes, url: str, *, max_pages: int = 40) -> dict[str, Any]:
    """Extract clean page-numbered Markdown from PDF bytes via optional pure-Python `pypdf`."""
    try:
        from pypdf import PdfReader
    except ImportError:
        return {
            "ok": False,
            "code": "PDF_PARSER_MISSING",
            "error": (
                "Optional dependency 'pypdf' is not installed. "
                "Install with 'uv sync --extra docs' to read web PDFs locally at 0 credits."
            ),
        }
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        total_pages = len(reader.pages)
        meta = reader.metadata or {}
        title = str(getattr(meta, "title", None) or "").strip()
        if not title:
            title = Path_name_from_url(url)
        sections: list[str] = [f"# {title}"]
        pages_read = min(total_pages, max_pages)
        for idx in range(pages_read):
            page_text = (reader.pages[idx].extract_text() or "").strip()
            if page_text:
                sections.append(f"## Page {idx + 1}\n{page_text}")
        if total_pages > pages_read:
            sections.append(f"_({total_pages - pages_read} remaining pages omitted)_")
        md = "\n\n".join(sections)
        return {
            "ok": True,
            "title": title,
            "markdown": md,
            "page_count": total_pages,
            "pages_extracted": pages_read,
        }
    except Exception as exc:
        return {"ok": False, "code": "PDF_PARSE_ERROR", "error": f"Failed to parse PDF: {exc}"}


def Path_name_from_url(url: str) -> str:
    path = urllib.parse.urlparse(url).path.rstrip("/")
    name = path.rsplit("/", 1)[-1] if "/" in path else path
    return urllib.parse.unquote(name) or "Document"


def extract_youtube_video_id(url: str) -> str | None:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if host in ("youtu.be", "www.youtu.be"):
        vid = parsed.path.strip("/").split("/")[0]
        return vid if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid) else None
    if host.endswith("youtube.com"):
        if parsed.path == "/watch":
            vid = urllib.parse.parse_qs(parsed.query).get("v", [""])[0]
            return vid if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid) else None
        m = re.match(r"^/(?:shorts|embed|live)/([A-Za-z0-9_-]{11})", parsed.path)
        if m:
            return m.group(1)
    return None


def extract_youtube_chapters(description: str) -> list[dict[str, str]]:
    """Parse `MM:SS Title` or `H:MM:SS Title` chapters from a YouTube description."""
    chapters: list[dict[str, str]] = []
    pattern = re.compile(r"^\s*(\d{1,2}:\d{2}(?::\d{2})?)\s+[-–—:]?\s*(.+?)\s*$")
    for line in (description or "").splitlines():
        m = pattern.match(line)
        if m:
            chapters.append({"time": m.group(1), "title": m.group(2).strip()})
            if len(chapters) >= 40:
                break
    return chapters


def parse_youtube_captions(raw_payload: str) -> str:
    """Parse YouTube caption payload in either `fmt=json3` or XML `timedtext` format."""
    text = (raw_payload or "").strip()
    if not text:
        return ""
    if text.startswith("{"):
        try:
            data = json.loads(text)
            parts: list[str] = []
            for ev in data.get("events") or []:
                segs = ev.get("segs")
                if not isinstance(segs, list):
                    continue
                chunk = "".join(str(s.get("utf8") or "") for s in segs if isinstance(s, dict))
                chunk = " ".join(chunk.split()).strip()
                if chunk:
                    parts.append(chunk)
            return " ".join(parts)
        except Exception:
            return ""
    try:
        root = ET.fromstring(text)
        parts = [
            html.unescape("".join(el.itertext())).strip()
            for el in root.findall(".//text")
        ]
        return " ".join(p for p in parts if p)
    except Exception:
        return ""


def parse_bing_rss_results(raw_xml: str, limit: int = 5) -> list[dict[str, str]]:
    """Parse Bing RSS search results (`format=rss`)."""
    results: list[dict[str, str]] = []
    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError:
        return results
    for item in root.findall(".//item"):
        if len(results) >= limit:
            break
        href = (item.findtext("link") or "").strip()
        if not href.startswith(("http://", "https://")):
            continue
        title = html.unescape((item.findtext("title") or "").strip())
        desc = html.unescape((item.findtext("description") or "").strip())[:400]
        results.append({"url": href, "title": title, "description": desc})
    return results


def parse_ddg_html_results(raw_html: str, limit: int = 5) -> list[dict[str, str]]:
    """Parse DuckDuckGo HTML search results without external dependencies."""
    results: list[dict[str, str]] = []
    link_pattern = re.compile(
        r'<a[^>]*class="[^"]*result__a[^"]*"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
        re.IGNORECASE | re.DOTALL,
    )
    snippet_pattern = re.compile(
        r'<a[^>]*class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</a>|'
        r'<div[^>]*class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</div>',
        re.IGNORECASE | re.DOTALL,
    )
    links = link_pattern.findall(raw_html)
    snippets = [m[0] or m[1] for m in snippet_pattern.findall(raw_html)]

    for idx, (raw_href, raw_title) in enumerate(links):
        if len(results) >= limit:
            break
        href = html.unescape(raw_href).strip()
        if "uddg=" in href:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
            if qs.get("uddg"):
                href = urllib.parse.unquote(qs["uddg"][0])
        if href.startswith("//"):
            href = f"https:{href}"
        if not href.startswith(("http://", "https://")):
            continue
        title = html.unescape(re.sub(r"<[^>]+>", "", raw_title)).strip()
        raw_snip = snippets[idx] if idx < len(snippets) else ""
        desc = html.unescape(re.sub(r"<[^>]+>", "", raw_snip)).strip()[:400]
        results.append({"url": href, "title": title, "description": desc})
    return results


def parse_sitemap_urls(raw_xml: str, limit: int = 50) -> tuple[list[str], list[str]]:
    """Parse XML `<urlset>` or `<sitemapindex>` into `(page_urls, child_sitemaps)`."""
    page_urls: list[str] = []
    child_sitemaps: list[str] = []
    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError:
        return page_urls, child_sitemaps
    for el in root.iter():
        tag = el.tag.rsplit("}", 1)[-1].lower()
        if tag == "sitemap":
            for ch in el:
                if ch.tag.rsplit("}", 1)[-1].lower() == "loc" and ch.text:
                    child_sitemaps.append(ch.text.strip())
        elif tag == "url":
            for ch in el:
                if ch.tag.rsplit("}", 1)[-1].lower() == "loc" and ch.text:
                    page_urls.append(ch.text.strip())
                    if len(page_urls) >= limit:
                        return page_urls, child_sitemaps
    return page_urls, child_sitemaps


def parse_llms_txt_urls(text: str, base_url: str, limit: int = 50) -> list[str]:
    """Extract URLs listed in an `llms.txt` AI documentation index."""
    urls: list[str] = []
    seen: set[str] = set()
    for m in re.finditer(r"https?://[^\s)\]>\"']+|\]\((/[^\s)]+)\)", text or ""):
        raw = m.group(1) or m.group(0)
        resolved = urllib.parse.urljoin(base_url, raw).rstrip(".,;:")
        if resolved.startswith(("http://", "https://")) and resolved not in seen:
            seen.add(resolved)
            urls.append(resolved)
            if len(urls) >= limit:
                break
    return urls
