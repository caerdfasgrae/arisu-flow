"""Tests for Arisu 2.0 Phase 2.2: Speed Tiers, Reactive Batch Ops & Delta ROI Verify."""

from __future__ import annotations

import json
from types import SimpleNamespace

from PIL import Image, ImageDraw

from arisu_cua import server
from arisu_cua.display.capture import record_monitor_capture
from arisu_cua.display.monitors import MonitorInfo
from arisu_cua.display.stream_watcher import ScreenStreamWatcher
from arisu_cua.input import win32_input
from arisu_cua.perception.uia_client import ElementBox
from arisu_cua.safety.killswitch import reset_abort, set_paused


def _dummy_mon() -> MonitorInfo:
    return MonitorInfo(
        index=1,
        device="\\\\.\\DISPLAY1",
        left=0,
        top=0,
        width=1600,
        height=900,
        dpi_x=96,
        dpi_y=96,
        scale_pct=100,
        is_primary=True,
    )


def _dummy_hud() -> SimpleNamespace:
    return SimpleNamespace(
        send_event=lambda *_a, **_kw: None,
        send_cursor_cue=lambda *_a, **_kw: None,
        get_hud_status=lambda: {"running": False},
        consume_approval=lambda **_kw: {"ok": False, "approved": False},
        request_approval=lambda **_kw: {"ok": True},
    )


def test_win32_mouse_fast_speed_skips_glide(monkeypatch) -> None:
    reset_abort()
    set_paused(False)
    sent: list[int] = []
    sleeps: list[float] = []
    monkeypatch.setattr(win32_input, "get_cursor_pos", lambda: (0, 0))
    monkeypatch.setattr(win32_input, "_send_inputs", lambda items: sent.append(len(items)))
    monkeypatch.setattr(win32_input, "abortable_sleep", lambda s: sleeps.append(s))

    vrect = SimpleNamespace(left=0, top=0, width=1600, height=900)
    res = win32_input.execute_mouse_action(
        "click", 1200, 600, v_rect=vrect, smooth=True, speed="fast"
    )
    assert res["speed"] == "fast"
    assert res["glide_steps"] == 1
    assert res["glide_ms"] == 0
    assert sleeps == [0.006]


