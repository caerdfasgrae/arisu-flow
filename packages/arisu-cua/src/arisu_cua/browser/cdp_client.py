"""Native Python Chrome DevTools Protocol (CDP) client on interactive Default desktop."""

from __future__ import annotations

import atexit
import base64
import contextlib
import json
import os
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image
from websockets.sync.client import connect as ws_connect

from arisu_cua.config import (
    CDP_CONSOLE_BUFFER_LIMIT,
    CDP_DEFAULT_PORT,
    CDP_NETWORK_BUFFER_LIMIT,
    CDP_SNAPSHOT_ELEMENTS_LIMIT,
    CDP_SNAPSHOT_TEXT_LIMIT,
    CDP_VISITED_URLS_LIMIT,
    CDP_WAIT_DEFAULT_TIMEOUT_S,
    CDP_WAIT_POLL_S,
    get_cdp_profile_dir,
    get_cdp_state_path,
)
from arisu_cua.display.capture import prepare_captured_image
from arisu_cua.safety.killswitch import (
    BrowserConnectionError,
    BrowserElementNotFoundError,
    abortable_sleep,
    check_ready,
)

_BROWSER_EXE_CANDIDATES: tuple[Path, ...] = (
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
)

_LOCATE_ELEMENT_JS = r"""
function __arisuLocate(refId, selector, matchText) {
  function isVisible(el) {
    if (!el || el.nodeType !== 1) return false;
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  }
  function labelFor(el) {
    let lbl = '';
    if (el.id) {
      try {
        const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
        if (l) lbl = (l.innerText || l.textContent || '').trim();
      } catch (e) {}
    }
    if (!lbl) {
      const parentLabel = el.closest ? el.closest('label') : null;
      if (parentLabel) lbl = (parentLabel.innerText || parentLabel.textContent || '').trim();
    }
    return lbl || (el.getAttribute('aria-label') || el.getAttribute('placeholder') || '').trim();
  }
  let el = null;
  if (refId !== null && refId !== undefined) {
    el = document.querySelector('[data-arisu-ref="' + String(refId) + '"]');
  }
  if (!el && selector) {
    try { el = document.querySelector(selector); } catch (e) { el = null; }
  }
  if (!el && matchText) {
    const q = String(matchText).trim().toLowerCase();
    const candidates = Array.from(document.querySelectorAll(
      'button, a, input, textarea, select, [role="button"], [role="link"], ' +
      '[role="tab"], [role="menuitem"], [role="option"], [role="switch"], ' +
      '[role="checkbox"], [role="radio"], label'
    )).filter(isVisible);
    let partial = null;
    for (const c of candidates) {
      const txt = (
        c.innerText || c.textContent || c.value || labelFor(c) || c.getAttribute('title') || ''
      ).trim().toLowerCase();
      if (!txt) continue;
      if (txt === q) { el = c; break; }
      if (!partial && txt.includes(q)) partial = c;
    }
    if (!el) el = partial;
    if (el && el.tagName === 'LABEL') {
      if (el.htmlFor) {
        const target = document.getElementById(el.htmlFor);
        if (target) el = target;
      } else {
        const nested = el.querySelector('input, textarea, select');
        if (nested) el = nested;
      }
    }
  }
  return { el: el, labelText: el ? labelFor(el) : '' };
}
"""


@dataclass(frozen=True)
class CdpTabInfo:
    target_id: str
    title: str
    url: str
    ws_url: str

    def to_dict(self) -> dict[str, str]:
        return {
            "target_id": self.target_id,
            "title": self.title,
            "url": self.url,
        }


def find_system_browser_exe() -> Path | None:
    """Locate official Chrome or Edge executable installed on the Windows host."""
    for candidate in _BROWSER_EXE_CANDIDATES:
        if str(candidate) and candidate.is_file():
            return candidate
    return None


def _find_free_port(preferred: int = CDP_DEFAULT_PORT) -> int:
    for candidate in range(preferred, preferred + 16):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", candidate))
                return candidate
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_json(url: str, *, method: str = "GET", timeout_s: float = 2.5) -> Any:
    if not url.startswith("http://127.0.0.1:"):
        raise BrowserConnectionError(f"Non-loopback CDP endpoint rejected: {url}")
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        raw = resp.read().decode("utf-8", errors="replace").strip()
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {"raw": raw}


