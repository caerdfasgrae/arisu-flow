"""Deterministic App Adapters for Arisu Computer Use 2.2."""

from __future__ import annotations

from arisu_cua.adapters.base import AppAdapter
from arisu_cua.adapters.browser_semantic import BrowserSemanticAdapter
from arisu_cua.adapters.office_adapter import OfficeAdapter
from arisu_cua.adapters.workspace_adapter import WorkspaceAdapter

__all__ = [
    "AppAdapter",
    "BrowserSemanticAdapter",
    "OfficeAdapter",
    "WorkspaceAdapter",
]
