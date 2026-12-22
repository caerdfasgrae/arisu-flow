"""Tests for Phase A: Universal arisu-cua-init CLI & 9Router/Bearer provider preset."""

from __future__ import annotations

import io
import json
from pathlib import Path

from arisu_cua import cli_init, local_agent


def test_provider_preset_9router_and_bearer_header(monkeypatch) -> None:
    captured_headers: dict[str, str] = {}

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    def _fake_urlopen(req, timeout=15.0):
        captured_headers.update({k.lower(): v for k, v in req.header_items()})
        body = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "expected_window": "Notepad",
                                "steps": [{"op": "type", "text": "hello", "press_enter": False}],
                            }
                        )
                    }
                }
            ]
        }
        return _FakeResp(json.dumps(body).encode("utf-8"))

    monkeypatch.setattr(local_agent.urllib.request, "urlopen", _fake_urlopen)

    url, model, key = local_agent.resolve_provider_config(
        provider="9router", api_key="test-9r-key"
    )
    assert url == "http://127.0.0.1:20128/v1"
    assert model == "auto"
    assert key == "test-9r-key"

    plan = local_agent.plan_with_local_llm(
        "ketik hello",
        base_url=url,
        model=model,
        api_key=key,
        context={"foreground_window": "Notepad", "windows": ["Notepad"], "uia_elements": []},
    )
    assert plan.planner == "local_llm"
    assert captured_headers.get("authorization") == "Bearer test-9r-key"


def test_cli_init_generates_multi_agent_configs_safely(tmp_path: Path) -> None:
    for target in ("antigravity", "claude", "cursor", "opencode", "cmdc"):
        res = cli_init.install_for_agent(target, home_dir=tmp_path, dry_run=False)
        assert res["ok"] is True
        cfg_path = Path(res["target_path"])
        assert cfg_path.exists()
        parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert "arisu-cua" in parsed["mcpServers"]
        assert parsed["mcpServers"]["arisu-cua"]["args"] == ["-m", "arisu_cua.server"]

    printed = cli_init.install_for_agent("print", dry_run=True)
    assert printed["ok"] is True
    assert "arisu-cua" in printed["config"]["mcpServers"]
