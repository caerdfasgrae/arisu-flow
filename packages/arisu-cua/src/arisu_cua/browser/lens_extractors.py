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

_LOGIN_WALL_MARKERS: tuple[str, ...] = (
    "sign in to continue",
    "log in to continue",
    "join linkedin",
    "sign in to x",
    "log in to twitter",
    "create an account to read",
    "member-only story",
)

_BOT_GATE_HOSTS: frozenset[str] = frozenset(
    {
        "reddit.com",
        "www.reddit.com",
        "old.reddit.com",
        "x.com",
        "twitter.com",
        "www.linkedin.com",
        "linkedin.com",
        "www.instagram.com",
        "instagram.com",
    }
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

    def _needs_inline_space(self) -> bool:
        if self._heading_level > 0:
            buf = self._heading_buf
        elif self._link_href is not None:
            buf = self._link_buf
        elif self._current_cell is not None:
            buf = self._current_cell
        else:
            buf = self._out
        if not buf:
            return False
        tail = buf[-1]
        if not tail:
            return False
        return tail[-1] not in (" ", "\n", "\t", "`", "(", "[")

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
            elif cleaned == " " and self._needs_inline_space():
                self._emit(" ")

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
        extracted_chars = 0
        for idx in range(pages_read):
            page_text = (reader.pages[idx].extract_text() or "").strip()
            if page_text:
                extracted_chars += len(page_text)
                sections.append(f"## Page {idx + 1}\n{page_text}")
        scanned = total_pages > 0 and extracted_chars < 50
        if scanned:
            sections.append(
                "_(Scanned/image-only PDF detected: no selectable text layer found.)_"
            )
        if total_pages > pages_read:
            sections.append(f"_({total_pages - pages_read} remaining pages omitted)_")
        md = "\n\n".join(sections)
        return {
            "ok": True,
            "title": title,
            "markdown": md,
            "page_count": total_pages,
            "pages_extracted": pages_read,
            "extracted_chars": extracted_chars,
            "scanned_pdf_detected": scanned,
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


_TRACKING_QUERY_PARAMS = frozenset(
    {
        "si",
        "fbclid",
        "gclid",
        "mc_cid",
        "mc_eid",
        "feature",
        "ref_src",
        "ref_url",
        "pp",
        "spm",
        "igshid",
    }
)


def canonicalize_cache_url(url: str) -> str:
    """Return a canonical cache identifier deduplicating YouTube mirrors and tracking params."""
    yt_id = extract_youtube_video_id(url)
    if yt_id:
        return f"yt:{yt_id}"
    parsed = urllib.parse.urlparse(url)
    scheme = (parsed.scheme or "https").lower()
    netloc = (parsed.netloc or "").lower()
    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    kept_pairs: list[tuple[str, str]] = []
    for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False):
        kl = k.lower()
        if kl.startswith("utm_") or kl in _TRACKING_QUERY_PARAMS:
            continue
        kept_pairs.append((k, v))
    kept_pairs.sort()
    query = urllib.parse.urlencode(kept_pairs, doseq=True)
    return urllib.parse.urlunparse((scheme, netloc, path, "", query, ""))


def parse_youtube_captions(
    raw_payload: str,
    *,
    include_timestamps: bool = False,
    interval_s: int = 60,
) -> str:
    """Parse YouTube caption payload (`fmt=json3` or XML `timedtext`) with optional timestamps."""
    text = (raw_payload or "").strip()
    if not text:
        return ""
    step_s = max(15, int(interval_s))

    def _fmt_ts(sec: int) -> str:
        return format_duration_hms(sec) or "0:00"

    if text.startswith("{"):
        try:
            data = json.loads(text)
            if not include_timestamps:
                parts: list[str] = []
                for ev in data.get("events") or []:
                    segs = ev.get("segs")
                    if not isinstance(segs, list):
                        continue
                    chunk = "".join(
                        str(s.get("utf8") or "") for s in segs if isinstance(s, dict)
                    )
                    chunk = " ".join(chunk.split()).strip()
                    if chunk:
                        parts.append(chunk)
                return " ".join(parts)

            blocks: list[str] = []
            cur_words: list[str] = []
            cur_label: str | None = None
            last_mark_s: int = -step_s
            for ev in data.get("events") or []:
                segs = ev.get("segs")
                if not isinstance(segs, list):
                    continue
                chunk = "".join(str(s.get("utf8") or "") for s in segs if isinstance(s, dict))
                chunk = " ".join(chunk.split()).strip()
                if not chunk:
                    continue
                t_ms = ev.get("tStartMs")
                sec = int(t_ms) // 1000 if isinstance(t_ms, int | float) and t_ms >= 0 else None
                if sec is not None and (cur_label is None or sec - last_mark_s >= step_s):
                    if cur_words:
                        prefix = f"[{cur_label}] " if cur_label else ""
                        blocks.append(prefix + " ".join(cur_words))
                        cur_words = []
                    cur_label = _fmt_ts(sec)
                    last_mark_s = sec
                cur_words.append(chunk)
            if cur_words:
                prefix = f"[{cur_label}] " if cur_label else ""
                blocks.append(prefix + " ".join(cur_words))
            return "\n\n".join(blocks)
        except Exception:
            return ""
    try:
        root = ET.fromstring(text)
        if not include_timestamps:
            parts = [
                html.unescape("".join(el.itertext())).strip()
                for el in root.findall(".//text")
            ]
            return " ".join(p for p in parts if p)
        blocks = []
        cur_words = []
        cur_label = None
        last_mark_s = -step_s
        for el in root.findall(".//text"):
            chunk = " ".join(html.unescape("".join(el.itertext())).split()).strip()
            if not chunk:
                continue
            raw_start = el.attrib.get("start")
            try:
                sec = int(float(raw_start)) if raw_start is not None else None
            except ValueError:
                sec = None
            if sec is not None and (cur_label is None or sec - last_mark_s >= step_s):
                if cur_words:
                    prefix = f"[{cur_label}] " if cur_label else ""
                    blocks.append(prefix + " ".join(cur_words))
                    cur_words = []
                cur_label = _fmt_ts(sec)
                last_mark_s = sec
            cur_words.append(chunk)
        if cur_words:
            prefix = f"[{cur_label}] " if cur_label else ""
            blocks.append(prefix + " ".join(cur_words))
        return "\n\n".join(blocks)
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


def extract_json_object_after(text: str, marker: str) -> dict[str, Any] | None:
    """Safely decode the first balanced JSON object following `marker` via JSONDecoder."""
    idx = (text or "").find(marker)
    if idx < 0:
        return None
    brace = text.find("{", idx + len(marker))
    if brace < 0:
        return None
    try:
        obj, _end = json.JSONDecoder().raw_decode(text, brace)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def format_duration_hms(seconds: int | float | str | None) -> str:
    """Format duration seconds into compact `M:SS` or `H:MM:SS`."""
    try:
        total = int(float(seconds or 0))
    except (TypeError, ValueError):
        return ""
    if total <= 0:
        return ""
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    return f"{hrs}:{mins:02d}:{secs:02d}" if hrs else f"{mins}:{secs:02d}"


def format_compact_int(value: int | str | None) -> str:
    """Format integer counters with thousands separators."""
    try:
        return f"{int(str(value).replace(',', '').strip()):,}"
    except (TypeError, ValueError):
        return str(value or "").strip()


def select_youtube_caption_track(
    tracks: list[dict[str, Any]],
    preferred_langs: tuple[str, ...] = ("en", "id"),
    *,
    strict_lang_order: bool = False,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Select the highest-quality caption track, respecting explicit language requests."""
    valid = [t for t in (tracks or []) if isinstance(t, dict) and t.get("baseUrl")]
    langs: list[str] = []
    for t in valid:
        code = str(t.get("languageCode") or "").strip()
        if code and code not in langs:
            langs.append(code)
    if not valid:
        return None, langs

    def _lang_match(track: dict[str, Any], lang: str) -> bool:
        code = str(track.get("languageCode") or "").lower()
        target = lang.lower()
        return code == target or code.startswith(f"{target}-")

    # 1. Manual (non-ASR) track in preferred_langs order
    for lang in preferred_langs:
        for t in valid:
            if str(t.get("kind") or "").lower() != "asr" and _lang_match(t, lang):
                return t, langs

    if strict_lang_order:
        # 2a. Explicit language requested: match ASR in requested language before other languages
        for lang in preferred_langs:
            for t in valid:
                if _lang_match(t, lang):
                    return t, langs
        # 3a. Any manual track fallback
        for t in valid:
            if str(t.get("kind") or "").lower() != "asr":
                return t, langs
        return valid[0], langs

    # 2b. Default mode: any manual (non-ASR) track (preserves native language on non-EN/ID videos)
    for t in valid:
        if str(t.get("kind") or "").lower() != "asr":
            return t, langs

    # 3b. ASR track in preferred_langs order
    for lang in preferred_langs:
        for t in valid:
            if _lang_match(t, lang):
                return t, langs

    return valid[0], langs


def _find_first_continuation_token(obj: Any) -> str | None:
    if isinstance(obj, dict):
        cmd = obj.get("continuationCommand")
        if isinstance(cmd, dict) and isinstance(cmd.get("token"), str) and cmd["token"]:
            return cmd["token"]
        for v in obj.values():
            res = _find_first_continuation_token(v)
            if res:
                return res
    elif isinstance(obj, list):
        for item in obj:
            res = _find_first_continuation_token(item)
            if res:
                return res
    return None


def extract_youtube_comment_continuation(next_json: dict[str, Any]) -> str | None:
    """Locate the top-comments continuation token inside `/youtubei/v1/next` response."""

    def _walk(obj: Any) -> str | None:
        if isinstance(obj, dict):
            if (
                obj.get("sectionIdentifier") == "comment-item-section"
                or obj.get("targetId") == "comments-section"
            ):
                tok = _find_first_continuation_token(obj)
                if tok:
                    return tok
            for v in obj.values():
                res = _walk(v)
                if res:
                    return res
        elif isinstance(obj, list):
            for item in obj:
                res = _walk(item)
                if res:
                    return res
        return None

    return _walk(next_json)


def parse_youtube_comments_batch(data: dict[str, Any]) -> tuple[list[dict[str, str]], str | None]:
    """Parse YouTube comments (2026 `commentEntityPayload` + legacy `commentRenderer` fallback)."""
    comments: list[dict[str, str]] = []
    seen_ids: set[str] = set()

    # 1. Modern 2025/2026 schema: frameworkUpdates.entityBatchUpdate.mutations
    mutations = (
        (data.get("frameworkUpdates") or {})
        .get("entityBatchUpdate", {})
        .get("mutations", [])
    )
    if isinstance(mutations, list):
        for mut in mutations:
            if not isinstance(mut, dict):
                continue
            payload = (mut.get("payload") or {}).get("commentEntityPayload")
            if not isinstance(payload, dict):
                continue
            props = payload.get("properties") or {}
            cid = str(props.get("commentId") or mut.get("entityKey") or "")
            if cid and cid in seen_ids:
                continue
            content = props.get("content")
            text = (
                str(content.get("content") or "")
                if isinstance(content, dict)
                else str(content or "")
            )
            text = " ".join(text.split()).strip()
            if not text:
                continue
            author_obj = payload.get("author") or {}
            toolbar = payload.get("toolbar") or {}
            author = str(author_obj.get("displayName") or "Unknown").strip()
            likes = str(toolbar.get("likeCountNotliked") or "0").strip() or "0"
            published = str(props.get("publishedTime") or "").strip()
            if cid:
                seen_ids.add(cid)
            comments.append(
                {
                    "author": author,
                    "likes": likes,
                    "published": published,
                    "text": text[:600],
                }
            )

    # 2. Extract next continuation token + legacy commentRenderer fallback
    next_token: str | None = None
    actions = (
        data.get("onResponseReceivedEndpoints")
        or data.get("onResponseReceivedActionEndpoints")
        or []
    )
    if isinstance(actions, list):
        for act in actions:
            if not isinstance(act, dict):
                continue
            items = (
                (act.get("reloadContinuationItemsCommand") or {}).get("continuationItems")
                or (act.get("appendContinuationItemsAction") or {}).get("continuationItems")
                or []
            )
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                if "continuationItemRenderer" in item and not next_token:
                    tok = _find_first_continuation_token(item["continuationItemRenderer"])
                    if tok:
                        next_token = tok
                if not comments and "commentThreadRenderer" in item:
                    cr = (
                        (item.get("commentThreadRenderer") or {})
                        .get("comment", {})
                        .get("commentRenderer", {})
                    )
                    if isinstance(cr, dict):
                        runs = (cr.get("contentText") or {}).get("runs") or []
                        txt = " ".join(
                            "".join(str(r.get("text") or "") for r in runs if isinstance(r, dict))
                            .split()
                        ).strip()
                        if txt:
                            author = str(
                                (cr.get("authorText") or {}).get("simpleText") or "Unknown"
                            ).strip()
                            likes = str(
                                (cr.get("voteCount") or {}).get("simpleText") or "0"
                            ).strip()
                            comments.append(
                                {
                                    "author": author,
                                    "likes": likes,
                                    "published": "",
                                    "text": txt[:600],
                                }
                            )

    return comments, next_token


def parse_github_api_route(url: str) -> tuple[str, str, str | None]:
    """Map GitHub Releases, Issue, or PR URLs to public `api.github.com` endpoints."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if host not in ("github.com", "www.github.com"):
        return "none", "", None
    parts = [p for p in parsed.path.strip("/").split("/") if p]
    if len(parts) < 3:
        return "none", "", None
    owner, repo, section = parts[0], parts[1], parts[2]
    if section == "releases":
        if len(parts) == 3:
            return (
                "releases",
                f"https://api.github.com/repos/{owner}/{repo}/releases?per_page=8",
                None,
            )
        if len(parts) >= 5 and parts[3] == "tag":
            tag = urllib.parse.quote(parts[4], safe="")
            return (
                "release_tag",
                f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}",
                None,
            )
    if section == "issues" and len(parts) == 4 and parts[3].isdigit():
        num = parts[3]
        return (
            "issue",
            f"https://api.github.com/repos/{owner}/{repo}/issues/{num}",
            f"https://api.github.com/repos/{owner}/{repo}/issues/{num}/comments?per_page=20",
        )
    if section == "pull" and len(parts) == 4 and parts[3].isdigit():
        num = parts[3]
        return (
            "pull",
            f"https://api.github.com/repos/{owner}/{repo}/pulls/{num}",
            f"https://api.github.com/repos/{owner}/{repo}/issues/{num}/comments?per_page=20",
        )
    return "none", "", None


def format_github_api_markdown(
    kind: str,
    payload: Any,
    comments: list[dict[str, Any]] | None = None,
    source_url: str = "",
) -> tuple[str, str]:
    """Render GitHub public JSON API payload into clean, chrome-free GFM Markdown."""
    if kind == "releases" and isinstance(payload, list):
        repo_label = "/".join(urllib.parse.urlparse(source_url).path.strip("/").split("/")[:2])
        title = f"Releases · {repo_label}" if repo_label else "GitHub Releases"
        sections = [f"# {title}"]
        if source_url:
            sections.append(f"URL: {source_url}")
        for rel in payload[:8]:
            if not isinstance(rel, dict):
                continue
            tag = str(rel.get("tag_name") or rel.get("name") or "Release").strip()
            name = str(rel.get("name") or tag).strip()
            pub = str(rel.get("published_at") or "")[:10]
            body = str(rel.get("body") or "").strip()[:2200]
            header = f"## {name}" + (f" ({pub})" if pub else "")
            sections.append(f"{header}\n\n{body}" if body else header)
        return title, "\n\n".join(sections)

    if kind == "release_tag" and isinstance(payload, dict):
        tag = str(payload.get("tag_name") or payload.get("name") or "Release").strip()
        name = str(payload.get("name") or tag).strip()
        pub = str(payload.get("published_at") or "")[:10]
        body = str(payload.get("body") or "").strip()
        sections = [f"# {name}", f"- Tag: `{tag}`" + (f" | Published: {pub}" if pub else "")]
        if source_url:
            sections.append(f"- URL: {source_url}")
        if body:
            sections.append(f"## Release Notes\n\n{body}")
        return name, "\n\n".join(sections)

    if kind in ("issue", "pull") and isinstance(payload, dict):
        num = payload.get("number")
        raw_title = str(payload.get("title") or f"{kind.title()} #{num}").strip()
        title = f"{raw_title} (#{num})" if num else raw_title
        state = str(payload.get("state") or "").strip()
        user = str((payload.get("user") or {}).get("login") or "").strip()
        created = str(payload.get("created_at") or "")[:10]
        meta = [f"Type: {kind}", f"State: {state}"]
        if user:
            meta.append(f"Author: @{user}")
        if created:
            meta.append(f"Created: {created}")
        if kind == "pull":
            meta.append(
                f"Changes: +{payload.get('additions', 0)}/-{payload.get('deletions', 0)} "
                f"({payload.get('changed_files', 0)} files)"
            )
        sections = [f"# {title}", "- " + " | ".join(meta)]
        if source_url:
            sections.append(f"- URL: {source_url}")
        body = str(payload.get("body") or "").strip()
        if body:
            sections.append(f"## Description\n\n{body}")
        if isinstance(comments, list) and comments:
            c_lines: list[str] = []
            for cm in comments[:20]:
                if not isinstance(cm, dict):
                    continue
                c_user = str((cm.get("user") or {}).get("login") or "user")
                c_date = str(cm.get("created_at") or "")[:10]
                c_body = str(cm.get("body") or "").strip()[:1200]
                if c_body:
                    c_lines.append(f"### @{c_user} ({c_date})\n{c_body}")
            if c_lines:
                sections.append("## Comments\n\n" + "\n\n".join(c_lines))
        return title, "\n\n".join(sections)

    return "GitHub", json.dumps(payload, indent=2, ensure_ascii=False)


def extract_hn_item_id(url: str) -> str | None:
    """Extract numeric item ID from a Hacker News item URL."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if host != "news.ycombinator.com" or parsed.path.rstrip("/") != "/item":
        return None
    item_id = urllib.parse.parse_qs(parsed.query).get("id", [""])[0].strip()
    return item_id if item_id.isdigit() else None


def _strip_simple_html(raw: str) -> str:
    txt = re.sub(r"<p\s*/?>", "\n", raw or "", flags=re.IGNORECASE)
    txt = re.sub(r"<[^>]+>", "", txt)
    return " ".join(html.unescape(txt).split()).strip()


def format_hn_algolia_markdown(
    item: dict[str, Any], *, max_comments: int = 25
) -> tuple[str, str]:
    """Format HN Algolia API JSON into structured Markdown with top comments."""
    title = str(item.get("title") or f"Hacker News #{item.get('id', '')}").strip()
    author = str(item.get("author") or "unknown").strip()
    points = item.get("points")
    ext_url = str(item.get("url") or "").strip()
    story_text = _strip_simple_html(str(item.get("text") or ""))

    meta_parts = [f"Author: {author}"]
    if points is not None:
        meta_parts.append(f"Points: {points}")
    if ext_url:
        meta_parts.append(f"Link: {ext_url}")
    sections = [f"# {title}", "- " + " | ".join(meta_parts)]
    if story_text:
        sections.append(story_text)

    flat_comments: list[str] = []

    def _collect(children: list[Any], depth: int = 0) -> None:
        for ch in children or []:
            if len(flat_comments) >= max_comments:
                return
            if not isinstance(ch, dict):
                continue
            txt = _strip_simple_html(str(ch.get("text") or ""))
            if txt:
                c_author = str(ch.get("author") or "anon")
                indent = "  " * min(depth, 2)
                flat_comments.append(f"{indent}- **{c_author}**: {txt[:500]}")
            if depth < 2 and ch.get("children"):
                _collect(ch["children"], depth + 1)

    _collect(item.get("children") or [])
    if flat_comments:
        sections.append("## Top Comments\n" + "\n".join(flat_comments))
    return title, "\n\n".join(sections)


def extract_arxiv_id(url: str) -> str | None:
    """Extract ArXiv identifier from `arxiv.org/abs/<id>` URLs."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if host not in ("arxiv.org", "www.arxiv.org"):
        return None
    m = re.match(r"^/abs/([A-Za-z0-9._/-]+?)(?:\.pdf)?/?$", parsed.path)
    return m.group(1) if m else None


def detect_login_or_paywall(html_text: str, status_code: int, url: str) -> str | None:
    """Identify bot-403 gates or login/paywall walls without attempting bypass."""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    low = (html_text or "")[:16000].lower()
    if status_code in (401, 403, 429) and (host in _BOT_GATE_HOSTS or not html_text.strip()):
        return "bot_403_blocked"
    if status_code in (401, 403):
        return "bot_403_blocked"
    if len(low) < 25000 and any(m in low for m in _LOGIN_WALL_MARKERS):
        return "login_wall"
    return None


def classify_lens_failure(
    *,
    captcha_detected: bool = False,
    login_or_bot: str | None = None,
    scanned_pdf: bool = False,
    needs_js: bool = False,
    missing_transcript: bool = False,
) -> tuple[str | None, str | None, str | None]:
    """Return `(failure_class, recommended_next_lane, hint)` for deterministic 1-hop fallback."""
    if captcha_detected:
        return (
            "captcha_blocked",
            "ask_human_captcha",
            "CAPTCHA/anti-bot gate detected. Stop automated bypass and ask the user to verify.",
        )
    if login_or_bot == "login_wall":
        return (
            "login_wall",
            "cdp_persistent_profile",
            "Login or paywall detected. Use CDP persistent profile or ask the user to sign in.",
        )
    if login_or_bot == "bot_403_blocked":
        return (
            "bot_403_blocked",
            "browser_subagent",
            "Target blocked headless HTTP (403/429). Use browser subagent or search directly.",
        )
    if scanned_pdf:
        return (
            "scanned_pdf",
            "browser_or_ocr",
            "PDF has no selectable text layer (image scan). Inspect visually or run OCR.",
        )
    if missing_transcript:
        return (
            "transcript_unavailable",
            "browser_subagent",
            "YouTube captions unavailable via InnerTube. Use browser subagent if needed.",
        )
    if needs_js:
        return (
            "js_spa_required",
            "browser_subagent",
            "Static HTML returned minimal text (JS SPA). Use browser subagent or CDP navigate.",
        )
    return None, None, None
