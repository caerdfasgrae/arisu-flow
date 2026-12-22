"""Cross-platform backend registry (defaults to Win32 on Windows)."""

from __future__ import annotations

import sys

from arisu_cua.backends.base import (
    AccessibilityBackend,
    DisplayBackend,
    InputBackend,
    PlatformBackend,
)
from arisu_cua.backends.linux_backend import LinuxPlatformBackend
from arisu_cua.backends.win32_backend import Win32PlatformBackend

_BACKEND_SINGLETON: PlatformBackend | None = None


def get_platform_backend() -> PlatformBackend:
    global _BACKEND_SINGLETON
    if _BACKEND_SINGLETON is None:
        if sys.platform == "win32":
            _BACKEND_SINGLETON = Win32PlatformBackend()
        elif sys.platform.startswith("linux"):
            _BACKEND_SINGLETON = LinuxPlatformBackend()
        else:
            raise NotImplementedError(
                f"Platform backend '{sys.platform}' is not yet implemented. "
                "See CONTRIBUTING.md to implement PlatformBackend for macOS."
            )
    return _BACKEND_SINGLETON


__all__ = [
    "AccessibilityBackend",
    "DisplayBackend",
    "InputBackend",
    "LinuxPlatformBackend",
    "PlatformBackend",
    "Win32PlatformBackend",
    "get_platform_backend",
]
