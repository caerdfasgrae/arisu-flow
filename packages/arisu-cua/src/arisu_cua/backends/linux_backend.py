"""Linux X11/Xvfb & Headless VPS backend implementing PlatformBackend.

Designed for lightweight Ubuntu/Debian VPS deployments (2 vCPU / 2-4 GB RAM, no GPU):
- Display: `mss` works natively over X11 or virtual display (`Xvfb :99`).
- Input: `xdotool` (checked gracefully via `shutil.which`, abortable via `check_ready()`).
- Accessibility: Optional `AT-SPI2` (`pyatspi`) with safe fallback to empty tree in containers.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from typing import Any, Literal

from arisu_cua.display.capture import CapturedImage, capture_monitor
from arisu_cua.display.monitors import MonitorInfo
from arisu_cua.safety.killswitch import ArisuError, check_ready


def _run_cmd(args: list[str], *, env: dict[str, str] | None = None, timeout_s: float = 5.0) -> str:
    check_ready()
    proc = subprocess.run(
        args,
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout_s,
        check=True,
    )
    return proc.stdout.strip()


class LinuxDisplayBackend:
    """X11 / Xvfb monitor enumeration and capture via mss."""

    def __init__(self, display_env: str | None = None) -> None:
        self._display_env = display_env or os.environ.get("DISPLAY", ":99")

    def enumerate_monitors(self) -> list[MonitorInfo]:
        import mss

        with mss.MSS() as sct:
            # sct.monitors[0] is virtual bounding box; 1..N are physical/virtual monitors
            raw = sct.monitors[1:] if len(sct.monitors) > 1 else sct.monitors
            monitors: list[MonitorInfo] = []
            for idx, m in enumerate(raw, start=1):
                monitors.append(
                    MonitorInfo(
                        index=idx,
                        device=f"X11:{self._display_env}:{idx}",
                        left=int(m["left"]),
                        top=int(m["top"]),
                        width=int(m["width"]),
                        height=int(m["height"]),
                        dpi_x=96,
                        dpi_y=96,
                        scale_pct=100,
                        is_primary=(idx == 1),
                    )
                )
            return monitors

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


class LinuxInputBackend:
    """X11 / Xvfb mouse & keyboard driver backed by xdotool."""

    def __init__(
        self,
        *,
        display_env: str | None = None,
        cmd_runner: Callable[[list[str]], str] | None = None,
        which_fn: Callable[[str], str | None] = shutil.which,
    ) -> None:
        self._display_env = display_env or os.environ.get("DISPLAY", ":99")
        self._which = which_fn
        self._runner = cmd_runner or self._default_run

    def _default_run(self, args: list[str]) -> str:
        env = dict(os.environ)
        env["DISPLAY"] = self._display_env
        return _run_cmd(args, env=env)

    def _require_xdotool(self) -> str:
        exe = self._which("xdotool")
        if not exe:
            raise ArisuError(
                "LINUX_XDOTOOL_MISSING",
                "xdotool is required for Linux X11/Xvfb input (install: apt-get install xdotool)",
            )
        return exe

    def get_cursor_pos(self) -> tuple[int, int]:
        exe = self._require_xdotool()
        out = self._runner([exe, "getmouselocation", "--shell"])
        x, y = 0, 0
        for line in out.splitlines():
            if line.startswith("X="):
                x = int(line.split("=", 1)[1])
            elif line.startswith("Y="):
                y = int(line.split("=", 1)[1])
        return x, y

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
        check_ready()
        exe = self._require_xdotool()
        if action == "move":
            self._runner([exe, "mousemove", str(px_x), str(px_y)])
        elif action == "click":
            self._runner([exe, "mousemove", str(px_x), str(px_y), "click", "1"])
        elif action == "double_click":
            self._runner([exe, "mousemove", str(px_x), str(px_y), "click", "--repeat", "2", "1"])
        elif action == "right_click":
            self._runner([exe, "mousemove", str(px_x), str(px_y), "click", "3"])
        elif action == "drag":
            if end_px_x is None or end_px_y is None:
                raise ValueError("INVALID_DRAG: end_px_x and end_px_y are required for drag")
            self._runner(
                [
                    exe,
                    "mousemove",
                    str(px_x),
                    str(px_y),
                    "mousedown",
                    "1",
                    "mousemove",
                    str(end_px_x),
                    str(end_px_y),
                    "mouseup",
                    "1",
                ]
            )
        else:
            raise ValueError(f"INVALID_ACTION: Unsupported mouse action '{action}'")
        return {"action": action, "px": [px_x, px_y], "speed": speed, "backend": "linux_xdotool"}

    def execute_keyboard_action(
        self,
        action: Literal["type", "press", "hotkey"],
        *,
        text: str | None = None,
        keys: list[str] | None = None,
        typing_mode: Literal["natural", "fast", "paste"] = "natural",
    ) -> dict[str, Any]:
        check_ready()
        exe = self._require_xdotool()
        if action == "type":
            if text is None:
                raise ValueError("INVALID_TYPE: text is required")
            delay = "4" if typing_mode in ("fast", "paste") else "18"
            self._runner([exe, "type", "--delay", delay, "--clearmodifiers", text])
            return {"action": "type", "chars": len(text), "backend": "linux_xdotool"}
        if action == "press":
            if not keys:
                raise ValueError("INVALID_PRESS: keys is required")
            self._runner([exe, "key", str(keys[0])])
            return {"action": "press", "keys": list(keys), "backend": "linux_xdotool"}
        if action == "hotkey":
            if not keys:
                raise ValueError("INVALID_HOTKEY: keys is required")
            combo = "+".join(str(k) for k in keys)
            self._runner([exe, "key", combo])
            return {"action": "hotkey", "keys": list(keys), "backend": "linux_xdotool"}
        raise ValueError(f"INVALID_ACTION: Unsupported keyboard action '{action}'")


class LinuxAccessibilityBackend:
    """Optional AT-SPI2 reader with graceful empty fallback for headless VPS containers."""

    def inspect_tree(
        self,
        mon: MonitorInfo,
        *,
        hwnd: int | None = None,
        max_depth: int = 7,
        max_items: int = 50,
        interactive_only: bool = True,
    ) -> tuple[str, list[Any]]:
        try:
            import pyatspi  # type: ignore[import-not-found]
        except Exception:
            return f"X11-Monitor-{mon.index}", []

        desktop = pyatspi.Registry.getDesktop(0)
        title = getattr(desktop, "name", f"X11-Monitor-{mon.index}") or f"X11-Monitor-{mon.index}"
        return str(title), []


class LinuxPlatformBackend:
    """Linux X11 / Xvfb / VPS Headless PlatformBackend."""

    name = "linux"

    def __init__(self, display_env: str | None = None) -> None:
        self.display = LinuxDisplayBackend(display_env=display_env)
        self.input = LinuxInputBackend(display_env=display_env)
        self.accessibility = LinuxAccessibilityBackend()
