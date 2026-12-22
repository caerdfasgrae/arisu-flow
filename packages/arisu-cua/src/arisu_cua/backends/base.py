"""Cross-platform backend protocols for Arisu Computer Use (Win32 reference; macOS/Linux ready)."""

from __future__ import annotations

from typing import Any, Literal, Protocol, runtime_checkable

from arisu_cua.display.capture import CapturedImage
from arisu_cua.display.monitors import MonitorInfo


@runtime_checkable
class DisplayBackend(Protocol):
    def enumerate_monitors(self) -> list[MonitorInfo]: ...

    def capture_monitor(
        self,
        mon: MonitorInfo,
        *,
        fmt: Literal["webp", "jpeg"] = "webp",
        max_size: int = 1024,
        mode: Literal["clean", "grid", "som"] = "clean",
        region: list[int] | None = None,
        som_elements: Any = None,
    ) -> CapturedImage: ...


@runtime_checkable
class InputBackend(Protocol):
    def get_cursor_pos(self) -> tuple[int, int]: ...

    def execute_mouse_action(
        self,
        action: Literal["click", "double_click", "right_click", "move", "drag"],
        px_x: int,
        px_y: int,
        *,
        end_px_x: int | None = None,
        end_px_y: int | None = None,
        speed: Literal["natural", "fast"] = "natural",
    ) -> dict[str, Any]: ...

    def execute_keyboard_action(
        self,
        action: Literal["type", "press", "hotkey"],
        *,
        text: str | None = None,
        keys: list[str] | None = None,
        typing_mode: Literal["natural", "fast", "paste"] = "natural",
    ) -> dict[str, Any]: ...


@runtime_checkable
class AccessibilityBackend(Protocol):
    def inspect_tree(
        self,
        mon: MonitorInfo,
        *,
        hwnd: int | None = None,
        max_depth: int = 7,
        max_items: int = 50,
        interactive_only: bool = True,
    ) -> tuple[str, list[Any]]: ...


@runtime_checkable
class PlatformBackend(Protocol):
    name: str
    display: DisplayBackend
    input: InputBackend
    accessibility: AccessibilityBackend
