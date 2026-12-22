"""Unit tests for Arisu 2.0 Local Open-Source Driver (Zero Giant AI)."""

from __future__ import annotations

import io
import json

from arisu_cua import local_agent


def test_deterministic_planner_parses_open_and_type() -> None:
    plan = local_agent.plan_deterministic("buka notepad lalu ketik Halo Arisu 2.0!")
    assert plan is not None
    assert plan.planner == "deterministic"
    assert plan.expected_window == "Notepad"
    assert plan.speed == "fast"
    ops = [s["op"] for s in plan.steps]
    assert ops == ["window", "wait_pixel_settle", "type", "wait_pixel_settle"]
    assert plan.steps[2]["text"] == "Halo Arisu 2.0!"


def test_deterministic_planner_parses_click_uia_and_scroll() -> None:
    click_plan = local_agent.plan_deterministic("klik Save di Notepad")
    assert click_plan is not None
    assert click_plan.expected_window == "Notepad"
    assert [s["op"] for s in click_plan.steps] == [
        "window",
        "wait_uia",
        "click",
        "wait_pixel_settle",
    ]
    assert click_plan.steps[2]["element_name"] == "Save"

    scroll_plan = local_agent.plan_deterministic("scroll bawah di Chrome")
    assert scroll_plan is not None
    assert scroll_plan.steps[-1]["direction"] == "down"


def test_local_llm_planner_parses_compact_json_response(monkeypatch) -> None:
    fake_response = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "expected_window": "Calculator",
                            "steps": [
                                {"op": "window", "window_action": "focus", "title_or_hwnd": "Calc"},
                                {"op": "type", "text": "25*4", "press_enter": True},
                            ],
                        }
                    )
                }
            }
        ]
    }

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(
        local_agent.urllib.request,
        "urlopen",
        lambda _req, timeout=15.0: _FakeResp(json.dumps(fake_response).encode("utf-8")),
    )

    plan = local_agent.plan_with_local_llm(
        "hitung 25 kali 4",
        base_url="http://127.0.0.1:11434/v1",
        model="qwen2.5:1.5b",
        context={"foreground_window": "Calculator", "windows": ["Calculator"], "uia_elements": []},
    )
    assert plan.planner == "local_llm"
    assert plan.expected_window == "Calculator"
    assert len(plan.steps) == 2


def test_run_local_task_executes_via_arisu_v2_batch(monkeypatch) -> None:
    called: list[dict] = []
    monkeypatch.setattr(
        local_agent.server,
        "arisu_cu_session_control",
        lambda **_kw: json.dumps({"ok": True}),
    )
    def _fake_batch(**kw):
        called.append(kw)
        payload = json.dumps({"ok": True, "step_count": len(kw["steps"])})
        return [local_agent.server.TextContent(type="text", text=payload)]

    monkeypatch.setattr(local_agent.server, "arisu_cu_batch_actions", _fake_batch)

    res = local_agent.run_local_task("buka notepad lalu ketik Zero Giant AI")
    assert res["ok"] is True
    assert res["planner"] == "deterministic"
    assert len(called) == 1
    assert called[0]["speed"] == "fast"
