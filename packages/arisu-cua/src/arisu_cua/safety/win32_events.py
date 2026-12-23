"""Event-driven Win32 foreground window watcher using SetWinEventHook (zero-polling)."""

from __future__ import annotations

import contextlib
import ctypes
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

if sys.platform == "win32":
    from ctypes import wintypes
else:
    wintypes = None  # type: ignore[assignment]

EVENT_SYSTEM_FOREGROUND = 0x0003
WINEVENT_OUTOFCONTEXT = 0x0000
WINEVENT_SKIPOWNPROCESS = 0x0002
WM_QUIT = 0x0012

if sys.platform == "win32":
    _WIN_EVENT_PROC: Any = ctypes.WINFUNCTYPE(
        None,
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.HWND,
        wintypes.LONG,
        wintypes.LONG,
        wintypes.DWORD,
        wintypes.DWORD,
    )
else:
    _WIN_EVENT_PROC = None


def _read_hwnd_title(hwnd: int) -> str:
    if not hwnd:
        return ""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    length = user32.GetWindowTextLengthW(wintypes.HWND(hwnd))
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(wintypes.HWND(hwnd), buf, length + 1)
    return buf.value


@dataclass(frozen=True)
class ForegroundChangeEvent:
    ts: float
    hwnd: int
    title: str


class Win32ForegroundEventWatcher:
    """Zero-polling OS foreground change listener backed by SetWinEventHook."""

    def __init__(
        self,
        *,
        on_change: Callable[[ForegroundChangeEvent], None] | None = None,
        title_reader: Callable[[int], str] = _read_hwnd_title,
    ) -> None:
        self._on_change = on_change
        self._title_reader = title_reader
        self._lock = threading.Lock()
        self._latest: ForegroundChangeEvent | None = None
        self._thread: threading.Thread | None = None
        self._thread_id: int = 0
        self._started_ev = threading.Event()
        self._cb_ref: object | None = None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def latest_event(self) -> ForegroundChangeEvent | None:
        with self._lock:
            return self._latest

    def record_change(self, hwnd: int, title: str | None = None, now: float | None = None) -> None:
        """Record a foreground transition (called by WinEvent hook or tests)."""
        resolved_title = self._title_reader(hwnd) if title is None else str(title)
        ev = ForegroundChangeEvent(
            ts=time.monotonic() if now is None else float(now),
            hwnd=int(hwnd),
            title=resolved_title,
        )
        with self._lock:
            self._latest = ev
        if self._on_change is not None:
            with contextlib.suppress(Exception):
                self._on_change(ev)

    def start(self) -> bool:
        """Start background Win32 message pump with SetWinEventHook(EVENT_SYSTEM_FOREGROUND)."""
        if self.is_running:
            return True
        self._started_ev.clear()

        def _pump() -> None:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            self._thread_id = int(kernel32.GetCurrentThreadId())

            def _cb(_hook, _event, hwnd, _id_obj, _id_child, _ev_thread, _ev_time) -> None:
                if hwnd:
                    self.record_change(int(hwnd))

            cb = _WIN_EVENT_PROC(_cb)
            self._cb_ref = cb
            hook = user32.SetWinEventHook(
                EVENT_SYSTEM_FOREGROUND,
                EVENT_SYSTEM_FOREGROUND,
                0,
                cb,
                0,
                0,
                WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS,
            )
            self._started_ev.set()
            if not hook:
                return
            try:
                msg = wintypes.MSG()
                while user32.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
            finally:
                with contextlib.suppress(Exception):
                    user32.UnhookWinEvent(hook)
                self._cb_ref = None

        self._thread = threading.Thread(target=_pump, daemon=True, name="arisu-win-events")
        self._thread.start()
        self._started_ev.wait(timeout=1.0)
        return self.is_running

    def stop(self) -> None:
        if self._thread_id:
            with contextlib.suppress(Exception):
                ctypes.WinDLL("user32", use_last_error=True).PostThreadMessageW(
                    self._thread_id, WM_QUIT, 0, 0
                )
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        self._thread_id = 0