class CdpBrowserClient:
    """Thread-safe loopback CDP client with persistent WebSocket pooling & console error capture."""

    def __init__(self) -> None:
        self._msg_seq = 0
        self._active_target_by_port: dict[int, str] = {}
        self._ws_lock = threading.Lock()
        self._ws_pool: dict[str, Any] = {}
        self._console_errors: dict[str, deque[dict[str, Any]]] = {}
        self._network_errors: dict[str, deque[dict[str, Any]]] = {}
        self._network_total: dict[str, int] = {}
        self._request_urls: dict[str, dict[str, str]] = {}
        self._visited_urls: dict[str, list[str]] = {}

    def _record_visited_url_locked(self, ws_url: str, url: str) -> None:
        clean = str(url or "").strip()
        if not clean or clean.startswith("about:"):
            return
        visited = self._visited_urls.setdefault(ws_url, [])
        if visited and visited[-1] == clean:
            return
        if clean not in visited:
            visited.append(clean)
            if len(visited) > CDP_VISITED_URLS_LIMIT:
                del visited[0]

    def _record_cdp_event(self, ws_url: str, data: dict[str, Any]) -> None:
        """Capture console, page exception, and network failure events over persistent CDP WS."""
        method = str(data.get("method") or "")
        params = data.get("params")
        if not isinstance(params, dict):
            return
        buf = self._console_errors.setdefault(ws_url, deque(maxlen=CDP_CONSOLE_BUFFER_LIMIT))
        if method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            exc_obj = details.get("exception") or {}
            msg = str(
                exc_obj.get("description") or details.get("text") or "Uncaught page exception"
            )
            buf.append(
                {
                    "kind": "page_error",
                    "text": msg[:400],
                    "url": str(details.get("url") or "")[:200],
                    "line": details.get("lineNumber"),
                }
            )
        elif method == "Runtime.consoleAPICalled":
            level = str(params.get("type") or "").lower()
            if level in ("error", "assert"):
                args = params.get("args") or []
                parts = []
                for a in args[:6]:
                    if isinstance(a, dict):
                        val = a.get("value")
                        if val is None:
                            val = a.get("description") or a.get("type") or ""
                        parts.append(str(val))
                buf.append({"kind": f"console.{level}", "text": " ".join(parts)[:400]})
        elif method == "Log.entryAdded":
            entry = params.get("entry") or {}
            if str(entry.get("level") or "").lower() == "error":
                buf.append(
                    {
                        "kind": f"log.{entry.get('source', 'error')}",
                        "text": str(entry.get("text") or "")[:400],
                        "url": str(entry.get("url") or "")[:200],
                    }
                )
        elif method == "Network.requestWillBeSent":
            req_id = str(params.get("requestId") or "")
            req = params.get("request") or {}
            req_url = str(req.get("url") or "")[:240]
            if req_id and req_url:
                req_map = self._request_urls.setdefault(ws_url, {})
                if len(req_map) >= 200:
                    req_map.pop(next(iter(req_map)))
                req_map[req_id] = req_url
        elif method == "Network.responseReceived":
            self._network_total[ws_url] = self._network_total.get(ws_url, 0) + 1
            resp = params.get("response") or {}
            status = int(resp.get("status") or 0)
            if status >= 400:
                net_buf = self._network_errors.setdefault(
                    ws_url, deque(maxlen=CDP_NETWORK_BUFFER_LIMIT)
                )
                net_buf.append(
                    {
                        "kind": "http_error",
                        "status": status,
                        "status_text": str(resp.get("statusText") or "")[:80],
                        "url": str(resp.get("url") or "")[:240],
                        "resource_type": str(params.get("type") or "")[:40],
                    }
                )
        elif method == "Network.loadingFailed":
            self._network_total[ws_url] = self._network_total.get(ws_url, 0) + 1
            if not params.get("canceled"):
                req_id = str(params.get("requestId") or "")
                req_url = self._request_urls.get(ws_url, {}).get(req_id, "")
                net_buf = self._network_errors.setdefault(
                    ws_url, deque(maxlen=CDP_NETWORK_BUFFER_LIMIT)
                )
                net_buf.append(
                    {
                        "kind": "network_failed",
                        "error_text": str(params.get("errorText") or "Request failed")[:160],
                        "url": req_url[:240],
                        "resource_type": str(params.get("type") or "")[:40],
                    }
                )

    def get_console_errors(self, ws_url: str, *, clear: bool = False) -> list[dict[str, Any]]:
        with self._ws_lock:
            buf = self._console_errors.get(ws_url)
            if not buf:
                return []
            items = list(buf)
            if clear:
                buf.clear()
            return items

    def get_network_errors(self, ws_url: str, *, clear: bool = False) -> list[dict[str, Any]]:
        with self._ws_lock:
            buf = self._network_errors.get(ws_url)
            if not buf:
                return []
            items = list(buf)
            if clear:
                buf.clear()
            return items

    def get_session_facts(self, ws_url: str) -> dict[str, Any]:
        """Return CDP session facts (visited URLs, network failures, console error count)."""
        with self._ws_lock:
            net_errs = list(self._network_errors.get(ws_url) or ())
            con_errs = list(self._console_errors.get(ws_url) or ())
            visited = list(self._visited_urls.get(ws_url) or ())
            total_req = int(self._network_total.get(ws_url, 0))
        return {
            "visited_urls": visited,
            "network_requests_total": total_req,
            "failed_network_count": len(net_errs),
            "failed_network_requests": net_errs,
            "console_error_count": len(con_errs),
        }

    def _close_ws_locked(self, ws_url: str) -> None:
        ws = self._ws_pool.pop(ws_url, None)
        if ws is not None:
            with contextlib.suppress(Exception):
                ws.close()

    def close_all(self) -> None:
        with self._ws_lock:
            for ws_url in list(self._ws_pool.keys()):
                self._close_ws_locked(ws_url)

    def _send_on_ws_locked(
        self,
        ws_url: str,
        ws: Any,
        method: str,
        params: dict[str, Any] | None,
        timeout_s: float,
    ) -> dict[str, Any]:
        self._msg_seq += 1
        msg_id = self._msg_seq
        payload = json.dumps({"id": msg_id, "method": method, "params": params or {}})
        deadline = time.monotonic() + timeout_s
        ws.send(payload)
        while time.monotonic() < deadline:
            check_ready()
            try:
                raw = ws.recv(timeout=min(0.25, max(0.02, deadline - time.monotonic())))
            except TimeoutError:
                continue
            data = json.loads(raw)
            if "method" in data and "id" not in data:
                self._record_cdp_event(ws_url, data)
                continue
            if data.get("id") == msg_id:
                if "error" in data and data["error"]:
                    raise BrowserConnectionError(f"CDP {method} error: {data['error']}")
                result = data.get("result")
                return result if isinstance(result, dict) else {}
        raise BrowserConnectionError(f"CDP {method} timed out after {timeout_s:.1f}s")

    def _get_or_open_ws_locked(self, ws_url: str) -> Any:
        ws = self._ws_pool.get(ws_url)
        if ws is not None:
            return ws
        ws = ws_connect(
            ws_url,
            open_timeout=5.0,
            close_timeout=2.0,
            max_size=16 * 1024 * 1024,
        )
        self._ws_pool[ws_url] = ws
        # Enable console/exception/network listeners once per persistent tab socket
        with contextlib.suppress(Exception):
            self._send_on_ws_locked(ws_url, ws, "Runtime.enable", {}, timeout_s=2.0)
        with contextlib.suppress(Exception):
            self._send_on_ws_locked(ws_url, ws, "Log.enable", {}, timeout_s=2.0)
        with contextlib.suppress(Exception):
            self._send_on_ws_locked(ws_url, ws, "Network.enable", {}, timeout_s=2.0)
        return ws

    def probe_port(self, port: int) -> dict[str, Any] | None:
        if port <= 0 or port > 65535:
            return None
        try:
            data = _http_json(f"http://127.0.0.1:{port}/json/version", timeout_s=1.2)
            if isinstance(data, dict) and ("webSocketDebuggerUrl" in data or "Browser" in data):
                return data
        except Exception:
            return None
        return None

    def discover_port(self, profile: str = "default", port: int | None = None) -> int | None:
        if port is not None and self.probe_port(port):
            return int(port)

        state_path = get_cdp_state_path()
        if state_path.is_file():
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
                saved_port = int(state.get("port") or 0)
                saved_profile = str(state.get("profile") or "default")
                if (
                    saved_port
                    and (saved_profile == profile or profile == "default")
                    and self.probe_port(saved_port)
                ):
                    return saved_port
            except Exception:
                pass

        active_port_file = get_cdp_profile_dir(profile) / "DevToolsActivePort"
        if active_port_file.is_file():
            try:
                first_line = active_port_file.read_text(encoding="utf-8").splitlines()[0].strip()
                parsed_port = int(first_line)
                if self.probe_port(parsed_port):
                    return parsed_port
            except Exception:
                pass

        if profile == "default" and self.probe_port(CDP_DEFAULT_PORT):
            return CDP_DEFAULT_PORT
        return None

    def launch_or_connect(
        self,
        *,
        profile: str = "default",
        url: str | None = None,
        monitor_rect: tuple[int, int, int, int] | None = None,
        port: int | None = None,
    ) -> dict[str, Any]:
        check_ready()
        profile_dir = get_cdp_profile_dir(profile)
        existing_port = self.discover_port(profile=profile, port=port)
        if existing_port is not None:
            if url:
                tab = self.resolve_tab(existing_port)
                self.navigate(tab.ws_url, url)
            return {
                "port": existing_port,
                "profile": profile,
                "profile_dir": str(profile_dir),
                "reused_existing": True,
            }

        exe = find_system_browser_exe()
        if exe is None:
            raise BrowserConnectionError(
                "No signed Google Chrome or Microsoft Edge binary found on host"
            )

        profile_dir.mkdir(parents=True, exist_ok=True)
        chosen_port = int(port) if port is not None else _find_free_port(CDP_DEFAULT_PORT)
        args = [
            str(exe),
            f"--remote-debugging-port={chosen_port}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-default-apps",
            "--new-window",
        ]
        if monitor_rect is not None:
            left, top, width, height = monitor_rect
            win_w = max(800, min(int(width) - 60, 1480))
            win_h = max(600, min(int(height) - 60, 860))
            args.extend(
                [
                    f"--window-position={int(left) + 20},{int(top) + 20}",
                    f"--window-size={win_w},{win_h}",
                ]
            )
        args.append(url or "about:blank")

        proc = subprocess.Popen(
            args,
            shell=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        deadline = time.monotonic() + 6.0
        ready = False
        while time.monotonic() < deadline:
            if self.probe_port(chosen_port) is not None:
                ready = True
                break
            abortable_sleep(0.15)
        if not ready:
            raise BrowserConnectionError(
                f"Chrome/Edge (pid={proc.pid}) did not respond on 127.0.0.1:{chosen_port}"
            )

        state_path = get_cdp_state_path()
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps(
                {
                    "port": chosen_port,
                    "pid": proc.pid,
                    "profile": profile,
                    "profile_dir": str(profile_dir),
                }
            ),
            encoding="utf-8",
        )
        return {
            "port": chosen_port,
            "pid": proc.pid,
            "profile": profile,
            "profile_dir": str(profile_dir),
            "reused_existing": False,
        }

    def list_tabs(self, port: int) -> list[CdpTabInfo]:
        raw = _http_json(f"http://127.0.0.1:{port}/json/list", timeout_s=2.5)
        if not isinstance(raw, list):
            return []
        tabs: list[CdpTabInfo] = []
        for item in raw:
            if not isinstance(item, dict) or item.get("type") != "page":
                continue
            ws_url = str(item.get("webSocketDebuggerUrl") or "").strip()
            tab_url = str(item.get("url") or "")
            if not ws_url or tab_url.startswith("devtools://"):
                continue
            tabs.append(
                CdpTabInfo(
                    target_id=str(item.get("id") or ""),
                    title=str(item.get("title") or ""),
                    url=tab_url,
                    ws_url=ws_url,
                )
            )
        return tabs

    def resolve_tab(self, port: int, target_match: str | None = None) -> CdpTabInfo:
        tabs = self.list_tabs(port)
        if target_match:
            needle = target_match.strip().lower()
            for tab in tabs:
                if (
                    needle in tab.url.lower()
                    or needle in tab.title.lower()
                    or needle in tab.target_id.lower()
                ):
                    self._active_target_by_port[port] = tab.target_id
                    return tab
            raise BrowserConnectionError(f"No browser tab matches '{target_match}'")

        pinned_id = self._active_target_by_port.get(port)
        if pinned_id:
            for tab in tabs:
                if tab.target_id == pinned_id:
                    return tab

        if tabs:
            self._active_target_by_port[port] = tabs[0].target_id
            return tabs[0]

        created: Any = None
        for method in ("PUT", "GET"):
            try:
                created = _http_json(
                    f"http://127.0.0.1:{port}/json/new?about:blank",
                    method=method,
                    timeout_s=2.5,
                )
                break
            except urllib.error.HTTPError:
                continue
        if isinstance(created, dict) and created.get("webSocketDebuggerUrl"):
            tab = CdpTabInfo(
                target_id=str(created.get("id") or ""),
                title=str(created.get("title") or ""),
                url=str(created.get("url") or "about:blank"),
                ws_url=str(created.get("webSocketDebuggerUrl") or ""),
            )
            self._active_target_by_port[port] = tab.target_id
            return tab
        raise BrowserConnectionError(f"No usable page tab on CDP port {port}")

    def close_tab(self, port: int, target_id: str) -> bool:
        try:
            with self._ws_lock:
                for ws_url in list(self._ws_pool.keys()):
                    if target_id and target_id in ws_url:
                        self._close_ws_locked(ws_url)
                        self._console_errors.pop(ws_url, None)
                        self._network_errors.pop(ws_url, None)
                        self._network_total.pop(ws_url, None)
                        self._request_urls.pop(ws_url, None)
                        self._visited_urls.pop(ws_url, None)
            _http_json(f"http://127.0.0.1:{port}/json/close/{target_id}", timeout_s=2.5)
            if self._active_target_by_port.get(port) == target_id:
                self._active_target_by_port.pop(port, None)
            return True
        except Exception as exc:
            raise BrowserConnectionError(f"Failed to close tab {target_id}: {exc}") from exc

    def send_cdp(
        self,
        ws_url: str,
        method: str,
        params: dict[str, Any] | None = None,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        check_ready()
        with self._ws_lock:
            for attempt in range(2):
                try:
                    ws = self._get_or_open_ws_locked(ws_url)
                    return self._send_on_ws_locked(ws_url, ws, method, params, timeout_s)
                except BrowserConnectionError:
                    self._close_ws_locked(ws_url)
                    raise
                except Exception as exc:
                    self._close_ws_locked(ws_url)
                    if attempt == 0:
                        continue
                    raise BrowserConnectionError(f"CDP {method} failed: {exc}") from exc
        raise BrowserConnectionError(f"CDP {method} failed after reconnect")

    def eval_js(
        self,
        ws_url: str,
        expression: str,
        *,
        await_promise: bool = True,
        timeout_s: float = 15.0,
    ) -> Any:
        res = self.send_cdp(
            ws_url,
            "Runtime.evaluate",
            {
                "expression": expression,
                "awaitPromise": await_promise,
                "returnByValue": True,
            },
            timeout_s=timeout_s,
        )
        exc_details = res.get("exceptionDetails")
        if exc_details:
            err_msg = str(
                exc_details.get("exception", {}).get("description")
                or exc_details.get("text")
                or "JavaScript error"
            )
            raise BrowserConnectionError(f"JS exception: {err_msg}")
        return res.get("result", {}).get("value")

    def navigate(self, ws_url: str, url: str, timeout_s: float = 20.0) -> dict[str, Any]:
        check_ready()
        with self._ws_lock:
            buf = self._console_errors.get(ws_url)
            if buf is not None:
                buf.clear()
            net_buf = self._network_errors.get(ws_url)
            if net_buf is not None:
                net_buf.clear()
            self._network_total[ws_url] = 0
            self._request_urls.pop(ws_url, None)
            self._record_visited_url_locked(ws_url, url)
        self.send_cdp(ws_url, "Page.navigate", {"url": url}, timeout_s=timeout_s)
        deadline = time.monotonic() + timeout_s
        last_info: dict[str, Any] = {"ready_state": "loading", "url": url, "title": ""}
        while time.monotonic() < deadline:
            abortable_sleep(0.12)
            with contextlib.suppress(Exception):
                raw = self.eval_js(
                    ws_url,
                    "JSON.stringify({ready_state: document.readyState, "
                    "url: location.href, title: document.title})",
                    await_promise=False,
                    timeout_s=3.0,
                )
                if isinstance(raw, str):
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        last_info = parsed
                        if parsed.get("ready_state") == "complete":
                            return last_info
        return last_info

    def set_viewport(
        self,
        ws_url: str,
        width: int,
        height: int,
        *,
        device_scale_factor: float = 1.0,
        mobile: bool | None = None,
    ) -> dict[str, Any]:
        """Set emulated viewport dimensions via CDP (pass 0,0 to clear override)."""
        check_ready()
        w = int(width)
        h = int(height)
        if w <= 0 or h <= 0:
            self.send_cdp(ws_url, "Emulation.clearDeviceMetricsOverride", {})
            return {"cleared": True, "width": 0, "height": 0, "mobile": False}
        is_mobile = (w <= 520) if mobile is None else bool(mobile)
        self.send_cdp(
            ws_url,
            "Emulation.setDeviceMetricsOverride",
            {
                "width": w,
                "height": h,
                "deviceScaleFactor": float(device_scale_factor),
                "mobile": is_mobile,
            },
        )
        return {
            "cleared": False,
            "width": w,
            "height": h,
            "mobile": is_mobile,
            "device_scale_factor": float(device_scale_factor),
        }

    def wait_for(
        self,
        ws_url: str,
        *,
        selector: str | None = None,
        text: str | None = None,
        url_contains: str | None = None,
        timeout_s: float = CDP_WAIT_DEFAULT_TIMEOUT_S,
    ) -> dict[str, Any]:
        """Event-driven abortable wait until a DOM selector, visible text, or URL appears."""
        check_ready()
        clamped_timeout = min(max(float(timeout_s), 0.2), 20.0)
        t0 = time.monotonic()
        deadline = t0 + clamped_timeout
        js = f"""
(() => {{
  const sel = {json.dumps(selector)};
  const txt = {json.dumps(text)};
  const urlSub = {json.dumps(url_contains)};
  let ok = true;
  if (urlSub) {{
    ok = ok && (location.href || '').toLowerCase().includes(String(urlSub).toLowerCase());
  }}
  if (ok && sel) {{
    let el = null;
    try {{ el = document.querySelector(sel); }} catch (e) {{ el = null; }}
    if (!el) {{
      ok = false;
    }} else {{
      const st = window.getComputedStyle(el);
      const r = el.getBoundingClientRect();
      ok = !!st && st.display !== 'none' && st.visibility !== 'hidden' &&
           r.width > 0 && r.height > 0;
    }}
  }}
  if (ok && txt) {{
    const bodyTxt = (document.body ? (document.body.innerText || '') : '').toLowerCase();
    ok = bodyTxt.includes(String(txt).toLowerCase());
  }}
  return JSON.stringify({{
    matched: ok,
    url: location.href || '',
    title: document.title || '',
    ready_state: document.readyState || ''
  }});
}})()
"""
        while True:
            check_ready()
            with contextlib.suppress(Exception):
                raw = self.eval_js(ws_url, js, await_promise=False, timeout_s=3.0)
                if isinstance(raw, str):
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict) and parsed.get("matched"):
                        parsed["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
                        return parsed
            if time.monotonic() >= deadline:
                desc = selector or text or url_contains or "condition"
                raise BrowserElementNotFoundError(f"wait_for({desc}) timed out")
            abortable_sleep(min(CDP_WAIT_POLL_S, max(0.02, deadline - time.monotonic())))

    def extract_text(
        self,
        ws_url: str,
        *,
        selector: str | None = None,
        text_limit: int = CDP_SNAPSHOT_TEXT_LIMIT,
    ) -> dict[str, Any]:
        """Extract clean innerText and bounding box for a CSS selector (default body)."""
        js = f"""
(() => {{
  const sel = {json.dumps(selector)};
  let el = document.body;
  if (sel) {{
    try {{ el = document.querySelector(sel); }} catch (e) {{ el = null; }}
  }}
  if (!el) return JSON.stringify({{ found: false, text: '' }});
  const r = el.getBoundingClientRect();
  const txt = (el.innerText || el.textContent || '').replace(/\\n{{3,}}/g, '\\n\\n').trim();
  return JSON.stringify({{
    found: true,
    selector: sel || 'body',
    text: txt.slice(0, {int(text_limit)}),
    bbox: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
    url: location.href || '',
    title: document.title || ''
  }});
}})()
"""
        raw = self.eval_js(ws_url, js, await_promise=False)
        if isinstance(raw, str):
            return dict(json.loads(raw))
        return {"found": False, "text": ""}

    def snapshot(
        self,
        ws_url: str,
        *,
        text_limit: int = CDP_SNAPSHOT_TEXT_LIMIT,
        elements_limit: int = CDP_SNAPSHOT_ELEMENTS_LIMIT,
    ) -> dict[str, Any]:
        js = f"""
(() => {{
  function isVis(el) {{
    if (!el || el.nodeType !== 1) return false;
    const st = window.getComputedStyle(el);
    if (!st || st.display === 'none' || st.visibility === 'hidden') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }}
  function cssPath(el) {{
    if (el.id) {{
      try {{ return '#' + CSS.escape(el.id); }} catch (e) {{}}
    }}
    const name = el.getAttribute('name');
    if (name) {{
      const tag = el.tagName.toLowerCase();
      return tag + '[name=' + JSON.stringify(name) + ']';
    }}
    return el.tagName.toLowerCase();
  }}
  function getLabel(el) {{
    let l = '';
    if (el.id) {{
      try {{
        const node = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
        if (node) l = (node.innerText || node.textContent || '').trim();
      }} catch (e) {{}}
    }}
    return l || (el.getAttribute('aria-label') || el.getAttribute('placeholder') || '').trim();
  }}
  const vw = window.innerWidth || 0;
  const vh = window.innerHeight || 0;
  const prev = document.querySelectorAll('[data-arisu-ref]');
  prev.forEach((n) => n.removeAttribute('data-arisu-ref'));
  const rawEls = Array.from(document.querySelectorAll(
    'a[href], button, input, textarea, select, [role="button"], ' +
    '[role="link"], [role="tab"], [role="checkbox"], [role="radio"], ' +
    '[role="slider"], [role="switch"], [role="menuitem"], [role="option"], [onclick]'
  )).filter(isVis).slice(0, {int(elements_limit)});
  const elements = [];
  rawEls.forEach((el, idx) => {{
    const refId = idx + 1;
    el.setAttribute('data-arisu-ref', String(refId));
    const tag = el.tagName.toLowerCase();
    const tp = (el.getAttribute('type') || el.type || '').toLowerCase();
    const ac = (el.getAttribute('autocomplete') || '').toLowerCase();
    const label = getLabel(el);
    const txt = (el.innerText || el.textContent || el.getAttribute('title') || '').trim();
    const hint = [el.name || '', el.id || '', label].join(' ').toLowerCase();
    const isPw = tp === 'password' || ac.includes('password') ||
      /\\b(password|kata\\s*sandi|passcode|pin)\\b/i.test(hint);
    const r = el.getBoundingClientRect();
    const offscreen = (r.bottom < 0 || r.top > vh || r.right < 0 || r.left > vw);
    const item = {{
      ref_id: refId,
      tag: tag,
      type: tp,
      role: (el.getAttribute('role') || '').toLowerCase(),
      text: txt.slice(0, 100),
      label: label.slice(0, 80),
      selector: cssPath(el),
      is_password: isPw,
      href: tag === 'a' ? (el.getAttribute('href') || '').slice(0, 140) : '',
      value: isPw ? '[REDACTED]' : String(el.value || '').slice(0, 80),
      disabled: !!el.disabled,
      offscreen: offscreen,
      bbox: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)]
    }};
    const pressed = el.getAttribute('aria-pressed');
    if (pressed !== null) item.pressed = (pressed === 'true');
    const expanded = el.getAttribute('aria-expanded');
    if (expanded !== null) item.expanded = (expanded === 'true');
    if (tp === 'checkbox' || tp === 'radio' || el.getAttribute('aria-checked') !== null) {{
      item.checked = !!(el.checked || el.getAttribute('aria-checked') === 'true');
    }}
    if (document.activeElement === el || el.getAttribute('aria-current')) {{
      item.active = true;
    }}
    elements.push(item);
  }});
  const bodyText = (document.body ? (document.body.innerText || '') : '').replace(
    /\\n{{3,}}/g, '\\n\\n'
  ).trim().slice(0, {int(text_limit)});
  const docEl = document.documentElement;
  const scrollWidth = docEl ? Math.round(docEl.scrollWidth || 0) : 0;
  const scrollHeight = docEl ? Math.round(docEl.scrollHeight || 0) : 0;
  return JSON.stringify({{
    title: document.title || '',
    url: location.href || '',
    ready_state: document.readyState || '',
    viewport: {{ width: vw, height: vh }},
    scroll_y: Math.round(window.scrollY || 0),
    scroll_width: scrollWidth,
    scroll_height: scrollHeight,
    has_horizontal_overflow: vw > 0 && scrollWidth > vw + 1,
    text_excerpt: bodyText,
    element_count: elements.length,
    elements: elements
  }});
}})()
"""
        raw = self.eval_js(ws_url, js, await_promise=False)
        snap = (
            dict(json.loads(raw))
            if isinstance(raw, str)
            else {"title": "", "url": "", "elements": [], "element_count": 0}
        )
        with self._ws_lock:
            self._record_visited_url_locked(ws_url, str(snap.get("url") or ""))
        errs = self.get_console_errors(ws_url)
        net_errs = self.get_network_errors(ws_url)
        snap["console_errors"] = errs
        snap["console_error_count"] = len(errs)
        snap["failed_network_requests"] = net_errs
        snap["failed_network_count"] = len(net_errs)
        snap["network_requests_total"] = int(self._network_total.get(ws_url, 0))
        return snap

    def inspect_element_security(
        self,
        ws_url: str,
        *,
        ref_id: int | None = None,
        selector: str | None = None,
        text: str | None = None,
    ) -> dict[str, Any]:
        js = f"""
(() => {{
  {_LOCATE_ELEMENT_JS}
  const found = __arisuLocate(
    {json.dumps(ref_id)}, {json.dumps(selector)}, {json.dumps(text)}
  );
  const el = found.el;
  if (!el) return JSON.stringify({{ found: false, is_password: null }});
  const tag = el.tagName.toLowerCase();
  const tp = (el.getAttribute('type') || el.type || '').toLowerCase();
  const ac = (el.getAttribute('autocomplete') || '').toLowerCase();
  const label = found.labelText || '';
  const visible = (el.innerText || el.textContent || el.value || '').trim();
  const hint = [el.name || '', el.id || '', label].join(' ').toLowerCase();
  const isPw = tp === 'password' || ac.includes('password') ||
    /\\b(password|kata\\s*sandi|passcode|pin)\\b/i.test(hint);
  return JSON.stringify({{
    found: true,
    tag: tag,
    type: tp,
    text: visible.slice(0, 120),
    label: label.slice(0, 120),
    is_password: isPw
  }});
}})()
"""
        raw = self.eval_js(ws_url, js, await_promise=False)
        if isinstance(raw, str):
            return dict(json.loads(raw))
        return {"found": False, "is_password": None}

    def click_element(
        self,
        ws_url: str,
        *,
        ref_id: int | None = None,
        selector: str | None = None,
        text: str | None = None,
        trusted: bool = True,
    ) -> dict[str, Any]:
        prep_js = f"""
(() => {{
  {_LOCATE_ELEMENT_JS}
  const found = __arisuLocate(
    {json.dumps(ref_id)}, {json.dumps(selector)}, {json.dumps(text)}
  );
  const el = found.el;
  if (!el) return JSON.stringify({{ found: false }});
  try {{ el.scrollIntoView({{ block: 'center', inline: 'center' }}); }} catch (e) {{}}
  const r = el.getBoundingClientRect();
  const cx = r.left + r.width / 2;
  const cy = r.top + r.height / 2;
  const useDomClick = !({json.dumps(bool(trusted))}) || !(r.width > 0 && r.height > 0);
  if (useDomClick) {{
    try {{ el.focus(); }} catch (e) {{}}
    el.click();
  }}
  return JSON.stringify({{
    found: true,
    clicked_dom: useDomClick,
    cx: cx,
    cy: cy,
    tag: el.tagName.toLowerCase(),
    text: (el.innerText || el.textContent || el.value || '').trim().slice(0, 100),
    url: location.href,
    title: document.title
  }});
}})()
"""
        raw = self.eval_js(ws_url, prep_js, await_promise=False)
        if not isinstance(raw, str):
            return {"clicked": False}
        info = dict(json.loads(raw))
        if not info.get("found"):
            return {"clicked": False}

        delivery = "dom_click"
        if not info.get("clicked_dom"):
            cx = float(info.get("cx") or 0.0)
            cy = float(info.get("cy") or 0.0)
            try:
                self.send_cdp(
                    ws_url,
                    "Input.dispatchMouseEvent",
                    {"type": "mouseMoved", "x": cx, "y": cy},
                )
                self.send_cdp(
                    ws_url,
                    "Input.dispatchMouseEvent",
                    {"type": "mousePressed", "x": cx, "y": cy, "button": "left", "clickCount": 1},
                )
                self.send_cdp(
                    ws_url,
                    "Input.dispatchMouseEvent",
                    {
                        "type": "mouseReleased",
                        "x": cx,
                        "y": cy,
                        "button": "left",
                        "clickCount": 1,
                    },
                )
                delivery = "cdp_trusted_mouse"
            except Exception:
                # Safe fallback to DOM click if Input.dispatchMouseEvent is unavailable
                self.eval_js(
                    ws_url,
                    f"(() => {{ {_LOCATE_ELEMENT_JS} const f = __arisuLocate("
                    f"{json.dumps(ref_id)}, {json.dumps(selector)}, {json.dumps(text)}); "
                    f"if (f.el) {{ try {{ f.el.focus(); }} catch(e) {{}} f.el.click(); }} }})()",
                    await_promise=False,
                )
                delivery = "dom_click_fallback"

        return {
            "clicked": True,
            "delivery": delivery,
            "tag": info.get("tag", ""),
            "text": info.get("text", ""),
            "url": info.get("url", ""),
            "title": info.get("title", ""),
        }

    def fill_element(
        self,
        ws_url: str,
        value: str,
        *,
        ref_id: int | None = None,
        selector: str | None = None,
        text: str | None = None,
        press_enter: bool = False,
    ) -> dict[str, Any]:
        js = f"""
(() => {{
  {_LOCATE_ELEMENT_JS}
  const found = __arisuLocate(
    {json.dumps(ref_id)}, {json.dumps(selector)}, {json.dumps(text)}
  );
  const el = found.el;
  if (!el) return JSON.stringify({{ filled: false }});
  try {{ el.scrollIntoView({{ block: 'center', inline: 'center' }}); }} catch (e) {{}}
  try {{ el.focus(); }} catch (e) {{}}
  const val = {json.dumps(value)};
  const tag = el.tagName.toLowerCase();
  if (tag === 'select') {{
    const opts = Array.from(el.options || []);
    const hit = opts.find(
      (o) => o.value === val || (o.text || '').trim().toLowerCase() === val.toLowerCase()
    );
    el.value = hit ? hit.value : val;
  }} else if (tag === 'textarea') {{
    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')?.set;
    if (setter) setter.call(el, val); else el.value = val;
  }} else if (tag === 'input') {{
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
    if (setter) setter.call(el, val); else el.value = val;
  }} else if (el.isContentEditable) {{
    el.innerText = val;
  }} else {{
    el.value = val;
  }}
  el.dispatchEvent(new Event('input', {{ bubbles: true }}));
  el.dispatchEvent(new Event('change', {{ bubbles: true }}));
  let submitted = false;
  if ({json.dumps(bool(press_enter))}) {{
    const evInit = {{ key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true }};
    el.dispatchEvent(new KeyboardEvent('keydown', evInit));
    el.dispatchEvent(new KeyboardEvent('keyup', evInit));
    if (el.form && typeof el.form.requestSubmit === 'function') {{
      try {{ el.form.requestSubmit(); submitted = true; }} catch (e) {{}}
    }} else if (el.form && typeof el.form.submit === 'function') {{
      try {{ el.form.submit(); submitted = true; }} catch (e) {{}}
    }}
  }}
  return JSON.stringify({{
    filled: true,
    tag: tag,
    chars: val.length,
    submitted: submitted,
    url: location.href,
    title: document.title
  }});
}})()
"""
        raw = self.eval_js(ws_url, js, await_promise=False)
        if isinstance(raw, str):
            return dict(json.loads(raw))
        return {"filled": False}

    def capture_tab_webp(self, ws_url: str, monitor_index: int = 2) -> tuple[dict[str, Any], str]:
        res = self.send_cdp(ws_url, "Page.captureScreenshot", {"format": "png"})
        b64_png = res.get("data")
        if not b64_png:
            raise BrowserConnectionError("CDP Page.captureScreenshot returned empty image data")
        img = Image.open(BytesIO(base64.b64decode(b64_png)))
        shot = prepare_captured_image(img, monitor_index=monitor_index, fmt="webp", mode="clean")
        return shot.to_metadata(), base64.b64encode(shot.data).decode("ascii")


_CDP_CLIENT_SINGLETON: CdpBrowserClient | None = None


def get_cdp_client() -> CdpBrowserClient:
    global _CDP_CLIENT_SINGLETON
    if _CDP_CLIENT_SINGLETON is None:
        _CDP_CLIENT_SINGLETON = CdpBrowserClient()
        atexit.register(_CDP_CLIENT_SINGLETON.close_all)
    return _CDP_CLIENT_SINGLETON
