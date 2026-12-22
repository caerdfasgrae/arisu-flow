"""Deterministic tests for Stage 3: LinuxPlatformBackend (X11/Xvfb + xdotool) on any OS."""

from __future__ import annotations

import pytest

from arisu_cua.backends import (
    AccessibilityBackend,
    DisplayBackend,
    InputBackend,
    LinuxPlatformBackend,
    PlatformBackend,
)
from arisu_cua.backends.linux_backend import LinuxInputBackend
from arisu_cua.safety.killswitch import ArisuError, reset_abort, set_paused


def test_linux_platform_backend_satisfies_protocols() -> None:
    backend = LinuxPlatformBackend(display_env=":99")
    assert backend.name == "linux"
    assert isinstance(backend, PlatformBackend)
    assert isinstance(backend.display, DisplayBackend)
    assert isinstance(backend.input, InputBackend)
    assert isinstance(backend.accessibility, AccessibilityBackend)


def test_linux_input_backend_dispatches_xdotool_commands() -> None:
    reset_abort()
    set_paused(False)
    calls: list[list[str]] = []

    def _fake_runner(args: list[str]) -> str:
        calls.append(args)
        if "getmouselocation" in args:
            return "X=640\nY=360\nSCREEN=0\nWINDOW=12345"
        return ""

    inp = LinuxInputBackend(
        display_env=":99",
        cmd_runner=_fake_runner,
        which_fn=lambda _name: "/usr/bin/xdotool",
    )
    assert inp.get_cursor_pos() == (640, 360)

    c_res = inp.execute_mouse_action("click", 200, 300, speed="fast")
    assert c_res["backend"] == "linux_xdotool"
    assert calls[-1] == ["/usr/bin/xdotool", "mousemove", "200", "300", "click", "1"]

    k_res = inp.execute_keyboard_action("hotkey", keys=["ctrl", "s"])
    assert k_res["action"] == "hotkey"
    assert calls[-1] == ["/usr/bin/xdotool", "key", "ctrl+s"]


def test_linux_input_backend_raises_clear_error_when_xdotool_missing() -> None:
    reset_abort()
    set_paused(False)
    inp = LinuxInputBackend(which_fn=lambda _name: None)
    with pytest.raises(ArisuError) as exc_info:
        inp.get_cursor_pos()
    assert exc_info.value.code == "LINUX_XDOTOOL_MISSING"
