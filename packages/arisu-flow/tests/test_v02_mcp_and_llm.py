"""Tests for Arisu Flow v0.2 connectors: universal `mcp.call` bridge & BYOK `llm.complete`."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from arisu_flow.connectors import ConnectorContext, build_default_registry
from arisu_flow.connectors import llm as llm_mod
from arisu_flow.connectors import mcp_bridge as mcp_mod
from arisu_flow.runtime import validate_flow_file
from arisu_flow.secrets import REDACTED, SecretStore
from arisu_flow.state import JsonKVStore

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _make_ctx(tmp_path: Path, env: dict[str, str], *, dry_run: bool = False) -> ConnectorContext:
    return ConnectorContext(
        kv_store=JsonKVStore(tmp_path / "state.json"),
        secrets=SecretStore(env=env),
        dry_run=dry_run,
        run_id="v02test",
        flow_id="v02flow",
    )


def test_mcp_call_resolves_registry_dry_run_and_mocked_invoke(tmp_path: Path, monkeypatch) -> None:
    servers_file = tmp_path / "mcp_servers.json"
    servers_file.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "demo-mcp": {
                        "command": "python",
                        "args": ["-m", "demo_mcp.server"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    reg = build_default_registry()
    # 1. Dry-run previews cleanly and redacts sensitive args without spawning subprocess
    ctx_dry = _make_ctx(tmp_path, {}, dry_run=True)
    dry_res = asyncio.run(
        reg.invoke(
            "mcp.call",
            {
                "server": "demo-mcp",
                "servers_file": str(servers_file),
                "tool": "demo_ping",
                "arguments": {"api_key": "secret_mcp_arg_9999", "query": "hello"},
            },
            ctx_dry,
        )
    )
    assert dry_res["ok"] is True
    assert dry_res["dry_run"] is True
    assert dry_res["server"] == "demo-mcp"
    assert dry_res["arguments"]["api_key"] == REDACTED

    # 2. Live call invokes stdio bridge cleanly
    async def fake_invoke(spec: dict[str, Any], tool_name: str, arguments: dict[str, Any]):
        assert spec["command"] == "python"
        assert tool_name == "demo_ping"
        return {"ok": True, "is_error": False, "text": '{"pong": true}', "json": {"pong": True}}

    monkeypatch.setattr(mcp_mod, "_invoke_stdio_tool", fake_invoke)
    ctx_live = _make_ctx(tmp_path, {}, dry_run=False)
    live_res = asyncio.run(
        reg.invoke(
            "mcp.call",
            {
                "server": "demo-mcp",
                "servers_file": str(servers_file),
                "tool": "demo_ping",
                "arguments": {},
            },
            ctx_live,
        )
    )
    assert live_res["ok"] is True
    assert live_res["json"] == {"pong": True}


def test_llm_complete_optional_fallback_gemini_and_openai_compat(
    tmp_path: Path, monkeypatch
) -> None:
    reg = build_default_registry()

    # 1. Optional mode without any API key degrades cleanly to fallback_text
    ctx_nokey = _make_ctx(tmp_path, {}, dry_run=False)
    fb = asyncio.run(
        reg.invoke(
            "llm.complete",
            {
                "prompt": "Summarize this",
                "optional": True,
                "fallback_text": "Deterministic summary ready",
            },
            ctx_nokey,
        )
    )
    assert fb["ok"] is True
    assert fb["skipped_no_key"] is True
    assert fb["text"] == "Deterministic summary ready"

    # 2. Gemini REST provider (mocked HTTP)
    captured_gemini: dict[str, Any] = {}

    def fake_post_gemini(
        url: str, payload: dict[str, Any], headers: dict[str, str], timeout_s=30.0
    ):
        captured_gemini["url"] = url
        captured_gemini["payload"] = payload
        return {
            "candidates": [{"content": {"parts": [{"text": "Gemini summary ready."}]}}],
            "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 6},
        }

    monkeypatch.setattr(llm_mod, "_post_json", fake_post_gemini)
    fake_gkey = "AIza" + "FakeGeminiKeyForUnitTest1234567890"
    ctx_gem = _make_ctx(tmp_path, {"GEMINI_API_KEY": fake_gkey}, dry_run=False)
    gem_res = asyncio.run(
        reg.invoke(
            "llm.complete",
            {"prompt": "Summarize this release", "system": "Concise"},
            ctx_gem,
        )
    )
    assert gem_res["ok"] is True
    assert gem_res["provider"] == "gemini"
    assert gem_res["text"] == "Gemini summary ready."
    assert "systemInstruction" in captured_gemini["payload"]

    # 3. OpenAI-compatible provider (e.g. Ollama / OpenRouter)
    def fake_post_oai(url: str, payload: dict[str, Any], headers: dict[str, str], timeout_s=30.0):
        assert url == "http://localhost:11434/v1/chat/completions"
        assert payload["model"] == "qwen2.5:7b"
        return {"choices": [{"message": {"content": "Local Ollama summary."}}]}

    monkeypatch.setattr(llm_mod, "_post_json", fake_post_oai)
    ctx_oai = _make_ctx(
        tmp_path,
        {"LLM_BASE_URL": "http://localhost:11434/v1", "LLM_MODEL": "qwen2.5:7b"},
        dry_run=False,
    )
    oai_res = asyncio.run(reg.invoke("llm.complete", {"prompt": "Summarize"}, ctx_oai))
    assert oai_res["ok"] is True
    assert oai_res["provider"] == "openai_compat"
    assert oai_res["text"] == "Local Ollama summary."


def test_v02_example_flows_validate_cleanly() -> None:
    for fname in ("ai_radar_digest.flow.yaml", "mcp_cua_context_alert.flow.yaml"):
        res = validate_flow_file(PROJECT_ROOT / "examples" / fname)
        assert res["ok"] is True, f"Validation failed for {fname}: {res}"
