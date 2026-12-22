"""Win32 reference implementation of PlatformBackend (Display + Input + UIA)."""

from __future__ import annotations

from typing import Any, Literal

from arisu_cua.display.capture import CapturedImage, capture_monitor
from arisu_cua.display.monitors import MonitorInfo, enumerate_monitors
from arisu_cua.input.win32_input import (
    execute_keyboard_action,
    execute_mouse_action,
    get_cursor_pos,
)
from arisu_cua.perception.uia_client import get_uia_client


class Win32DisplayBackend:
    def enumerate_monitors(self) -> list[MonitorInfo]:
        return enumerate_monitors()

    def capture_monitor(
        self,
        mon: MonitorInfo,
        *,
        fmt: Literal["webp", "jpeg"] = "webp",
        max_size: int = 1024,
        mode: Literal["clean", "grid", "som"] = "clean",
        region: list[int] | None = None,
        som_elements: Any = None,
    ) -> CapturedImage:
        return capture_monitor(
            mon,
            fmt=fmt,
            max_size=max_size,
            mode=mode,
            region=region,
            som_elements=som_elements,
        )


class Win32InputBackend:
    def get_cursor_pos(self) -> tuple[int, int]:
        return get_cursor_pos()

    def execute_mouse_action(
        self,
        action: Literal["click", "double_click", "right_click", "move", "drag"],
        px_x: int,
        px_y: int,
        *,
        end_px_x: int | None = None,
        end_px_y: int | None = None,
        speed: Literal["natural", "fast"] = "natural",
    ) -> dict[str, Any]:
        return execute_mouse_action(
            action=action,
            px_x=px_x,
            px_y=px_y,
            end_px_x=end_px_x,
            end_px_y=end_px_y,
            speed=speed,
        )

    def execute_keyboard_action(
        self,
        action: Literal["type", "press", "hotkey"],
        *,
        text: str | None = None,
        keys: list[str] | None = None,
        typing_mode: Literal["natural", "fast", "paste"] = "natural",
    ) -> dict[str, Any]:
        return execute_keyboard_action(
            action=action,
            text=text,
            keys=keys,
            typing_mode=typing_mode,
        )


class Win32AccessibilityBackend:
    def inspect_tree(
        self,
        mon: MonitorInfo,
        *,
        hwnd: int | None = None,
        max_depth: int = 7,
        max_items: int = 50,
        interactive_only: bool = True,
    ) -> tuple[str, list[Any]]:
        return get_uia_client().inspect_tree(
            mon,
            hwnd=hwnd,
            max_depth=max_depth,
            max_items=max_items,
            interactive_only=interactive_only,
        )


class Win32PlatformBackend:
    """Default Windows 10/11 backend implementing PlatformBackend."""

    name = "win32"

    def __init__(self) -> None:
        self.display = Win32DisplayBackend()
        self.input = Win32InputBackend()
        self.accessibility = Win32AccessibilityBackend()
