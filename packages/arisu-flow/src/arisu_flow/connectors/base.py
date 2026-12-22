"""Connector protocol, execution context, and registry."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from arisu_flow.secrets import SecretStore
from arisu_flow.state import JsonKVStore

ConnectorFn = Callable[[dict[str, Any], "ConnectorContext"], Awaitable[dict[str, Any]]]


@dataclass
class ConnectorContext:
    kv_store: JsonKVStore
    secrets: SecretStore
    dry_run: bool = False
    run_id: str = ""
    flow_id: str = ""


@dataclass(frozen=True)
class ConnectorEntry:
    name: str
    handler: ConnectorFn
    mutating: bool = False
    description: str = ""


class ConnectorNotFoundError(KeyError):
    """Raised when a flow references an unregistered connector action."""


class ConnectorRegistry:
    def __init__(self) -> None:
        self._entries: dict[str, ConnectorEntry] = {}

    def register(
        self,
        name: str,
        handler: ConnectorFn,
        *,
        mutating: bool = False,
        description: str = "",
    ) -> None:
        self._entries[name] = ConnectorEntry(
            name=name,
            handler=handler,
            mutating=mutating,
            description=description,
        )

    def has(self, name: str) -> bool:
        return name in self._entries

    def list_connectors(self) -> list[dict[str, Any]]:
        return [
            {
                "name": e.name,
                "mutating": e.mutating,
                "description": e.description,
            }
            for e in sorted(self._entries.values(), key=lambda item: item.name)
        ]

    async def invoke(
        self,
        name: str,
        params: dict[str, Any],
        ctx: ConnectorContext,
    ) -> dict[str, Any]:
        entry = self._entries.get(name)
        if entry is None:
            raise ConnectorNotFoundError(
                f"Unknown connector {name!r}. Available: {sorted(self._entries)}"
            )
        return await entry.handler(params, ctx)
