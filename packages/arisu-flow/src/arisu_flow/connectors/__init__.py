"""Default connector registry for Arisu Flow v0.1."""

from __future__ import annotations

from arisu_flow.connectors.base import ConnectorContext, ConnectorRegistry
from arisu_flow.connectors.http import register_http_connectors
from arisu_flow.connectors.lens import register_lens_connectors
from arisu_flow.connectors.llm import register_llm_connectors
from arisu_flow.connectors.mcp_bridge import register_mcp_connectors
from arisu_flow.connectors.notify import register_notify_connectors
from arisu_flow.connectors.state_ops import register_state_connectors


def build_default_registry() -> ConnectorRegistry:
    registry = ConnectorRegistry()
    register_notify_connectors(registry)
    register_http_connectors(registry)
    register_state_connectors(registry)
    register_lens_connectors(registry)
    register_mcp_connectors(registry)
    register_llm_connectors(registry)
    return registry


__all__ = ["ConnectorContext", "ConnectorRegistry", "build_default_registry"]
