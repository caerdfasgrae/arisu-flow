"""Base protocol for deterministic App Adapters (sub-second zero-mouse fast paths)."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class AppAdapter(Protocol):
    name: str

    def supports(self, target: str) -> bool: ...

    def execute(self, action: str, params: dict[str, Any]) -> dict[str, Any]: ...
