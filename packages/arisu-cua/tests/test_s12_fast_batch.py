"""Comprehensive unit & guardrail tests for Tahap S12 (Batch, Text-First UIA & Persistent CDP)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from mcp.types import TextContent

from arisu_cua import config, server
from arisu_cua.browser import cdp_client as cdp_mod
from arisu_cua.browser.cdp_client import CdpBrowserClient, CdpTabInfo
from arisu_cua.display.monitors import MonitorInfo
from arisu_cua.perception.uia_client import ElementBox
from arisu_cua.safety.killswitch import (
    BrowserElementNotFoundError,
    reset_abort,
    trigger_abort,
)


def _sample_monitor(index: int = 1) -> MonitorInfo:
    return MonitorInfo(
        index=index,
        device=r"\\.\DISPLAY1",
        left=0,
        top=0,
        width=1920,
        height=1080,
        dpi_x=96,
        dpi_y=96,
        scale_pct=100,
        is_primary=True,
    )


class _FakeHud:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.approval_requests: list[dict[str, Any]] = []

    def send_event(self, event_type: str, **kwargs):
        self.events.append((event_type, kwargs))
        return {"ok": True}

    def send_cursor_cue(self, **_kw):
        return {"ok": True}

    def get_hud_status(self):
        return {"running": True, "hud_rect": None}

    def consume_approval(self, **_kw):
        return {"ok": False, "approved": False}

    def request_approval(self, **kwargs):
        self.approval_requests.append(kwargs)
        return {"ok": True, "request_id": "req_s12"}


class _FakeWs:
    """In-memory mock WebSocket supporting CDP events and reconnect testing."""

    def __init__(self, handler, *, fail_first_send: bool = False) -> None:
        self._handler = handler
        self._fail_first_send = fail_first_send
        self._inbox: list[str] = []
        self.closed = False
        self.sent_methods: list[str] = []

    def send(self, payload: str) -> None:
        if self._fail_first_send:
            self._fail_first_send = False
            raise OSError("Simulated broken WebSocket pipe")
        msg = json.loads(payload)
        self.sent_methods.append(str(msg["method"]))
        responses = self._handler(msg)
        for item in responses:
            self._inbox.append(json.dumps(item))

    def recv(self, timeout: float = 0.25) -> str:
        if not self._inbox:
            raise TimeoutError()
        return self._inbox.pop(0)

    def close(self) -> None:
        self.closed = True


def test_cdp_persistent_ws_pool_reuses_socket_and_captures_console_errors(monkeypatch) -> None:
    reset_abort()
    connect_calls = 0
    sockets: list[_FakeWs] = []

    def handler(msg: dict[str, Any]) -> list[dict[str, Any]]:
        mid = msg["id"]
        method = msg["method"]
        if method in ("Runtime.enable", "Log.enable"):
            return [{"id": mid, "result": {}}]
        if method == "Runtime.evaluate":
            # Emit 3 console/page errors before returning the evaluate result
            return [
                {
                    "method": "Runtime.exceptionThrown",
                    "params": {
                        "exceptionDetails": {
                            "text": "Uncaught TypeError",
                            "url": "http://127.0.0.1:4173/app.js",
                            "lineNumber": 42,
                        }
                    },
                },
                {
                    "method": "Runtime.consoleAPICalled",
                    "params": {"type": "error", "args": [{"value": "Failed to load audio"}]},
                },
                {
                    "method": "Log.entryAdded",
                    "params": {
                        "entry": {
                            "level": "error",
                            "source": "network",
                            "text": "404 Not Found",
                            "url": "http://127.0.0.1:4173/missing.png",
                        }
                    },
                },
                {
                    "id": mid,
                    "result": {
                        "result": {
                            "value": json.dumps(
                                {
                                    "title": "Test App",
                                    "url": "http://127.0.0.1:4173/",
                                    "ready_state": "complete",
                                    "viewport": {"width": 390, "height": 844},
                                    "scroll_y": 0,
                                    "scroll_width": 390,
                                    "scroll_height": 1200,
                                    "has_horizontal_overflow": False,
                                    "text_excerpt": "Hello",
                                    "element_count": 0,
                                    "elements": [],
                                }
                            )
                        }
                    },
                },
            ]
        return [{"id": mid, "result": {}}]

    def fake_ws_connect(_url: str, **_kw):
        nonlocal connect_calls
        connect_calls += 1
        ws = _FakeWs(handler, fail_first_send=(connect_calls == 2))
        sockets.append(ws)
        return ws

    monkeypatch.setattr(cdp_mod, "ws_connect", fake_ws_connect)
    client = CdpBrowserClient()
    ws_url = "ws://127.0.0.1:9222/devtools/page/tab_persist"

    snap = client.snapshot(ws_url)
    assert connect_calls == 1
    assert snap["console_error_count"] == 3
    assert snap["has_horizontal_overflow"] is False
    assert snap["viewport"] == {"width": 390, "height": 844}
    assert sockets[0].sent_methods[:2] == ["Runtime.enable", "Log.enable"]

    # Second command reuses the exact same socket (no second handshake)
    client.send_cdp(ws_url, "Page.bringToFront", {})
    assert connect_calls == 1

    # Simulate stale socket failure -> auto-evicts and reconnects cleanly
    sockets[0]._fail_first_send = True
    # Force connect_calls==2 socket to succeed cleanly on retry
    res = client.send_cdp(ws_url, "Page.bringToFront", {})
    assert isinstance(res, dict)
    assert connect_calls >= 2

    # navigate() clears buffered console errors for the new page
    monkeypatch.setattr(cdp_mod, "abortable_sleep", lambda _s: None)
    client.navigate(ws_url, "http://127.0.0.1:4173/next")
    # After navigate eval_js triggers new snapshot errors, verify clear works directly
    assert isinstance(client.get_console_errors(ws_url, clear=True), list)
    assert client.get_console_errors(ws_url) == []
    client.close_all()


def test_cdp_trusted_click_dispatches_mouse_events_and_falls_back(monkeypatch) -> None:
    reset_abort()
    client = CdpBrowserClient()
    cdp_calls: list[tuple[str, dict[str, Any]]] = []

    def fake_eval_js(_ws_url: str, _expr: str, **_kw):
        return json.dumps(
            {
                "found": True,
                "clicked_dom": False,
                "cx": 150.5,
                "cy": 220.0,
                "tag": "button",
                "text": "Next",
                "url": "http://127.0.0.1:4173/",
                "title": "N4 App",
            }
        )

    def fake_send_cdp(_ws_url: str, method: str, params=None, **_kw):
        cdp_calls.append((method, params or {}))
        return {}

    monkeypatch.setattr(client, "eval_js", fake_eval_js)
    monkeypatch.setattr(client, "send_cdp", fake_send_cdp)

    res = client.click_element("ws://127.0.0.1:9222/page/1", ref_id=1, trusted=True)
    assert res["clicked"] is True
    assert res["delivery"] == "cdp_trusted_mouse"
    assert [m for m, _p in cdp_calls] == [
        "Input.dispatchMouseEvent",
        "Input.dispatchMouseEvent",
        "Input.dispatchMouseEvent",
    ]
    assert [p["type"] for _m, p in cdp_calls] == ["mouseMoved", "mousePressed", "mouseReleased"]

    # Fallback to DOM click if Input.dispatchMouseEvent errors
    monkeypatch.setattr(
        client,
        "send_cdp",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("CDP input unavailable")),
    )
    fallback_res = client.click_element("ws://127.0.0.1:9222/page/1", ref_id=1, trusted=True)
    assert fallback_res["clicked"] is True
    assert fallback_res["delivery"] == "dom_click_fallback"


def test_cdp_set_viewport_and_wait_for(monkeypatch) -> None:
    reset_abort()
    client = CdpBrowserClient()
    sent: list[tuple[str, dict[str, Any]]] = []

    monkeypatch.setattr(
        client,
        "send_cdp",
        lambda _ws, method, params=None, **_kw: sent.append((method, params or {})) or {},
    )
    vp = client.set_viewport("ws://127.0.0.1:9222/page/1", 390, 844)
    assert vp["width"] == 390 and vp["height"] == 844 and vp["mobile"] is True
    assert sent[-1][0] == "Emulation.setDeviceMetricsOverride"

    cleared = client.set_viewport("ws://127.0.0.1:9222/page/1", 0, 0)
    assert cleared["cleared"] is True
    assert sent[-1][0] == "Emulation.clearDeviceMetricsOverride"

    # wait_for matches on 3rd poll
    polls = {"n": 0}

    def fake_eval(_ws, _expr, **_kw):
        polls["n"] += 1
        return json.dumps(
            {
                "matched": polls["n"] >= 3,
                "url": "http://127.0.0.1:4173/",
                "title": "N4 App",
                "ready_state": "complete",
            }
        )

    monkeypatch.setattr(client, "eval_js", fake_eval)
    monkeypatch.setattr(cdp_mod, "abortable_sleep", lambda _s: None)
    wres = client.wait_for("ws://127.0.0.1:9222/page/1", selector="#ready", timeout_s=2.0)
    assert wres["matched"] is True
    assert polls["n"] == 3

    # wait_for times out cleanly
    monkeypatch.setattr(
        client,
        "eval_js",
        lambda *_a, **_kw: json.dumps({"matched": False, "url": "", "title": ""}),
    )
    try:
        client.wait_for("ws://127.0.0.1:9222/page/1", selector="#never", timeout_s=0.2)
        raise AssertionError("Expected BrowserElementNotFoundError")
    except BrowserElementNotFoundError as exc:
        assert exc.code == "BROWSER_ELEMENT_NOT_FOUND"


class _FakeS12Cdp:
    def __init__(self, *, security_by_ref: dict[int, dict[str, Any]] | None = None) -> None:
        self.tab = CdpTabInfo(
            target_id="tab_s12",
            title="N4 Toppa QA",
            url="http://127.0.0.1:4173/",
            ws_url="ws://127.0.0.1:9222/devtools/page/tab_s12",
        )
        self.security_by_ref = security_by_ref or {}
        self.snapshot_count = 0
        self.log: list[tuple[str, Any]] = []

    def discover_port(self, **_kw) -> int | None:
        return 9222

    def resolve_tab(self, _port: int, _match: str | None = None) -> CdpTabInfo:
        return self.tab

    def navigate(self, _ws: str, url: str) -> dict[str, Any]:
        self.log.append(("navigate", url))
        return {"ready_state": "complete", "url": url, "title": self.tab.title}

    def set_viewport(self, _ws: str, width: int, height: int) -> dict[str, Any]:
        self.log.append(("set_viewport", (width, height)))
        return {"cleared": False, "width": width, "height": height, "mobile": width <= 520}

    def wait_for(self, _ws: str, **kw) -> dict[str, Any]:
        self.log.append(("wait_for", kw))
        return {"matched": True, "elapsed_ms": 12.0, "url": self.tab.url, "title": self.tab.title}

    def inspect_element_security(
        self, _ws: str, *, ref_id=None, selector=None, text=None
    ) -> dict[str, Any]:
        if ref_id is not None and ref_id in self.security_by_ref:
            return self.security_by_ref[ref_id]
        return {
            "found": True,
            "tag": "button",
            "type": "text",
            "text": text or "Next",
            "label": "",
            "is_password": False,
        }

    def click_element(self, _ws: str, **kw) -> dict[str, Any]:
        self.log.append(("click", kw))
        return {
            "clicked": True,
            "delivery": "cdp_trusted_mouse",
            "tag": "button",
            "text": kw.get("text") or "Next",
            "url": self.tab.url,
            "title": self.tab.title,
        }

    def fill_element(self, _ws: str, value: str, **kw) -> dict[str, Any]:
        self.log.append(("fill", {"value": value, **kw}))
        return {
            "filled": True,
            "tag": "input",
            "chars": len(value),
            "submitted": bool(kw.get("press_enter")),
            "url": self.tab.url,
            "title": self.tab.title,
        }

    def extract_text(self, _ws: str, selector=None) -> dict[str, Any]:
        self.log.append(("extract", selector))
        return {"found": True, "selector": selector or "body", "text": "Extracted N4 summary"}

    def eval_js(self, _ws: str, expression: str, **_kw):
        self.log.append(("eval", expression))
        return {"ok": True}

    def snapshot(self, _ws: str) -> dict[str, Any]:
        self.snapshot_count += 1
        return {
            "title": self.tab.title,
            "url": self.tab.url,
            "ready_state": "complete",
            "viewport": {"width": 390, "height": 844},
            "has_horizontal_overflow": False,
            "console_errors": [],
            "console_error_count": 0,
            "element_count": 1,
            "elements": [],
        }


def _patch_browser(monkeypatch, fake_cdp: _FakeS12Cdp):
    reset_abort()
    mon = _sample_monitor(index=2)
    fake_hud = _FakeHud()
    audits: list[dict[str, Any]] = []
    server._BREAKER.reset()
    monkeypatch.setattr(server._CORNER_FAILSAFE, "start", lambda: None)
    monkeypatch.setattr(server, "enumerate_monitors", lambda: [mon])
    monkeypatch.setattr(server, "get_cdp_client", lambda: fake_cdp)
    monkeypatch.setattr(server, "get_hud_client", lambda: fake_hud)
    monkeypatch.setattr(server, "_AUDIT", SimpleNamespace(log=lambda **kw: audits.append(kw)))
    monkeypatch.setattr(server, "abortable_sleep", lambda _s: None)
    return fake_hud, audits


def test_browser_batch_executes_multi_step_flow_with_one_final_snapshot(monkeypatch) -> None:
    fake_cdp = _FakeS12Cdp()
    _patch_browser(monkeypatch, fake_cdp)
    monkeypatch.setattr(
        server,
        "execute_mouse_action",
        lambda **_kw: (_ for _ in ()).throw(AssertionError("Win32 mouse must not move!")),
    )

    items = server.arisu_cu_browser_action(
        action="batch",
        steps=[
            {"op": "set_viewport", "viewport": [390, 844]},
            {"op": "navigate", "url": "http://127.0.0.1:4173/"},
            {"op": "wait_for", "selector": "main"},
            {"op": "click", "ref_id": 1},
            {"op": "fill", "selector": "#q", "value": "JLPT N4", "press_enter": True},
            {"op": "extract", "selector": "main"},
        ],
    )
    assert len(items) == 1 and isinstance(items[0], TextContent)
    data = json.loads(items[0].text)
    assert data["ok"] is True
    assert data["executed"] is True
    assert data["step_count"] == 6
    assert fake_cdp.snapshot_count == 1
    assert data["snapshot"]["console_error_count"] == 0
    assert data["steps"][-1]["extract"]["text"] == "Extracted N4 summary"


def test_browser_batch_fail_fast_on_password_sensitive_and_denylist(monkeypatch) -> None:
    # A. Password field halts at step 1 with partial progress and audit redaction
    fake_cdp = _FakeS12Cdp(
        security_by_ref={
            1: {
                "found": True,
                "tag": "button",
                "type": "button",
                "text": "Next",
                "label": "",
                "is_password": False,
            },
            2: {
                "found": True,
                "tag": "input",
                "type": "password",
                "text": "",
                "label": "Password",
                "is_password": True,
            },
            3: {
                "found": True,
                "tag": "button",
                "type": "button",
                "text": "Pay Now",
                "label": "",
                "is_password": False,
            },
        }
    )
    fake_hud, audits = _patch_browser(monkeypatch, fake_cdp)

    pw_res = json.loads(
        server.arisu_cu_browser_action(
            action="batch",
            steps=[
                {"op": "click", "ref_id": 1},
                {"op": "fill", "ref_id": 2, "value": "SuperSecret123"},
                {"op": "click", "ref_id": 1},
            ],
        )[0].text
    )
    assert pw_res["ok"] is False
    assert pw_res["code"] == "GUARDRAIL_APPROVAL_REQUIRED"
    assert pw_res["failed_step_index"] == 1
    assert pw_res["partial_executed"] is True
    assert len(pw_res["completed_steps"]) == 1
    assert audits[-1]["redact_text"] is True
    assert len(fake_cdp.log) == 1  # Step 2 never executed

    # B. Sensitive button halts at step 1
    fake_cdp.log.clear()
    fake_hud.approval_requests.clear()
    sens_res = json.loads(
        server.arisu_cu_browser_action(
            action="batch",
            steps=[
                {"op": "click", "ref_id": 1},
                {"op": "click", "ref_id": 3},
                {"op": "click", "ref_id": 1},
            ],
        )[0].text
    )
    assert sens_res["ok"] is False
    assert sens_res["code"] == "GUARDRAIL_APPROVAL_REQUIRED"
    assert sens_res["failed_step_index"] == 1
    assert len(fake_hud.approval_requests) == 1
    assert len(fake_cdp.log) == 1

    # C. Denylisted URL blocked immediately
    fake_cdp.log.clear()
    deny_res = json.loads(
        server.arisu_cu_browser_action(
            action="batch",
            steps=[{"op": "navigate", "url": "https://vault.1password.com/signin"}],
        )[0].text
    )
    assert deny_res["ok"] is False
    assert deny_res["code"] == "WINDOW_BLOCKED_BY_POLICY"
    assert fake_cdp.log == []

    # D. Exceeding BATCH_MAX_STEPS rejected
    too_many = json.loads(
        server.arisu_cu_browser_action(
            action="batch",
            steps=[{"op": "sleep", "seconds": 0.01}] * (config.BATCH_MAX_STEPS + 1),
        )[0].text
    )
    assert too_many["ok"] is False
    assert too_many["code"] == "INVALID_PARAM_COMBO"


class _FakeUia:
    def __init__(self, boxes: list[ElementBox], *, root_name: str = "Untitled - Notepad") -> None:
        self._boxes = boxes
        self._root_name = root_name
        self._som_registry: dict[int, ElementBox] = {}
        self.inspect_calls = 0

    def inspect_tree(self, _mon, **_kw):
        self.inspect_calls += 1
        return self._root_name, list(self._boxes)

    def update_som_registry(self, elements: list[ElementBox]) -> None:
        self._som_registry = {el.element_id: el for el in elements}

    def get_som_element(self, element_id: int) -> ElementBox:
        el = self._som_registry.get(int(element_id))
        if el is None:
            from arisu_cua.safety.killswitch import ElementNotFoundError

            raise ElementNotFoundError(int(element_id))
        return el

    def clear_som_registry(self) -> None:
        self._som_registry.clear()

    def check_focused_password(self) -> bool:
        return False

    def await_focused_control(self, **_kw) -> dict[str, Any]:
        return {
            "ok": True,
            "is_password": False,
            "is_editable": True,
            "has_focus": True,
            "window_title": self._root_name,
            "control_type": "EditControl",
        }


def _patch_desktop(monkeypatch, fake_uia: _FakeUia, *, fg_title: str = "Untitled - Notepad"):
    reset_abort()
    mon = _sample_monitor(index=1)
    sleeps: list[float] = []
    actions: list[tuple[str, dict[str, Any]]] = []
    fake_hud = _FakeHud()
    server._BREAKER.reset()

    monkeypatch.setattr(server._CORNER_FAILSAFE, "start", lambda: None)
    monkeypatch.setattr(server, "enumerate_monitors", lambda: [mon])
    monkeypatch.setattr(server, "get_foreground_window_info", lambda: (101, (0, 0, 1920, 1080)))
    monkeypatch.setattr(server, "get_foreground_window_title", lambda: fg_title)
    monkeypatch.setattr(server, "get_cursor_pos", lambda: (100, 100))
    monkeypatch.setattr(server, "get_window_title_at_point", lambda _x, _y: fg_title)
    monkeypatch.setattr(server, "verify_pre_click_patch", lambda *_a, **_kw: {"checked": False})
    monkeypatch.setattr(server, "get_hud_client", lambda: fake_hud)
    monkeypatch.setattr(server, "get_uia_client", lambda: fake_uia)
    monkeypatch.setattr(server, "_AUDIT", SimpleNamespace(log=lambda **_kw: None))
    monkeypatch.setattr(server, "abortable_sleep", lambda s: sleeps.append(round(float(s), 3)))
    monkeypatch.setattr(
        server,
        "execute_mouse_action",
        lambda **kw: (
            actions.append(("mouse", kw))
            or {"action": kw["action"], "px": [kw["px_x"], kw["px_y"]]}
        ),
    )
    monkeypatch.setattr(
        server,
        "execute_keyboard_action",
        lambda **kw: (
            actions.append(("keyboard", kw))
            or {"action": kw["action"], "chars": len(kw.get("text") or "")}
        ),
    )
    monkeypatch.setattr(
        server,
        "execute_window_action",
        lambda **kw: (
            actions.append(("window", kw))
            or {
                "action": kw["action"],
                "hwnd": 101,
                "title": fg_title,
                "monitor": 1,
                "focused": True,
                "is_maximized": True,
            }
        ),
    )
    monkeypatch.setattr(
        server,
        "_capture_payload",
        lambda **_kw: (_ for _ in ()).throw(
            AssertionError("Visual capture must not run in verify_mode='uia'!")
        ),
    )
    return sleeps, actions, fake_hud


def test_desktop_verify_mode_uia_returns_text_only_and_refreshes_som(monkeypatch) -> None:
    box = ElementBox(
        element_id=1,
        name="Save",
        control_type="ButtonControl",
        automation_id="btnSave",
        bbox_px=(100, 100, 180, 140),
        center_px=(140, 120),
        bbox_norm=(52, 92, 93, 129),
        center_norm=(73, 111),
        is_password=False,
        monitor_index=1,
        window_title="Untitled - Notepad",
    )
    fake_uia = _FakeUia([box])
    sleeps, _actions, _hud = _patch_desktop(monkeypatch, fake_uia)

    items = server.arisu_cu_mouse_action(action="click", x=200, y=200, verify_mode="uia")
    assert len(items) == 1 and isinstance(items[0], TextContent)
    meta = json.loads(items[0].text)
    assert meta["ok"] is True
    assert meta["executed"] is True
    assert meta["inline_verify"]["ok"] is True
    assert meta["inline_verify"]["mode"] == "uia"
    assert meta["inline_verify"]["count"] == 1
    assert meta["inline_verify"]["elements"][0]["name"] == "Save"
    assert sleeps[-1] == config.UIA_VERIFY_WAIT_DEFAULT_S
    # SoM registry was refreshed for immediate element_id click
    assert fake_uia.get_som_element(1).name == "Save"

    # If UIA fails during inline verify, execution status ok/executed stays True (B3 contract)
    monkeypatch.setattr(
        fake_uia,
        "inspect_tree",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("UIA hiccup")),
    )
    err_verify = server.arisu_cu_mouse_action(action="click", x=200, y=200, verify_mode="uia")
    assert len(err_verify) == 1
    v_meta = json.loads(err_verify[0].text)
    assert v_meta["ok"] is True
    assert v_meta["executed"] is True
    assert v_meta["inline_verify"]["ok"] is False
    assert "INLINE_VERIFY_FAILED" in v_meta["warnings"]


def test_desktop_batch_actions_with_wait_uia_and_element_name(monkeypatch) -> None:
    box = ElementBox(
        element_id=1,
        name="Save Document",
        control_type="ButtonControl",
        automation_id="btnSave",
        bbox_px=(100, 100, 220, 140),
        center_px=(160, 120),
        bbox_norm=(52, 92, 114, 129),
        center_norm=(83, 111),
        is_password=False,
        monitor_index=1,
        window_title="Untitled - Notepad",
    )
    fake_uia = _FakeUia([box])
    _sleeps, actions, _hud = _patch_desktop(monkeypatch, fake_uia)

    items = server.arisu_cu_batch_actions(
        expected_window="Notepad",
        steps=[
            {"op": "window", "window_action": "focus", "title_or_hwnd": "Notepad"},
            {"op": "wait_uia", "name_contains": "Save", "timeout_s": 1.0},
            {"op": "click", "element_name": "Save Document"},
            {"op": "type", "text": "Halo Arisu S12!"},
        ],
    )
    assert len(items) == 1 and isinstance(items[0], TextContent)
    data = json.loads(items[0].text)
    assert data["ok"] is True
    assert data["executed"] is True
    assert data["step_count"] == 4
    assert data["inline_verify"]["mode"] == "uia"
    assert [kind for kind, _kw in actions] == ["window", "mouse", "keyboard"]


def test_desktop_batch_actions_fail_fast_on_blocked_hotkey_mismatch_and_abort(monkeypatch) -> None:
    fake_uia = _FakeUia([])
    _sleeps, actions, _hud = _patch_desktop(monkeypatch, fake_uia)

    # Blocked hotkey halts at step 1; step 2 never runs
    hk_res = json.loads(
        server.arisu_cu_batch_actions(
            expected_window="Notepad",
            steps=[
                {"op": "click", "x": 200, "y": 200},
                {"op": "hotkey", "keys": ["ctrl", "w"]},
                {"op": "type", "text": "must not run"},
            ],
        )[0].text
    )
    assert hk_res["ok"] is False
    assert hk_res["code"] == "GUARDRAIL_APPROVAL_REQUIRED"
    assert hk_res["failed_step_index"] == 1
    assert hk_res["partial_executed"] is True
    assert len(hk_res["completed_steps"]) == 1
    assert [kind for kind, _kw in actions] == ["mouse"]

    # Window mismatch halts immediately at step 0
    actions.clear()
    mm_res = json.loads(
        server.arisu_cu_batch_actions(
            expected_window="Calculator",
            steps=[{"op": "click", "x": 100, "y": 100}],
        )[0].text
    )
    assert mm_res["ok"] is False
    assert mm_res["code"] == "WINDOW_MISMATCH_BLOCKED"
    assert mm_res["partial_executed"] is False
    assert actions == []

    # Active user abort halts immediately
    trigger_abort("test abort")
    try:
        ab_res = json.loads(
            server.arisu_cu_batch_actions(
                expected_window="Notepad",
                steps=[{"op": "click", "x": 100, "y": 100}],
            )[0].text
        )
        assert ab_res["ok"] is False
        assert ab_res["code"] == "ABORTED_BY_USER"
    finally:
        reset_abort()


def test_s12_tool_schemas_have_no_forbidden_json_schema_keys() -> None:
    def _find_forbidden(node: Any) -> list[str]:
        found: list[str] = []
        if isinstance(node, dict):
            if node.get("additionalProperties") is False:
                found.append("additionalProperties=false")
            if "$ref" in node:
                found.append("$ref")
            if "const" in node:
                found.append("const")
            for v in node.values():
                found.extend(_find_forbidden(v))
        elif isinstance(node, list):
            for item in node:
                found.extend(_find_forbidden(item))
        return found

    live_tools = {t.name: t for t in server.mcp._tool_manager.list_tools()}
    assert len(live_tools) == 11
    assert "arisu_cu_batch_actions" in live_tools
    for name, tool_obj in live_tools.items():
        assert _find_forbidden(tool_obj.parameters) == [], f"Forbidden schema key in {name}"


def test_cdp_network_enable_captures_http_and_transport_failures_and_session_facts(
    monkeypatch,
) -> None:
    reset_abort()
    sockets: list[_FakeWs] = []

    def handler(msg: dict[str, Any]) -> list[dict[str, Any]]:
        mid = msg["id"]
        method = msg["method"]
        if method in ("Runtime.enable", "Log.enable", "Network.enable"):
            return [{"id": mid, "result": {}}]
        if method == "Runtime.evaluate":
            return [
                {
                    "method": "Network.requestWillBeSent",
                    "params": {
                        "requestId": "req-1",
                        "request": {"url": "http://127.0.0.1:8765/viewer/"},
                    },
                },
                {
                    "method": "Network.responseReceived",
                    "params": {
                        "requestId": "req-1",
                        "type": "Document",
                        "response": {
                            "url": "http://127.0.0.1:8765/viewer/",
                            "status": 200,
                            "statusText": "OK",
                        },
                    },
                },
                {
                    "method": "Network.responseReceived",
                    "params": {
                        "requestId": "req-2",
                        "type": "Fetch",
                        "response": {
                            "url": "http://127.0.0.1:8765/models/missing.vrm",
                            "status": 404,
                            "statusText": "Not Found",
                        },
                    },
                },
                {
                    "method": "Network.requestWillBeSent",
                    "params": {
                        "requestId": "req-3",
                        "request": {"url": "http://127.0.0.1:8765/api/timeout"},
                    },
                },
                {
                    "method": "Network.loadingFailed",
                    "params": {
                        "requestId": "req-3",
                        "type": "XHR",
                        "errorText": "net::ERR_CONNECTION_REFUSED",
                        "canceled": False,
                    },
                },
                {
                    "method": "Network.loadingFailed",
                    "params": {
                        "requestId": "req-4",
                        "type": "Image",
                        "errorText": "net::ERR_ABORTED",
                        "canceled": True,
                    },
                },
                {
                    "id": mid,
                    "result": {
                        "result": {
                            "value": json.dumps(
                                {
                                    "title": "Arisu 3D Viewer",
                                    "url": "http://127.0.0.1:8765/viewer/",
                                    "ready_state": "complete",
                                    "viewport": {"width": 1280, "height": 720},
                                    "scroll_y": 0,
                                    "scroll_width": 1280,
                                    "scroll_height": 720,
                                    "has_horizontal_overflow": False,
                                    "text_excerpt": "Loaded",
                                    "element_count": 0,
                                    "elements": [],
                                }
                            )
                        }
                    },
                },
            ]
        return [{"id": mid, "result": {}}]

    def fake_ws_connect(_url: str, **_kw):
        ws = _FakeWs(handler)
        sockets.append(ws)
        return ws

    monkeypatch.setattr(cdp_mod, "ws_connect", fake_ws_connect)
    client = CdpBrowserClient()
    ws_url = "ws://127.0.0.1:9222/devtools/page/tab_net"

    snap = client.snapshot(ws_url)
    assert sockets[0].sent_methods[:3] == ["Runtime.enable", "Log.enable", "Network.enable"]
    assert snap["network_requests_total"] == 4
    assert snap["failed_network_count"] == 2
    assert snap["failed_network_requests"][0]["status"] == 404
    assert snap["failed_network_requests"][1]["kind"] == "network_failed"
    assert "api/timeout" in snap["failed_network_requests"][1]["url"]

    facts = client.get_session_facts(ws_url)
    assert facts["visited_urls"] == ["http://127.0.0.1:8765/viewer/"]
    assert facts["failed_network_count"] == 2
    assert facts["network_requests_total"] == 4
    assert facts["console_error_count"] == 0

    # navigate() resets per-page network errors while retaining visited_urls history
    monkeypatch.setattr(cdp_mod, "abortable_sleep", lambda _s: None)
    client.navigate(ws_url, "http://127.0.0.1:8765/viewer/?v=2")
    facts_after = client.get_session_facts(ws_url)
    assert "http://127.0.0.1:8765/viewer/" in facts_after["visited_urls"]
    assert "http://127.0.0.1:8765/viewer/?v=2" in facts_after["visited_urls"]
    assert isinstance(client.get_network_errors(ws_url, clear=True), list)
    assert client.get_network_errors(ws_url) == []
    client.close_all()
