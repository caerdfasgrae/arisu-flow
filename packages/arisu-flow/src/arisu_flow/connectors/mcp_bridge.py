"""Universal MCP bridge connector (`mcp.call`) for invoking any stdio MCP server as a flow step."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from arisu_flow.connectors.base import ConnectorContext, ConnectorRegistry


def _load_mcp_config_file(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists() or not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
        servers = raw.get("mcpServers") if isinstance(raw, dict) else None
        if isinstance(servers, dict):
            return {str(name): cfg for name, cfg in servers.items() if isinstance(cfg, dict)}
    except Exception:
        pass
    return {}


def discover_mcp_servers(extra_config_path: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """Discover configured stdio MCP servers from user registry & installed Antigravity plugins."""
    found: dict[str, dict[str, Any]] = {}

    # 1. Antigravity plugins (~/.gemini/config/plugins/*/mcp_config.json)
    plugins_dir = Path.home() / ".gemini" / "config" / "plugins"
    if plugins_dir.exists():
        for cfg_file in sorted(plugins_dir.glob("*/mcp_config.json")):
            found.update(_load_mcp_config_file(cfg_file))

    # 2. User Arisu Flow registry (~/.arisu-flow/mcp_servers.json) takes priority
    user_reg = Path.home() / ".arisu-flow" / "mcp_servers.json"
    found.update(_load_mcp_config_file(user_reg))

    # 3. Explicit env override or argument takes highest priority
    env_reg = (os.environ.get("ARISU_FLOW_MCP_SERVERS") or "").strip()
    if env_reg:
        found.update(_load_mcp_config_file(Path(env_reg)))
    if extra_config_path:
        found.update(_load_mcp_config_file(Path(extra_config_path)))

    return found


def resolve_server_spec(params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Resolve stdio server spec either from named registry (`server`) or inline `command`."""
    server_name = str(params.get("server") or "").strip()
    inline_cmd = str(params.get("command") or "").strip()

    if inline_cmd:
        spec = {
            "command": inline_cmd,
            "args": [str(a) for a in (params.get("args") or [])],
            "env": {str(k): str(v) for k, v in (params.get("env") or {}).items()},
        }
        return server_name or inline_cmd, spec

    if not server_name:
        raise ValueError("mcp.call requires either 'server' (registered name) or 'command'")

    servers = discover_mcp_servers(params.get("servers_file"))
    spec = servers.get(server_name)
    if not spec or not spec.get("command"):
        available = sorted(servers.keys())
        raise RuntimeError(
            f"MCP server {server_name!r} not found. Available local servers: {available}"
        )
    return server_name, spec


async def _invoke_stdio_tool(
    spec: dict[str, Any],
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    merged_env = dict(os.environ)
    if isinstance(spec.get("env"), dict):
        for k, v in spec["env"].items():
            merged_env[str(k)] = str(v)

    server_params = StdioServerParameters(
        command=str(spec["command"]),
        args=[str(a) for a in (spec.get("args") or [])],
        env=merged_env,
    )
    async with (
        stdio_client(server_params) as (read_stream, write_stream),
        ClientSession(read_stream, write_stream) as session,
    ):
        await session.initialize()
        result = await session.call_tool(tool_name, arguments=arguments)

    text_parts: list[str] = []
    for item in getattr(result, "content", []) or []:
        txt = getattr(item, "text", None)
        if isinstance(txt, str):
            text_parts.append(txt)
    combined_text = "\n".join(text_parts).strip()

    parsed_json: Any = None
    if combined_text.startswith(("{", "[")):
        try:
            parsed_json = json.loads(combined_text)
        except Exception:
            parsed_json = None

    is_error = bool(getattr(result, "isError", False))
    return {
        "ok": not is_error,
        "is_error": is_error,
        "text": combined_text[:20_000],
        "json": parsed_json,
    }


async def mcp_call(params: dict[str, Any], ctx: ConnectorContext) -> dict[str, Any]:
    """Call any tool on a local stdio MCP server (e.g. `arisu-cua`, GitHub, Drive, Notion)."""
    tool_name = str(params.get("tool") or "").strip()
    if not tool_name:
        raise ValueError("mcp.call requires non-empty 'tool'")
    arguments = params.get("arguments") or {}
    if not isinstance(arguments, dict):
        raise ValueError("mcp.call 'arguments' must be a mapping/dict")

    server_name, spec = resolve_server_spec(params)

    if ctx.dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "server": server_name,
            "command": str(spec["command"]),
            "tool": tool_name,
            "arguments": ctx.secrets.redactor.redact_value(arguments),
        }

    res = await _invoke_stdio_tool(spec, tool_name, arguments)
    res["server"] = server_name
    res["tool"] = tool_name
    return ctx.secrets.redactor.redact_value(res)


def register_mcp_connectors(registry: ConnectorRegistry) -> None:
    registry.register(
        "mcp.call",
        mcp_call,
        mutating=True,
        description="Call any tool on a local stdio MCP server (e.g. arisu-cua, GitHub, Drive)",
    )
