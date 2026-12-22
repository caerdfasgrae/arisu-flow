"""State & deduplication connectors backed by Git-friendly JsonKVStore."""

from __future__ import annotations

from typing import Any

from arisu_flow.connectors.base import ConnectorContext, ConnectorRegistry


async def state_dedup(params: dict[str, Any], ctx: ConnectorContext) -> dict[str, Any]:
    key = str(params.get("key") or "").strip()
    if not key:
        raise ValueError("state.dedup requires non-empty 'key'")
    if "value" not in params:
        raise ValueError("state.dedup requires 'value'")

    current = params["value"]
    previous = ctx.kv_store.get(key)
    changed = previous != current
    committed = False
    if changed and not ctx.dry_run:
        ctx.kv_store.set(key, current)
        committed = True

    return {
        "ok": True,
        "key": key,
        "changed": changed,
        "previous": previous,
        "current": current,
        "committed": committed,
        "dry_run": ctx.dry_run,
    }


async def state_get(params: dict[str, Any], ctx: ConnectorContext) -> dict[str, Any]:
    key = str(params.get("key") or "").strip()
    if not key:
        raise ValueError("state.get requires non-empty 'key'")
    entry = ctx.kv_store.get_entry(key)
    default = params.get("default")
    return {
        "ok": True,
        "key": key,
        "exists": entry is not None,
        "value": entry["value"] if isinstance(entry, dict) else default,
        "updated_at": entry.get("updated_at") if isinstance(entry, dict) else None,
    }


async def state_set(params: dict[str, Any], ctx: ConnectorContext) -> dict[str, Any]:
    key = str(params.get("key") or "").strip()
    if not key:
        raise ValueError("state.set requires non-empty 'key'")
    value = params.get("value")
    if ctx.dry_run:
        return {"ok": True, "dry_run": True, "key": key, "value": value, "committed": False}
    entry = ctx.kv_store.set(key, value)
    return {"ok": True, "key": key, "value": entry["value"], "updated_at": entry["updated_at"]}


def register_state_connectors(registry: ConnectorRegistry) -> None:
    registry.register(
        "state.dedup",
        state_dedup,
        mutating=False,
        description="Compare value against Git-friendly JSON KV store and persist on change",
    )
    registry.register(
        "state.get",
        state_get,
        mutating=False,
        description="Read a value from the JSON KV store",
    )
    registry.register(
        "state.set",
        state_set,
        mutating=True,
        description="Write a value to the JSON KV store",
    )