def test_batch_reactive_ops_if_uia_exists_assert_window_and_pixel_settle(monkeypatch) -> None:
    reset_abort()
    set_paused(False)
    server._BREAKER.reset()
    server._PROBE.reset()

    mon = _dummy_mon()
    mouse_calls: list[dict] = []
    monkeypatch.setattr(server, "_CORNER_FAILSAFE", SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(server, "_DOUBLE_ESC", SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(server, "enumerate_monitors", lambda: [mon])
    monkeypatch.setattr(server, "get_foreground_window_info", lambda: (101, (0, 0, 1600, 900)))
    monkeypatch.setattr(server, "get_foreground_window_title", lambda: "Untitled - Notepad")
    monkeypatch.setattr(server, "get_window_title_at_point", lambda _x, _y: "Untitled - Notepad")
    monkeypatch.setattr(server, "get_cursor_pos", lambda: (400, 300))
    monkeypatch.setattr(server, "list_windows", lambda _m, limit=80: [])
    monkeypatch.setattr(server, "get_hud_client", _dummy_hud)
    monkeypatch.setattr(server, "verify_pre_click_patch", lambda *_a, **_kw: {"checked": False})
    monkeypatch.setattr(server, "_check_target_uipi_at_point", lambda *_a, **_kw: None)
    def _fake_mouse(**kw):
        mouse_calls.append(kw)
        return {"action": kw["action"], "px": [kw["px_x"], kw["px_y"]]}

    monkeypatch.setattr(server, "execute_mouse_action", _fake_mouse)

    # First call: dialog "Save" exists; second call: dialog disappeared
    state = {"calls": 0}
    el_save = ElementBox(
        element_id=1,
        name="Save",
        control_type="ButtonControl",
        automation_id="btnSave",
        bbox_px=(500, 400, 580, 440),
        center_px=(540, 420),
        bbox_norm=(312, 444, 362, 488),
        center_norm=(337, 466),
        is_password=False,
        monitor_index=1,
        window_title="Untitled - Notepad",
    )

    def _inspect_tree(*_a, **_kw):
        state["calls"] += 1
        if state["calls"] == 1:
            return "Untitled - Notepad", [el_save]
        return "Untitled - Notepad", []

    fake_uia = SimpleNamespace(
        inspect_tree=_inspect_tree,
        update_som_registry=lambda _els: None,
        clear_som_registry=lambda: None,
        get_som_element=lambda _id: el_save,
        _som_registry={1: el_save},
    )
    monkeypatch.setattr(server, "get_uia_client", lambda: fake_uia)

    # Fake stream watcher for wait_pixel_settle
    solid = Image.new("RGB", (320, 180), (30, 30, 30))
    watcher = ScreenStreamWatcher(frame_grabber=lambda _m: solid)
    monkeypatch.setattr(server, "get_stream_watcher", lambda: watcher)

    items = server.arisu_cu_batch_actions(
        steps=[
            {"op": "assert_window", "expected_window": "Notepad"},
            {
                "op": "if_uia_exists",
                "name_contains": "Save",
                "then_steps": [{"op": "click", "element_id": 1}],
                "else_steps": [{"op": "sleep", "seconds": 0.01}],
            },
            {"op": "wait_uia_disappear", "name_contains": "Save", "timeout_s": 0.5},
            {"op": "wait_pixel_settle", "timeout_s": 0.5, "stable_ms": 40},
        ],
        expected_window="Notepad",
        speed="fast",
        verify_mode="none",
    )
    data = json.loads(items[0].text)
    assert data["ok"] is True
    assert data["speed"] == "fast"
    assert len(mouse_calls) == 1
    assert mouse_calls[0]["speed"] == "fast"
    ops_done = [s["op"] for s in data["steps"]]
    assert ops_done == [
        "assert_window",
        "if_uia_exists",
        "click",
        "wait_uia_disappear",
        "wait_pixel_settle",
    ]


def test_verify_mode_delta_crops_changed_roi(monkeypatch) -> None:
    reset_abort()
    set_paused(False)
    server._BREAKER.reset()
    server._PROBE.reset()
    mon = _dummy_mon()

    before = Image.new("RGB", (640, 360), (15, 15, 25))
    after = before.copy()
    ImageDraw.Draw(after).rectangle([420, 140, 500, 190], fill=(245, 245, 255))
    record_monitor_capture(mon, before)

    watcher = ScreenStreamWatcher(frame_grabber=lambda _m: after)
    captured_regions: list[list[int] | None] = []

    def _fake_capture_payload(**kw):
        captured_regions.append(kw.get("region"))
        return [
            server.TextContent(
                type="text",
                text=json.dumps(
                    {
                        "ok": True,
                        "mode": kw.get("mode", "grid"),
                        "foreground_window_title": "App",
                        "vision_notice": "ok",
                    }
                ),
            ),
            server.ImageContent(type="image", data="AAAA", mimeType="image/webp"),
        ]

    monkeypatch.setattr(server, "_CORNER_FAILSAFE", SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(server, "_DOUBLE_ESC", SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(server, "enumerate_monitors", lambda: [mon])
    monkeypatch.setattr(server, "get_foreground_window_info", lambda: (101, (0, 0, 1600, 900)))
    monkeypatch.setattr(server, "get_foreground_window_title", lambda: "App")
    monkeypatch.setattr(server, "get_window_title_at_point", lambda _x, _y: "App")
    monkeypatch.setattr(server, "get_cursor_pos", lambda: (100, 100))
    monkeypatch.setattr(server, "list_windows", lambda _m, limit=80: [])
    monkeypatch.setattr(server, "get_hud_client", _dummy_hud)
    monkeypatch.setattr(server, "verify_pre_click_patch", lambda *_a, **_kw: {"checked": False})
    monkeypatch.setattr(server, "_check_target_uipi_at_point", lambda *_a, **_kw: None)
    monkeypatch.setattr(server, "get_stream_watcher", lambda: watcher)
    monkeypatch.setattr(server, "_capture_payload", _fake_capture_payload)
    monkeypatch.setattr(
        server,
        "execute_mouse_action",
        lambda **kw: {"action": kw["action"], "px": [kw["px_x"], kw["px_y"]]},
    )

    items = server.arisu_cu_mouse_action(
        action="click", x=500, y=500, verify_mode="delta", speed="fast"
    )
    assert len(items) == 2
    meta = json.loads(items[0].text)
    assert meta["ok"] is True
    assert meta["inline_verify"]["delta_roi"]["has_change"] is True
    assert meta["inline_verify"]["delta_roi"]["use_crop"] is True
    assert captured_regions[0] is not None
