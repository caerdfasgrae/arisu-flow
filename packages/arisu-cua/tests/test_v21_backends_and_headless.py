"""Tests for Phase B/C: Cross-platform backend protocols, headless HUD fallback & Win32 events."""

from __future__ import annotations

from arisu_cua.backends import (
    AccessibilityBackend,
    DisplayBackend,
    InputBackend,
    PlatformBackend,
    get_platform_backend,
)
from arisu_cua.hud import broker
from arisu_cua.safety.win32_events import ForegroundChangeEvent, Win32ForegroundEventWatcher


def test_win32_platform_backend_satisfies_protocols() -> None:
    backend = get_platform_backend()
    assert backend.name == "win32"
    assert isinstance(backend, PlatformBackend)
    assert isinstance(backend.display, DisplayBackend)
    assert isinstance(backend.input, InputBackend)
    assert isinstance(backend.accessibility, AccessibilityBackend)


def test_headless_mode_graceful_fallback_without_pyside6(monkeypatch, tmp_path) -> None:
    client = broker.HudBridgeClient(bridge_path=tmp_path / "hud_bridge.json")
    monkeypatch.setattr(broker, "is_hud_gui_available", lambda: False)

    status = client.ensure_hud_running()
    assert status["running"] is False
    assert status["headless_mode"] is True
    assert "PySide6" in status["reason"]


def test_win32_foreground_event_watcher_records_and_notifies() -> None:
    seen: list[ForegroundChangeEvent] = []
    watcher = Win32ForegroundEventWatcher(
        on_change=lambda ev: seen.append(ev),
        title_reader=lambda hwnd: f"Window-{hwnd}",
    )
    watcher.record_change(4242, now=123.4)
    assert watcher.latest_event is not None
    assert watcher.latest_event.hwnd == 4242
    assert watcher.latest_event.title == "Window-4242"
    assert len(seen) == 1

    # Verify real hook thread starts and stops cleanly on Windows without hanging
    assert watcher.start() is True
    watcher.stop()
    assert watcher.is_running is False
