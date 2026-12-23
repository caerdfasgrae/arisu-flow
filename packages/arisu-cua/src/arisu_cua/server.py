"""Arisu Computer Use — FastMCP Stdio Server (S1-S5 Complete Core, UIA, HUD & Guardrails)."""

from __future__ import annotations

import atexit
import base64
import json
import sys
import time
import uuid
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

# Keep MCP stdio stdout strictly clean for JSON-RPC frames
_ORIGINAL_STDOUT = sys.stdout
sys.stdout = sys.stderr

from mcp.server.fastmcp import FastMCP
from mcp.types import ImageContent, TextContent, ToolAnnotations
from pydantic import Field

from arisu_cua.browser import firecrawl_client, get_cdp_client, lens_engine
from arisu_cua.config import (
    BATCH_MAX_STEPS,
    CDP_WAIT_DEFAULT_TIMEOUT_S,
    DEFAULT_IMAGE_FORMAT,
    DEFAULT_MAX_SIZE,
    DEFAULT_WAIT_SECONDS,
    FOCUS_POLL_S,
    FOCUS_WAIT_MAX_S,
    MAX_WAIT_SECONDS,
    UIA_VERIFY_MAX_DEPTH,
    UIA_VERIFY_MAX_ITEMS,
    UIA_VERIFY_WAIT_DEFAULT_S,
    WINDOW_ENUM_LIMIT,
    WINDOW_VERIFY_DEFAULT_S,
)
from arisu_cua.display.capture import (
    capture_monitor,
    clear_capture_cache,
    get_cached_monitor_frame,
    verify_pre_click_patch,
)
from arisu_cua.display.monitors import (
    enable_per_monitor_dpi_v2,
    enumerate_monitors,
    get_virtual_screen_rect,
    norm_to_physical,
    physical_to_norm,
    resolve_monitor,
)
from arisu_cua.display.stream_watcher import compute_delta_roi, get_stream_watcher
from arisu_cua.hud.broker import get_hud_client, rect_contains_point
from arisu_cua.input.win32_input import (
    BLOCKED_HOTKEYS,
    _canonical_key,
    execute_keyboard_action,
    execute_mouse_action,
    execute_scroll_action,
    get_cursor_pos,
)
from arisu_cua.input.window_mgr import (
    execute_window_action,
    find_window,
    get_foreground_window_info,
    get_foreground_window_title,
    get_hwnd_at_point,
    get_pid_for_hwnd,
    get_pid_integrity_rid,
    get_self_integrity_rid,
    get_window_title_at_point,
    is_pid_elevated_over_self,
    list_windows,
    verify_expected_window,
)
from arisu_cua.perception.uia_client import ElementBox, get_uia_client
from arisu_cua.perception.uia_diff import clear_uia_diff_cache, record_and_diff_uia
from arisu_cua.safety.audit import AuditLogger
from arisu_cua.safety.guardrails import (
    SmartCircuitBreaker,
    check_browser_target_denylist,
    check_window_denylist,
    compute_action_hash,
    is_sensitive_button_name,
)
from arisu_cua.safety.killswitch import (
    ABORT_EVENT,
    PAUSED_EVENT,
    ArisuError,
    BrowserConnectionError,
    BrowserElementNotFoundError,
    CornerFailsafeMonitor,
    DoubleEscInterruptMonitor,
    GuardrailApprovalRequiredError,
    HandoffCancelledError,
    HandoffTimeoutError,
    InputIntegrityBlockedError,
    InvalidApprovalTokenError,
    InvalidParamComboError,
    PasswordCheckUnavailableError,
    PhysicalKeyboardTakeoverMonitor,
    abortable_sleep,
    check_ready,
    reset_abort,
    set_paused,
    trigger_abort,
)
from arisu_cua.safety.probe import TwoStageSafetyProbe, scan_screen_prompt_injection

sys.stdout = _ORIGINAL_STDOUT


@dataclass
class SessionState:
    session_id: str = field(default_factory=lambda: f"sess_{uuid.uuid4().hex[:8]}")
    active: bool = False
    task_label: str = ""
    mutation_count: int = 0


_SESSION = SessionState()
_BREAKER = SmartCircuitBreaker()
_PROBE = TwoStageSafetyProbe()
_AUDIT = AuditLogger()
_CORNER_FAILSAFE = CornerFailsafeMonitor()
_DOUBLE_ESC = DoubleEscInterruptMonitor()
_KEYBOARD_TAKEOVER = PhysicalKeyboardTakeoverMonitor()
atexit.register(_CORNER_FAILSAFE.stop)
atexit.register(_DOUBLE_ESC.stop)
atexit.register(_KEYBOARD_TAKEOVER.stop)
mcp = FastMCP("arisu-computer-use")


def _err_json(code: str, message: str) -> str:
    return json.dumps({"ok": False, "code": code, "error": message})


def _check_monitor_denylist(target_mon, monitors) -> None:
    titles = [
        w.title
        for w in list_windows(monitors, limit=25)
        if w.monitor_index == target_mon.index and not w.is_minimized
    ]
    check_window_denylist(titles)


def _enforce_out_of_band_approval(
    tool: str,
    target_window: str,
    action_desc: str,
    payload: dict[str, Any],
    approval_token: str | None,
) -> None:
    action_hash = compute_action_hash(tool, target_window, payload)
    hud = get_hud_client()
    res = hud.consume_approval(action_hash=action_hash, approval_token=approval_token)
    if res.get("code") == "INVALID_APPROVAL_TOKEN":
        raise InvalidApprovalTokenError(str(res.get("error") or "Invalid approval token"))
    if res.get("ok") and res.get("approved"):
        return
    if approval_token:
        raise InvalidApprovalTokenError(
            "HUD approval bridge offline or token invalid; approve physically on HUD"
        )
    hud.request_approval(
        action_hash=action_hash,
        action_desc=action_desc,
        target_window=target_window,
    )
    hud.send_event(
        "state",
        state="shy",
        text=f"Butuh izinmu: {action_desc[:32]}?",
        mood="shy",
    )
    raise GuardrailApprovalRequiredError(action_desc)


def _notify_hud_error(err_code: str) -> None:
    if err_code in (
        "GUARDRAIL_APPROVAL_REQUIRED",
        "USER_MOUSE_CONTENTION_YIELD",
        "INPUT_INTEGRITY_BLOCKED",
    ):
        return
    get_hud_client().send_event(
        "state",
        state="error",
        text=f"Ditahan: {err_code}",
        mood="surprised",
    )


def _check_uipi_for_hwnd(hwnd: int, target_title: str) -> None:
    """Reject GUI input when the target HWND runs at higher Windows integrity RID."""
    if not hwnd:
        return
    pid = get_pid_for_hwnd(hwnd)
    if pid <= 0:
        return
    if is_pid_elevated_over_self(pid) is True:
        target_rid = get_pid_integrity_rid(pid) or 0x3000
        self_rid = get_self_integrity_rid() or 0x2000
        raise InputIntegrityBlockedError(target_title, target_rid, self_rid)


def _check_target_uipi_at_point(px_x: int, px_y: int, target_title: str) -> None:
    if (
        getattr(get_window_title_at_point, "__module__", "") != "arisu_cua.input.window_mgr"
        and getattr(get_hwnd_at_point, "__module__", "") == "arisu_cua.input.window_mgr"
    ):
        return
    hwnd = get_hwnd_at_point(px_x, px_y)
    if hwnd:
        _check_uipi_for_hwnd(hwnd, target_title)


def _enforce_password_guard(
    is_pw: bool | None,
    *,
    tool: str,
    target_window: str,
    payload: dict[str, Any],
    approval_token: str | None,
) -> bool:
    """Fail closed on unverifiable UIA password status or require HUD approval."""
    if is_pw is None:
        raise PasswordCheckUnavailableError()
    if is_pw is True:
        _enforce_out_of_band_approval(
            tool=tool,
            target_window=target_window,
            action_desc="Ketik ke kolom password",
            payload=payload,
            approval_token=approval_token,
        )
        return True
    return False


def _resolve_hwnd_on_monitor(
    target_mon,
    monitors,
    fg_hwnd: int,
    fg_rect: tuple[int, int, int, int] | None,
) -> int | None:
    if fg_hwnd > 0 and fg_rect is not None:
        cx = (fg_rect[0] + fg_rect[2]) // 2
        cy = (fg_rect[1] + fg_rect[3]) // 2
        if target_mon.contains(cx, cy):
            return fg_hwnd
    for w in list_windows(monitors, limit=WINDOW_ENUM_LIMIT):
        if w.monitor_index == target_mon.index and not w.is_minimized:
            return w.hwnd
    return None


def _capture_payload(
    monitor: int | str = "active",
    mode: Literal["clean", "grid", "som"] = "clean",
    fmt: Literal["webp", "jpeg"] = DEFAULT_IMAGE_FORMAT,
    max_size: int = DEFAULT_MAX_SIZE,
    region: list[int] | None = None,
) -> list[TextContent | ImageContent]:
    t0 = time.perf_counter()
    monitors = enumerate_monitors()
    fg_hwnd, fg_rect = get_foreground_window_info()
    cursor_px = get_cursor_pos()
    target_mon = resolve_monitor(monitors, monitor, fg_rect=fg_rect, cursor_pos=cursor_px)
    _check_monitor_denylist(target_mon, monitors)

    effective_mode: Literal["clean", "grid", "som"] = mode
    som_elements: list[ElementBox] = []
    uia_warning: str | None = None

    if mode == "som":
        get_hud_client().send_event(
            "state",
            state="searching",
            text=f"Memindai UI Monitor {target_mon.index}…",
            mood="focused",
        )
        uia_client = get_uia_client()
        target_hwnd = _resolve_hwnd_on_monitor(target_mon, monitors, fg_hwnd, fg_rect)
        try:
            _, som_elements = uia_client.inspect_tree(
                target_mon,
                hwnd=target_hwnd,
                max_depth=7,
                max_items=40,
                interactive_only=True,
            )
            uia_client.update_som_registry(som_elements)
        except (ArisuError, RuntimeError) as exc:
            uia_client.clear_som_registry()
            som_elements = []
            uia_warning = getattr(exc, "code", None) or "UIA_WORKER_CRASHED"
            effective_mode = "clean"
    else:
        get_hud_client().send_event(
            "state",
            state="searching",
            text=f"Potret layar Monitor {target_mon.index}~",
            mood="wink",
        )

    shot = capture_monitor(
        target_mon,
        fmt=fmt,
        max_size=max_size,
        mode=effective_mode,
        region=region,
        som_elements=som_elements if effective_mode == "som" else None,
    )
    meta = shot.to_metadata()
    meta["ok"] = True
    meta["mode"] = effective_mode
    meta["mode_requested"] = mode
    meta["mode_effective"] = effective_mode
    meta["monitor_bounds"] = target_mon.to_dict()
    fg_title = get_foreground_window_title()
    meta["foreground_window_title"] = fg_title
    if mode == "som":
        meta["som_count"] = len(som_elements)
        meta["som_elements"] = [el.to_dict() for el in som_elements]
        if uia_warning is not None:
            meta["som_unavailable_reason"] = uia_warning
        elif not som_elements:
            meta["som_unavailable_reason"] = "NO_ELEMENTS"
    if uia_warning is not None:
        meta["uia_warning"] = uia_warning
    meta["vision_notice"] = (
        "CRITICAL: If Antigravity offloads this image to file:///.../media_0.webp, "
        "you MUST call read_file on that .webp path before taking any action."
    )
    _AUDIT.log(
        session_id=_SESSION.session_id,
        tool="arisu_cu_capture_screen",
        status="ok",
        monitor=target_mon.index,
        target_window=fg_title,
        latency_ms=(time.perf_counter() - t0) * 1000.0,
        args={"mode": effective_mode, "fmt": fmt},
    )
    b64 = base64.b64encode(shot.data).decode("ascii")
    return [
        TextContent(type="text", text=json.dumps(meta)),
        ImageContent(type="image", data=b64, mimeType=shot.mime_type),
    ]


def _err_contents(code: str, message: str) -> list[TextContent | ImageContent]:
    return [TextContent(type="text", text=_err_json(code, message))]


def _build_uia_verify_snapshot(
    monitor: int | str,
    *,
    diff_only: bool = False,
) -> dict[str, Any]:
    """Capture a compact text-only UIA snapshot or delta diff (zero host offload)."""
    monitors = enumerate_monitors()
    fg_hwnd, fg_rect = get_foreground_window_info()
    cursor_px = get_cursor_pos()
    target_mon = resolve_monitor(monitors, monitor, fg_rect=fg_rect, cursor_pos=cursor_px)
    _check_monitor_denylist(target_mon, monitors)
    target_hwnd = _resolve_hwnd_on_monitor(target_mon, monitors, fg_hwnd, fg_rect)
    uia_client = get_uia_client()
    root_name, elements = uia_client.inspect_tree(
        target_mon,
        hwnd=target_hwnd,
        max_depth=UIA_VERIFY_MAX_DEPTH,
        max_items=UIA_VERIFY_MAX_ITEMS,
        interactive_only=True,
    )
    check_window_denylist(root_name)
    uia_client.update_som_registry(elements)
    probe_warnings = scan_screen_prompt_injection([root_name, *(el.name for el in elements)])
    compact_elements = [
        {
            "id": el.element_id,
            "name": el.name,
            "type": el.control_type,
            "center_norm": list(el.center_norm),
            "is_password": el.is_password,
        }
        for el in elements
    ]
    diff_info = record_and_diff_uia(target_mon.index, compact_elements)
    out: dict[str, Any] = {
        "ok": True,
        "mode": "uia_diff" if diff_only else "uia",
        "monitor": target_mon.index,
        "root_window_title": root_name,
        "foreground_window_title": get_foreground_window_title(),
        "count": len(compact_elements),
    }
    if diff_only and diff_info.get("is_diff"):
        out["uia_diff"] = {
            "is_diff": True,
            "added": diff_info["added"],
            "removed": diff_info["removed"],
            "changed": diff_info["changed"],
            "unchanged_count": diff_info["unchanged_count"],
            "token_savings_est_pct": diff_info["token_savings_est_pct"],
        }
    else:
        out["elements"] = compact_elements
        if diff_only:
            out["uia_diff"] = {
                "is_diff": False,
                "fallback_reason": diff_info.get("fallback_reason", "FULL"),
                "token_savings_est_pct": 0.0,
            }
    if probe_warnings:
        out["safety_probe_warnings"] = probe_warnings
        out["untrusted_data_alert"] = True
    return out


def _append_inline_verification(
    action_res: dict[str, Any],
    monitor: int | str,
    wait_after_s: float,
    verify_mode: Literal["none", "uia", "uia_diff", "delta", "clean", "grid", "som"],
    default_wait_s: float = 0.6,
    before_rgb: Any = None,
) -> list[TextContent | ImageContent]:
    """Wait and capture inline UIA text/diff, delta ROI, or screenshot while preserving status."""
    action_res["executed"] = True
    if verify_mode == "none":
        return [TextContent(type="text", text=json.dumps(action_res))]

    eff_default = (
        UIA_VERIFY_WAIT_DEFAULT_S if verify_mode in ("uia", "uia_diff") else default_wait_s
    )
    wait_s = (
        eff_default if wait_after_s <= 0.0 else min(max(float(wait_after_s), 0.1), MAX_WAIT_SECONDS)
    )
    try:
        if verify_mode == "delta":
            monitors = enumerate_monitors()
            _, fg_rect = get_foreground_window_info()
            cursor_px = get_cursor_pos()
            target_mon = resolve_monitor(monitors, monitor, fg_rect=fg_rect, cursor_pos=cursor_px)
            watcher = get_stream_watcher()
            settle_timeout = wait_s if wait_after_s > 0.0 else 1.2
            settle_info = watcher.wait_for_pixel_settle(
                target_mon,
                timeout_s=settle_timeout,
            )
            roi_region: list[int] | None = None
            delta_meta: dict[str, Any] = {
                "settled": settle_info.get("settled", False),
                "elapsed_ms": settle_info.get("elapsed_ms", 0.0),
                "last_diff": settle_info.get("last_diff", 0.0),
            }
            if before_rgb is not None:
                after_rgb = watcher._frame_grabber(target_mon)
                delta_info = compute_delta_roi(before_rgb, after_rgb)
                delta_meta.update(delta_info)
                if delta_info.get("use_crop") and delta_info.get("diff_bbox_norm"):
                    roi_region = list(delta_info["diff_bbox_norm"])
            elif settle_info.get("changed_bbox_norm"):
                bx1, by1, bx2, by2 = settle_info["changed_bbox_norm"]
                area_ratio = ((bx2 - bx1) * (by2 - by1)) / 1_000_000.0
                delta_meta["has_change"] = True
                delta_meta["changed_area_ratio"] = round(area_ratio, 4)
                delta_meta["diff_bbox_norm"] = [bx1, by1, bx2, by2]
                delta_meta["use_crop"] = area_ratio <= 0.45
                if delta_meta["use_crop"]:
                    roi_region = [bx1, by1, bx2, by2]
            capture_items = _capture_payload(
                monitor=monitor,
                mode="grid",
                fmt="webp",
                region=roi_region,
            )
            first = capture_items[0]
            cap_meta = json.loads(first.text) if isinstance(first, TextContent) else {}
            cap_meta["delta_roi"] = delta_meta
            action_res["inline_verify"] = cap_meta
            action_res["foreground_window_title"] = cap_meta.get(
                "foreground_window_title", action_res.get("foreground_window_title", "")
            )
            action_res["vision_notice"] = cap_meta.get("vision_notice", "")
            return [
                TextContent(type="text", text=json.dumps(action_res)),
                *capture_items[1:],
            ]

        abortable_sleep(wait_s)
        if verify_mode in ("uia", "uia_diff"):
            uia_meta = _build_uia_verify_snapshot(
                monitor=monitor, diff_only=(verify_mode == "uia_diff")
            )
            action_res["inline_verify"] = uia_meta
            action_res["foreground_window_title"] = uia_meta.get(
                "foreground_window_title", action_res.get("foreground_window_title", "")
            )
            return [TextContent(type="text", text=json.dumps(action_res))]

        capture_items = _capture_payload(monitor=monitor, mode=verify_mode, fmt="webp")
        first = capture_items[0]
        cap_meta = json.loads(first.text) if isinstance(first, TextContent) else {}
        action_res["inline_verify"] = cap_meta
        action_res["foreground_window_title"] = cap_meta.get(
            "foreground_window_title", action_res.get("foreground_window_title", "")
        )
        action_res["vision_notice"] = cap_meta.get("vision_notice", "")
        return [
            TextContent(type="text", text=json.dumps(action_res)),
            *capture_items[1:],
        ]
    except ArisuError as exc:
        action_res["inline_verify"] = {
            "ok": False,
            "mode": verify_mode,
            "code": exc.code,
            "error": exc.message,
        }
        action_res.setdefault("warnings", []).append("INLINE_VERIFY_FAILED")
        return [TextContent(type="text", text=json.dumps(action_res))]
    except Exception as exc:
        action_res["inline_verify"] = {
            "ok": False,
            "mode": verify_mode,
            "code": "VERIFY_CAPTURE_ERROR",
            "error": str(exc),
        }
        action_res.setdefault("warnings", []).append("INLINE_VERIFY_FAILED")
        return [TextContent(type="text", text=json.dumps(action_res))]


@mcp.tool(
    name="arisu_cu_get_system_context",
    description=(
        "Inspect connected monitors (bounds, DPI scale), visible top-level windows "
        "with monitor assignment, normalized cursor position, and session state."
    ),
    structured_output=False,
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
def arisu_cu_get_system_context() -> str:
    t0 = time.perf_counter()
    dpi_mode = enable_per_monitor_dpi_v2()
    monitors = enumerate_monitors()
    vrect = get_virtual_screen_rect()
    fg_hwnd, fg_rect = get_foreground_window_info()
    cursor_px = get_cursor_pos()
    active_mon = resolve_monitor(monitors, "active", fg_rect=fg_rect, cursor_pos=cursor_px)
    cursor_norm = physical_to_norm(active_mon, cursor_px[0], cursor_px[1])
    raw_windows = list_windows(monitors, limit=WINDOW_ENUM_LIMIT + 1)
    windows_truncated = len(raw_windows) > WINDOW_ENUM_LIMIT
    windows = [w.to_dict() for w in raw_windows[:WINDOW_ENUM_LIMIT]]
    get_hud_client().send_event(
        "state", state="searching", text="Mengecek layar & jendela…", mood="smile"
    )
    _AUDIT.log(
        session_id=_SESSION.session_id,
        tool="arisu_cu_get_system_context",
        status="ok",
        monitor=active_mon.index,
        target_window=get_foreground_window_title(),
        latency_ms=(time.perf_counter() - t0) * 1000.0,
    )

    return json.dumps(
        {
            "ok": True,
            "dpi_mode": dpi_mode,
            "self_integrity_rid": get_self_integrity_rid(),
            "virtual_screen": {
                "left": vrect.left,
                "top": vrect.top,
                "width": vrect.width,
                "height": vrect.height,
            },
            "monitors": [m.to_dict() for m in monitors],
            "active_monitor": active_mon.index,
            "foreground_hwnd": fg_hwnd,
            "foreground_window_title": get_foreground_window_title(),
            "cursor_px": list(cursor_px),
            "cursor_norm": list(cursor_norm),
            "windows": windows,
            "windows_truncated": windows_truncated,
            "session": {
                "session_id": _SESSION.session_id,
                "active": _SESSION.active,
                "task_label": _SESSION.task_label,
                "paused": PAUSED_EVENT.is_set(),
                "aborted": ABORT_EVENT.is_set(),
                "mutation_count": _SESSION.mutation_count,
            },
            "hud": get_hud_client().get_hud_status(),
        }
    )


@mcp.tool(
    name="arisu_cu_capture_screen",
    description=(
        "Capture a physical monitor as WebP/JPEG with optional 0..1000 grid, "
        "Set-of-Mark [1..N] overlay, or zoom region."
    ),
    structured_output=False,
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
def arisu_cu_capture_screen(
    monitor: Annotated[
        str, Field(description="Monitor: 'active', 'primary', 'secondary', '1'/'2'")
    ] = "active",
    mode: Annotated[
        Literal["clean", "grid", "som"],
        Field(description="Overlay mode: 'clean', 'grid', or 'som'"),
    ] = "clean",
    fmt: Annotated[Literal["webp", "jpeg"], Field(description="Format: 'webp' or 'jpeg'")] = "webp",
    max_size: Annotated[int, Field(description="Max edge pixels (128..3840)")] = DEFAULT_MAX_SIZE,
    region: Annotated[
        list[int] | None,
        Field(description="Zoom box [x1, y1, x2, y2] in 0..1000"),
    ] = None,
) -> list[TextContent | ImageContent]:
    try:
        return _capture_payload(
            monitor=monitor,
            mode=mode,
            fmt=fmt,
            max_size=max_size,
            region=region,
        )
    except ArisuError as exc:
        _notify_hud_error(exc.code)
        _AUDIT.log(
            session_id=_SESSION.session_id,
            tool="arisu_cu_capture_screen",
            status="blocked",
            monitor=monitor,
            code=exc.code,
        )
        return [TextContent(type="text", text=_err_json(exc.code, exc.message))]
    except Exception as exc:
        _notify_hud_error("CAPTURE_ERROR")
        return [TextContent(type="text", text=_err_json("CAPTURE_ERROR", str(exc)))]


@mcp.tool(
    name="arisu_cu_inspect_ui_tree",
    description=(
        "Inspect the Windows UI Automation (UIA) accessibility hierarchy in a killable "
        "subprocess (2.0 s timeout) returning structured bounds, control types, and [1..N] IDs."
    ),
    structured_output=False,
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
def arisu_cu_inspect_ui_tree(
    window_title: Annotated[
        str | None, Field(description="Window title filter (default foreground)")
    ] = None,
    monitor: Annotated[
        str, Field(description="Monitor: 'active', 'primary', 'secondary', '1'/'2'")
    ] = "active",
    max_depth: Annotated[int, Field(description="Max UIA tree depth (1..12)")] = 7,
    max_items: Annotated[int, Field(description="Max UI elements returned (1..100)")] = 50,
    interactive_only: Annotated[bool, Field(description="Return only interactive controls")] = True,
) -> str:
    t0 = time.perf_counter()
    try:
        if window_title:
            check_window_denylist(window_title)
        monitors = enumerate_monitors()
        fg_hwnd, fg_rect = get_foreground_window_info()
        cursor_px = get_cursor_pos()
        target_mon = resolve_monitor(monitors, monitor, fg_rect=fg_rect, cursor_pos=cursor_px)
        if not window_title:
            _check_monitor_denylist(target_mon, monitors)
        target_hwnd = (
            None
            if window_title
            else _resolve_hwnd_on_monitor(target_mon, monitors, fg_hwnd, fg_rect)
        )
        get_hud_client().send_event(
            "state",
            state="searching",
            text=f"Memeriksa UI tree Monitor {target_mon.index}…",
            mood="focused",
        )
        uia_client = get_uia_client()
        root_name, elements = uia_client.inspect_tree(
            target_mon,
            window_title=window_title,
            hwnd=target_hwnd,
            max_depth=max_depth,
            max_items=min(max(int(max_items), 1), 100),
            interactive_only=interactive_only,
        )
        check_window_denylist(root_name)
        if interactive_only:
            uia_client.update_som_registry(elements)
        _AUDIT.log(
            session_id=_SESSION.session_id,
            tool="arisu_cu_inspect_ui_tree",
            status="ok",
            monitor=target_mon.index,
            target_window=root_name,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            args={"interactive_only": interactive_only, "count": len(elements)},
        )
        return json.dumps(
            {
                "ok": True,
                "root_window_title": root_name,
                "monitor": target_mon.index,
                "interactive_only": interactive_only,
                "count": len(elements),
                "elements": [el.to_dict() for el in elements],
            }
        )
    except ArisuError as exc:
        _notify_hud_error(exc.code)
        _AUDIT.log(
            session_id=_SESSION.session_id,
            tool="arisu_cu_inspect_ui_tree",
            status="blocked",
            monitor=monitor,
            code=exc.code,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )
        return _err_json(exc.code, exc.message)
    except Exception as exc:
        _notify_hud_error("UIA_ERROR")
        return _err_json("UIA_ERROR", str(exc))


@mcp.tool(
    name="arisu_cu_mouse_action",
    description=(
        "Execute mouse click, double_click, right_click, move, or drag using "
        "Set-of-Mark element_id or monitor-relative 0..1000 coordinates."
    ),
    structured_output=False,
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=False,
    ),
)
def arisu_cu_mouse_action(
    action: Annotated[
        Literal["click", "double_click", "right_click", "move", "drag"],
        Field(description="Mouse operation type"),
    ],
    x: Annotated[int, Field(description="Horizontal coordinate (0..1000)")] = 0,
    y: Annotated[int, Field(description="Vertical coordinate (0..1000)")] = 0,
    monitor: Annotated[
        str, Field(description="Monitor: 'active', 'primary', 'secondary', '1'/'2'")
    ] = "active",
    end_x: Annotated[int | None, Field(description="Drag target X (0..1000)")] = None,
    end_y: Annotated[int | None, Field(description="Drag target Y (0..1000)")] = None,
    expected_window: Annotated[
        str | None, Field(description="Expected target window substring or '*'")
    ] = None,
    element_id: Annotated[int | None, Field(description="Set-of-Mark ID [1..N]")] = None,
    type_text: Annotated[str | None, Field(description="Text to type after click")] = None,
    press_enter: Annotated[bool, Field(description="Press Enter 120ms after click/type")] = False,
    approval_token: Annotated[
        str | None, Field(description="Single-use HUD approval token")
    ] = None,
    wait_after_s: Annotated[
        float, Field(description="Post-action wait before capture (0..5s)")
    ] = 0.0,
    verify_mode: Annotated[
        Literal["none", "uia", "uia_diff", "delta", "clean", "grid", "som"],
        Field(description="Inline verify mode ('uia', 'uia_diff', 'delta', 'grid', 'som', 'none')"),
    ] = "grid",
    speed: Annotated[
        Literal["natural", "fast"],
        Field(description="Pointer speed tier ('natural' glide or 'fast' Skydive mode)"),
    ] = "natural",
) -> list[TextContent | ImageContent]:
    t0 = time.perf_counter()
    redact = False
    before_rgb = None
    try:
        _CORNER_FAILSAFE.start()
        _DOUBLE_ESC.start()
        _KEYBOARD_TAKEOVER.start()
        _KEYBOARD_TAKEOVER.set_armed(True)
        if (type_text is not None or press_enter) and action not in ("click", "double_click"):
            raise InvalidParamComboError(
                "type_text and press_enter are only supported with action='click' or 'double_click'"
            )

        monitors = enumerate_monitors()
        _, fg_rect = get_foreground_window_info()
        cursor_px = get_cursor_pos()

        matched_el: ElementBox | None = None
        if element_id is not None:
            matched_el = get_uia_client().get_som_element(element_id)
            mon = resolve_monitor(
                monitors,
                str(matched_el.monitor_index),
                fg_rect=fg_rect,
                cursor_pos=cursor_px,
            )
            px_x, px_y = matched_el.center_px
            x, y = matched_el.center_norm
            target_title = (
                get_window_title_at_point(px_x, px_y)
                or matched_el.window_title
                or get_foreground_window_title()
            )
        else:
            mon = resolve_monitor(monitors, monitor, fg_rect=fg_rect, cursor_pos=cursor_px)
            px_x, px_y = norm_to_physical(mon, x, y)
            target_title = get_window_title_at_point(px_x, px_y) or get_foreground_window_title()

        fg_title_now = get_foreground_window_title()
        verify_expected_window(
            expected_window,
            target_title,
            required=False,
            fallback_title=fg_title_now,
        )
        check_window_denylist([target_title, fg_title_now])
        _check_target_uipi_at_point(px_x, px_y, target_title)
        patch_check: dict[str, Any] = {"checked": False}
        if verify_mode == "delta":
            before_rgb = get_cached_monitor_frame(mon.index)
        if action in ("click", "double_click", "right_click"):
            patch_check = verify_pre_click_patch(px_x, px_y, mon=mon)

        end_px_x, end_px_y = (
            norm_to_physical(mon, end_x, end_y)
            if (end_x is not None and end_y is not None)
            else (None, None)
        )
        if matched_el is not None and is_sensitive_button_name(matched_el.name):
            _enforce_out_of_band_approval(
                tool="arisu_cu_mouse_action",
                target_window=target_title,
                action_desc=f"Click '{matched_el.name}'",
                payload={"action": action, "px": [px_x, px_y], "name": matched_el.name},
                approval_token=approval_token,
            )

        probe_verdict = _PROBE.inspect_action(
            tool="arisu_cu_mouse_action",
            action=action,
            target_window=target_title,
            speed=speed,
            expected_window=expected_window,
            target_name=matched_el.name if matched_el is not None else None,
        )
        if probe_verdict.require_approval:
            _enforce_out_of_band_approval(
                tool="arisu_cu_mouse_action",
                target_window=target_title,
                action_desc=f"Probe: {probe_verdict.reason[:48]}",
                payload={
                    "action": action,
                    "px": [px_x, px_y],
                    "probe_flags": probe_verdict.flags,
                },
                approval_token=approval_token,
            )

        _BREAKER.check_and_record(
            "arisu_cu_mouse_action",
            target_title,
            {
                "action": action,
                "px": [px_x, px_y],
                "end_px": [end_px_x, end_px_y],
                "type_text": type_text,
                "press_enter": press_enter,
            },
        )

        hud = get_hud_client()
        mood = "wink" if action in ("click", "double_click", "right_click") else "smile"
        bubble = (
            f"Klik di Monitor {mon.index}~"
            if mood == "wink"
            else f"Geser kursor di Monitor {mon.index}…"
        )
        hud.send_event("state", state="working", text=bubble, mood=mood)
        hud.send_cursor_cue(
            action=action,
            target_px=(px_x, px_y),
            duration_ms=80 if speed == "fast" else 200,
        )
        if matched_el is not None and hasattr(hud, "send_annotation"):
            hud.send_annotation(
                matched_el.bbox_px,
                label=matched_el.name[:28],
                ttl_ms=700 if speed == "fast" else 1100,
            )
        hud_status = hud.get_hud_status()
        hud_rect = hud_status.get("hud_rect")
        dodged = False
        if (
            hud_status.get("running")
            and hud_rect
            and (
                rect_contains_point(hud_rect, px_x, px_y)
                or (
                    end_px_x is not None
                    and end_px_y is not None
                    and rect_contains_point(hud_rect, end_px_x, end_px_y)
                )
            )
        ):
            hud.send_event("set_click_through", enabled=True)
            dodged = True
        try:
            res = execute_mouse_action(
                action=action,
                px_x=px_x,
                px_y=px_y,
                end_px_x=end_px_x,
                end_px_y=end_px_y,
                speed=speed,
                on_contention=lambda: hud.send_event(
                    "state",
                    state="shy",
                    text="Kamu gerakin mouse dulu ya~",
                    mood="surprised",
                ),
            )
        finally:
            clear_capture_cache()
            if dodged:
                hud.send_event("set_click_through", enabled=False)

        if (type_text is not None or press_enter) and action in ("click", "double_click"):
            uia_client = get_uia_client()
            try:
                focus_info: dict[str, Any] | None = None
                if hasattr(uia_client, "await_focused_control"):
                    focus_info = uia_client.await_focused_control(
                        timeout_s=FOCUS_WAIT_MAX_S,
                        poll_s=FOCUS_POLL_S,
                    )
                    is_pw: bool | None = (
                        None if focus_info is None else bool(focus_info.get("is_password", False))
                    )
                else:
                    abortable_sleep(0.15)
                    is_pw = uia_client.check_focused_password()

                if type_text:
                    if focus_info and focus_info.get("window_title"):
                        check_window_denylist(str(focus_info["window_title"]))
                    check_window_denylist(get_foreground_window_title())
                    if is_pw is None or is_pw is True:
                        redact = True
                    _enforce_password_guard(
                        is_pw,
                        tool="arisu_cu_mouse_action",
                        target_window=target_title,
                        payload={
                            "action": action,
                            "px": [px_x, px_y],
                            "password_type": True,
                        },
                        approval_token=approval_token,
                    )
                    hud.send_event(
                        "state",
                        state="typing",
                        text=f"Mengetik ({len(type_text)} kar)~",
                        mood="focused",
                    )
                    kb_extra: dict[str, Any] = {"allow_clipboard": False} if redact else {}
                    type_res = execute_keyboard_action(
                        action="type",
                        text=type_text,
                        typing_mode="fast" if speed == "fast" else "natural",
                        **kb_extra,
                    )
                    res["typed_chars"] = type_res.get("chars", len(type_text))
                    if "delivery" in type_res:
                        res["delivery"] = type_res["delivery"]
                if press_enter:
                    abortable_sleep(0.04 if speed == "fast" else 0.12)
                    execute_keyboard_action(action="press", keys=["enter"])
                    res["pressed_enter"] = True
            finally:
                clear_capture_cache()

        _SESSION.mutation_count += 1
        res.update(
            {
                "ok": True,
                "monitor": mon.index,
                "norm": [x, y],
                "target_window_title": target_title,
                "foreground_window_title": get_foreground_window_title(),
            }
        )
        if patch_check.get("checked"):
            res["patch_mean_diff"] = patch_check["mean_diff"]
        if matched_el is not None:
            res["element_id"] = matched_el.element_id
            res["element_name"] = matched_el.name
            res["element_type"] = matched_el.control_type
        if probe_verdict.flags:
            res["safety_probe"] = probe_verdict.to_dict()
        _AUDIT.log(
            session_id=_SESSION.session_id,
            tool="arisu_cu_mouse_action",
            status="ok",
            monitor=mon.index,
            target_window=target_title,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            args={
                "action": action,
                "norm": [x, y],
                "type_text": "[REDACTED]" if redact and type_text is not None else type_text,
                "press_enter": press_enter,
                "approval_token": approval_token,
            },
            redact_text=redact,
        )
        default_wait_s = (
            1.5 if (press_enter or (type_text is not None and "\n" in type_text)) else 0.6
        )
        return _append_inline_verification(
            res,
            monitor=str(mon.index),
            wait_after_s=wait_after_s,
            verify_mode=verify_mode,
            default_wait_s=default_wait_s,
            before_rgb=before_rgb,
        )
    except ArisuError as exc:
        _notify_hud_error(exc.code)
        _AUDIT.log(
            session_id=_SESSION.session_id,
            tool="arisu_cu_mouse_action",
            status="blocked",
            monitor=monitor,
            code=exc.code,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            args={
                "action": action,
                "type_text": "[REDACTED]" if redact and type_text is not None else type_text,
                "press_enter": press_enter,
                "approval_token": approval_token,
            },
            redact_text=redact,
        )
        return _err_contents(exc.code, exc.message)
    except Exception as exc:
        _notify_hud_error("MOUSE_ERROR")
        return _err_contents("MOUSE_ERROR", str(exc))
    finally:
        _KEYBOARD_TAKEOVER.set_armed(False)


@mcp.tool(
    name="arisu_cu_keyboard_action",
    description=(
        "Send Unicode text typing, single key press, or modifier hotkey combination "
        "to the active Windows focus (requires expected_window lock)."
    ),
    structured_output=False,
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=False,
    ),
)
def arisu_cu_keyboard_action(
    action: Annotated[
        Literal["type", "press", "hotkey"], Field(description="Keyboard operation type")
    ],
    expected_window: Annotated[
        str, Field(description="Required foreground window title substring")
    ],
    text: Annotated[str | None, Field(description="Text to type when action='type'")] = None,
    keys: Annotated[list[str] | None, Field(description="Key names for press/hotkey")] = None,
    approval_token: Annotated[
        str | None, Field(description="Single-use HUD approval token")
    ] = None,
    typing_mode: Annotated[
        Literal["natural", "fast", "paste"],
        Field(description="Typing mode: 'natural', 'fast', or 'paste' (auto >=120 chars)"),
    ] = "natural",
    press_enter: Annotated[bool, Field(description="Press Enter 120ms after typing")] = False,
    wait_after_s: Annotated[
        float, Field(description="Post-action wait before capture (0..5s)")
    ] = 0.0,
    verify_mode: Annotated[
        Literal["none", "uia", "uia_diff", "delta", "clean", "grid", "som"],
        Field(description="Inline verify mode ('uia', 'uia_diff', 'delta', 'grid', 'som', 'none')"),
    ] = "grid",
) -> list[TextContent | ImageContent]:
    t0 = time.perf_counter()
    redact = False
    try:
        _CORNER_FAILSAFE.start()
        _DOUBLE_ESC.start()
        _KEYBOARD_TAKEOVER.start()
        _KEYBOARD_TAKEOVER.set_armed(True)
        fg_title = get_foreground_window_title()
        verify_expected_window(expected_window, fg_title, required=True)
        check_window_denylist(fg_title)
        if (
            getattr(get_foreground_window_info, "__module__", "") == "arisu_cua.input.window_mgr"
            or getattr(get_pid_for_hwnd, "__module__", "") != "arisu_cua.input.window_mgr"
        ):
            fg_hwnd, _ = get_foreground_window_info()
            if fg_hwnd:
                _check_uipi_for_hwnd(fg_hwnd, fg_title)

        bypass_hotkey_block = False
        if action == "type":
            is_pw = get_uia_client().check_focused_password()
            if is_pw is None or is_pw is True:
                redact = True
            _enforce_password_guard(
                is_pw,
                tool="arisu_cu_keyboard_action",
                target_window=fg_title,
                payload={"action": action, "expected_window": expected_window},
                approval_token=approval_token,
            )
        elif (
            action == "hotkey"
            and keys
            and frozenset(_canonical_key(k) for k in keys) in BLOCKED_HOTKEYS
        ):
            _enforce_out_of_band_approval(
                tool="arisu_cu_keyboard_action",
                target_window=fg_title,
                action_desc=f"Hotkey {'+'.join(keys)}",
                payload={"action": action, "keys": list(keys)},
                approval_token=approval_token,
            )
            bypass_hotkey_block = True

        _BREAKER.check_and_record(
            "arisu_cu_keyboard_action",
            fg_title,
            {"action": action, "text": text, "keys": keys, "press_enter": press_enter},
        )

        mood = "smile" if action == "type" else "wink"
        bubble = (
            f"Mengetik di {expected_window[:20]}…"
            if action == "type"
            else f"Pintasan keyboard di {expected_window[:20]}~"
        )
        get_hud_client().send_event("state", state="working", text=bubble, mood=mood)
        try:
            kb_extra: dict[str, Any] = {"allow_clipboard": False} if redact else {}
            res = execute_keyboard_action(
                action=action,
                text=text,
                keys=keys,
                bypass_hotkey_block=bypass_hotkey_block,
                typing_mode=typing_mode,
                **kb_extra,
            )
            if action == "type" and press_enter:
                abortable_sleep(0.12)
                execute_keyboard_action(action="press", keys=["enter"])
                res["pressed_enter"] = True
        finally:
            clear_capture_cache()
        _SESSION.mutation_count += 1
        res["ok"] = True
        res["foreground_window_title"] = fg_title
        _AUDIT.log(
            session_id=_SESSION.session_id,
            tool="arisu_cu_keyboard_action",
            status="ok",
            target_window=fg_title,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            args={
                "action": action,
                "keys": keys,
                "text": text,
                "press_enter": press_enter,
                "approval_token": approval_token,
            },
            redact_text=redact,
        )
        default_wait_s = (
            1.5
            if (
                press_enter
                or (text is not None and "\n" in text)
                or (keys is not None and "enter" in [k.lower() for k in keys])
            )
            else 0.6
        )
        return _append_inline_verification(
            res,
            monitor="active",
            wait_after_s=wait_after_s,
            verify_mode=verify_mode,
            default_wait_s=default_wait_s,
        )
    except ArisuError as exc:
        _notify_hud_error(exc.code)
        _AUDIT.log(
            session_id=_SESSION.session_id,
            tool="arisu_cu_keyboard_action",
            status="blocked",
            target_window=expected_window,
            code=exc.code,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            args={"action": action, "keys": keys, "text": text, "approval_token": approval_token},
            redact_text=redact,
        )
        return _err_contents(exc.code, exc.message)
    except Exception as exc:
        _notify_hud_error("KEYBOARD_ERROR")
        return _err_contents("KEYBOARD_ERROR", str(exc))
    finally:
        _KEYBOARD_TAKEOVER.set_armed(False)


@mcp.tool(
    name="arisu_cu_scroll_action",
    description="Scroll vertically or horizontally at monitor-relative 0..1000 coordinates.",
    structured_output=False,
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=False,
    ),
)
def arisu_cu_scroll_action(
    x: Annotated[int, Field(description="Horizontal coordinate (0..1000)")],
    y: Annotated[int, Field(description="Vertical coordinate (0..1000)")],
    direction: Annotated[
        Literal["up", "down", "left", "right"], Field(description="Scroll direction")
    ] = "down",
    amount: Annotated[int, Field(description="Wheel notches (1..50)")] = 3,
    monitor: Annotated[
        str, Field(description="Monitor: 'active', 'primary', 'secondary', '1'/'2'")
    ] = "active",
    wait_after_s: Annotated[
        float, Field(description="Post-action wait before capture (0..5s)")
    ] = 0.0,
    verify_mode: Annotated[
        Literal["none", "uia", "uia_diff", "delta", "clean", "grid", "som"],
        Field(description="Inline verify mode ('uia', 'uia_diff', 'delta', 'grid', 'som', 'none')"),
    ] = "grid",
) -> list[TextContent | ImageContent]:
    t0 = time.perf_counter()
    try:
        _CORNER_FAILSAFE.start()
        monitors = enumerate_monitors()
        _, fg_rect = get_foreground_window_info()
        cursor_px = get_cursor_pos()
        mon = resolve_monitor(monitors, monitor, fg_rect=fg_rect, cursor_pos=cursor_px)
        px_x, px_y = norm_to_physical(mon, x, y)
        fg_title = get_foreground_window_title()
        target_at_pt = get_window_title_at_point(px_x, px_y)
        check_window_denylist([target_at_pt or fg_title])
        _check_target_uipi_at_point(px_x, px_y, target_at_pt or fg_title)
        _BREAKER.check_and_record(
            "arisu_cu_scroll_action",
            fg_title,
            {"direction": direction, "amount": amount, "px": [px_x, px_y]},
        )
        get_hud_client().send_event(
            "state",
            state="working",
            text=f"Scroll {direction} di Monitor {mon.index}…",
            mood="smile",
        )
        try:
            res = execute_scroll_action(px_x=px_x, px_y=px_y, direction=direction, amount=amount)
        finally:
            clear_capture_cache()
        _SESSION.mutation_count += 1
        res.update(
            {
                "ok": True,
                "monitor": mon.index,
                "foreground_window_title": get_foreground_window_title(),
            }
        )
        _AUDIT.log(
            session_id=_SESSION.session_id,
            tool="arisu_cu_scroll_action",
            status="ok",
            monitor=mon.index,
            target_window=fg_title,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            args={"direction": direction, "amount": amount},
        )
        return _append_inline_verification(
            res,
            monitor=str(mon.index),
            wait_after_s=wait_after_s,
            verify_mode=verify_mode,
            default_wait_s=0.6,
        )
    except ArisuError as exc:
        _notify_hud_error(exc.code)
        return _err_contents(exc.code, exc.message)
    except Exception as exc:
        _notify_hud_error("SCROLL_ERROR")
        return _err_contents("SCROLL_ERROR", str(exc))


@mcp.tool(
    name="arisu_cu_window_action",
    description=(
        "Focus, minimize, maximize, restore, move across monitors, or launch an allowlisted app."
    ),
    structured_output=False,
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=False,
    ),
)
def arisu_cu_window_action(
    action: Annotated[
        Literal["focus", "minimize", "maximize", "restore", "move_to_monitor", "launch"],
        Field(description="Window management action or launch"),
    ],
    title_or_hwnd: Annotated[str, Field(description="Title substring, HWND, or allowlisted app")],
    target_monitor: Annotated[
        str | None, Field(description="Target monitor ('1', '2', 'primary', 'secondary')")
    ] = None,
    wait_after_s: Annotated[
        float, Field(description="Post-action wait before capture (0..5s)")
    ] = 0.0,
    verify_mode: Annotated[
        Literal["none", "uia", "uia_diff", "delta", "clean", "grid", "som"],
        Field(description="Inline verify mode ('uia', 'uia_diff', 'delta', 'grid'; 'none' min)"),
    ] = "grid",
) -> list[TextContent | ImageContent]:
    t0 = time.perf_counter()
    try:
        _CORNER_FAILSAFE.start()
        monitors = enumerate_monitors()
        check_window_denylist(title_or_hwnd)
        if (
            action != "launch"
            and getattr(execute_window_action, "__module__", "") == "arisu_cua.input.window_mgr"
        ):
            preview = find_window(monitors, title_or_hwnd)
            check_window_denylist(preview.title)

        _BREAKER.check_and_record(
            "arisu_cu_window_action",
            title_or_hwnd,
            {"action": action, "target_monitor": target_monitor},
        )
        get_hud_client().send_event(
            "state",
            state="working",
            text=f"Atur jendela {title_or_hwnd[:24]}!",
            mood="laugh",
        )
        try:
            res = execute_window_action(
                action=action,
                title_or_hwnd=title_or_hwnd,
                target_monitor=target_monitor,
                monitors=monitors,
            )
        finally:
            clear_capture_cache()
        check_window_denylist(str(res.get("title") or ""))

        _SESSION.mutation_count += 1
        res["ok"] = True
        res["foreground_window_title"] = get_foreground_window_title()

        warnings = res.setdefault("warnings", [])
        if (
            action in ("focus", "maximize", "restore", "move_to_monitor", "launch")
            and res.get("focused") is False
        ):
            warnings.append("FOCUS_NOT_CONFIRMED")
        if action == "maximize" and res.get("is_maximized") is False:
            warnings.append("MAXIMIZE_BLOCKED_BY_UIPI")
        if not warnings:
            res.pop("warnings", None)

        _AUDIT.log(
            session_id=_SESSION.session_id,
            tool="arisu_cu_window_action",
            status="ok",
            monitor=target_monitor or res.get("monitor"),
            target_window=str(res.get("title") or title_or_hwnd),
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            args={"action": action, "title_or_hwnd": title_or_hwnd},
        )
        effective_verify = "none" if action == "minimize" else verify_mode
        verify_mon = str(target_monitor or res.get("monitor") or "active")
        return _append_inline_verification(
            res,
            monitor=verify_mon,
            wait_after_s=wait_after_s,
            verify_mode=effective_verify,
            default_wait_s=WINDOW_VERIFY_DEFAULT_S,
        )
    except ArisuError as exc:
        _notify_hud_error(exc.code)
        _AUDIT.log(
            session_id=_SESSION.session_id,
            tool="arisu_cu_window_action",
            status="blocked",
            target_window=title_or_hwnd,
            code=exc.code,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )
        return _err_contents(exc.code, exc.message)
    except Exception as exc:
        _notify_hud_error("WINDOW_ERROR")
        return _err_contents("WINDOW_ERROR", str(exc))


def _browser_wait(wait_after_s: float, default_s: float) -> None:
    delay = default_s if wait_after_s <= 0.0 else float(wait_after_s)
    clamped = min(max(delay, 0.0), MAX_WAIT_SECONDS)
    if clamped > 0.0:
        abortable_sleep(clamped)


def _run_browser_batch_steps(
    cdp,
    hud,
    tab,
    steps: list[dict[str, Any]],
    *,
    default_approval_token: str | None,
    default_timeout_s: float,
    completed: list[dict[str, Any]],
    state_flags: dict[str, Any],
) -> None:
    """Execute ordered CDP steps with per-step guardrails and fail-fast semantics."""
    if not isinstance(steps, list) or not steps:
        raise InvalidParamComboError("steps must be a non-empty list for action='batch'")
    if len(steps) > BATCH_MAX_STEPS:
        raise InvalidParamComboError(f"steps exceeds max {BATCH_MAX_STEPS} operations per batch")

    current_title = tab.title
    current_url = tab.url

    for idx, raw_step in enumerate(steps):
        state_flags["failed_step_index"] = idx
        check_ready()
        if not isinstance(raw_step, dict):
            raise InvalidParamComboError(f"Batch step {idx} must be a dict")
        op = str(raw_step.get("op") or raw_step.get("action") or "").strip().lower()
        state_flags["failed_op"] = op
        step_tok = raw_step.get("approval_token") or default_approval_token
        step_out: dict[str, Any] = {"index": idx, "op": op, "ok": True}

        if op == "navigate":
            s_url = raw_step.get("url")
            if not s_url:
                raise InvalidParamComboError(f"Batch step {idx} ('navigate') requires 'url'")
            check_browser_target_denylist(None, str(s_url))
            _BREAKER.check_and_record(
                "arisu_cu_browser_action",
                current_title or current_url,
                {"action": "batch_navigate", "url": str(s_url), "idx": idx},
            )
            nav_res = cdp.navigate(tab.ws_url, str(s_url))
            current_title = str(nav_res.get("title") or current_title)
            current_url = str(nav_res.get("url") or s_url)
            check_browser_target_denylist(current_title, current_url)
            step_out["navigation"] = nav_res
            _SESSION.mutation_count += 1
        elif op == "set_viewport":
            vp = raw_step.get("viewport")
            w = int(raw_step.get("width") if vp is None else vp[0])
            h = int(raw_step.get("height") if vp is None else vp[1])
            step_out["viewport"] = cdp.set_viewport(tab.ws_url, w, h)
        elif op == "wait_for":
            s_sel = raw_step.get("selector")
            s_txt = raw_step.get("text")
            s_url_sub = raw_step.get("url_contains")
            s_to = float(raw_step.get("timeout_s", default_timeout_s))
            if not s_sel and not s_txt and not s_url_sub:
                raise InvalidParamComboError(
                    f"Batch step {idx} ('wait_for') requires selector, text, or url_contains"
                )
            wres = cdp.wait_for(
                tab.ws_url,
                selector=s_sel,
                text=s_txt,
                url_contains=s_url_sub,
                timeout_s=s_to,
            )
            current_title = str(wres.get("title") or current_title)
            current_url = str(wres.get("url") or current_url)
            check_browser_target_denylist(current_title, current_url)
            step_out["wait"] = wres
        elif op == "click":
            s_ref = raw_step.get("ref_id")
            s_sel = raw_step.get("selector")
            s_txt = raw_step.get("text")
            if s_ref is None and not s_sel and not s_txt:
                raise InvalidParamComboError(
                    f"Batch step {idx} ('click') requires ref_id, selector, or text"
                )
            sec = cdp.inspect_element_security(tab.ws_url, ref_id=s_ref, selector=s_sel, text=s_txt)
            if not sec.get("found"):
                raise BrowserElementNotFoundError(str(s_ref or s_sel or s_txt))
            if (
                is_sensitive_button_name(sec.get("text"))
                or is_sensitive_button_name(sec.get("label"))
                or is_sensitive_button_name(s_txt)
            ):
                label_desc = str(sec.get("text") or sec.get("label") or s_txt or s_sel or s_ref)
                _enforce_out_of_band_approval(
                    tool="arisu_cu_browser_action",
                    target_window=current_title or current_url,
                    action_desc=f"Browser click '{label_desc}'",
                    payload={
                        "action": "click",
                        "ref_id": s_ref,
                        "selector": s_sel,
                        "text": s_txt,
                    },
                    approval_token=step_tok,
                )
            _BREAKER.check_and_record(
                "arisu_cu_browser_action",
                current_title or current_url,
                {
                    "action": "batch_click",
                    "ref_id": s_ref,
                    "selector": s_sel,
                    "text": s_txt,
                    "i": idx,
                },
            )
            act = cdp.click_element(tab.ws_url, ref_id=s_ref, selector=s_sel, text=s_txt)
            if not act.get("clicked"):
                raise BrowserElementNotFoundError(str(s_ref or s_sel or s_txt))
            current_title = str(act.get("title") or current_title)
            current_url = str(act.get("url") or current_url)
            check_browser_target_denylist(current_title, current_url)
            step_out["click"] = act
            _SESSION.mutation_count += 1
        elif op in ("fill", "select"):
            s_ref = raw_step.get("ref_id")
            s_sel = raw_step.get("selector")
            s_txt = raw_step.get("text")
            s_val = raw_step.get("value")
            s_enter = bool(raw_step.get("press_enter", False))
            if (s_ref is None and not s_sel and not s_txt) or s_val is None:
                raise InvalidParamComboError(f"Batch step {idx} ('{op}') requires target and value")
            sec = cdp.inspect_element_security(tab.ws_url, ref_id=s_ref, selector=s_sel, text=s_txt)
            if not sec.get("found"):
                raise BrowserElementNotFoundError(str(s_ref or s_sel or s_txt))
            is_pw = sec.get("is_password")
            if is_pw is None or is_pw is True:
                state_flags["redact"] = True
            _enforce_password_guard(
                is_pw,
                tool="arisu_cu_browser_action",
                target_window=current_title or current_url,
                payload={"action": op, "ref_id": s_ref, "selector": s_sel, "text": s_txt},
                approval_token=step_tok,
            )
            _BREAKER.check_and_record(
                "arisu_cu_browser_action",
                current_title or current_url,
                {
                    "action": f"batch_{op}",
                    "ref_id": s_ref,
                    "selector": s_sel,
                    "text": s_txt,
                    "i": idx,
                },
            )
            act = cdp.fill_element(
                tab.ws_url,
                str(s_val),
                ref_id=s_ref,
                selector=s_sel,
                text=s_txt,
                press_enter=s_enter,
            )
            if not act.get("filled"):
                raise BrowserElementNotFoundError(str(s_ref or s_sel or s_txt))
            current_title = str(act.get("title") or current_title)
            current_url = str(act.get("url") or current_url)
            step_out["fill"] = act
            _SESSION.mutation_count += 1
        elif op == "extract":
            step_out["extract"] = cdp.extract_text(tab.ws_url, selector=raw_step.get("selector"))
        elif op == "eval":
            s_expr = raw_step.get("expression")
            if not s_expr:
                raise InvalidParamComboError(f"Batch step {idx} ('eval') requires 'expression'")
            _BREAKER.check_and_record(
                "arisu_cu_browser_action",
                current_title or current_url,
                {"action": "batch_eval", "expr_len": len(str(s_expr)), "i": idx},
            )
            step_out["result"] = cdp.eval_js(tab.ws_url, str(s_expr), await_promise=True)
            _SESSION.mutation_count += 1
        elif op == "snapshot":
            snap = cdp.snapshot(tab.ws_url)
            check_browser_target_denylist(
                str(snap.get("title") or current_title), str(snap.get("url") or current_url)
            )
            step_out["snapshot"] = snap
        elif op == "sleep":
            sec_s = min(max(float(raw_step.get("seconds", 0.2)), 0.0), MAX_WAIT_SECONDS)
            abortable_sleep(sec_s)
            step_out["slept_s"] = sec_s
        else:
            raise InvalidParamComboError(f"Unsupported browser batch op '{op}' at step {idx}")

        if raw_step.get("wait_after_s"):
            _browser_wait(float(raw_step["wait_after_s"]), 0.0)
        completed.append(step_out)

    hud.send_event(
        "state",
        state="working",
        text=f"Batch web selesai ({len(completed)} langkah)~",
        mood="wink",
    )


def _serialize_mcp_json(payload: dict[str, Any]) -> str:
    """Compact UTF-8 JSON serialization avoiding \\uXXXX bloat on non-ASCII/emoji text."""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _fit_mcp_scrape_inline_budget(
    out_scrape: dict[str, Any],
    *,
    max_bytes: int = lens_engine.LENS_MCP_INLINE_MAX_BYTES,
) -> dict[str, Any]:
    """Keep default MCP scrape payloads safely below the 10 KB host inline threshold.

    Preserves exact character continuity (`next_offset` / `next_value` / `remaining_chars`)
    so zero characters are lost across continuation chunks.
    """
    if isinstance(out_scrape.get("links"), list) and len(out_scrape["links"]) > 15:
        out_scrape["links_total"] = len(out_scrape["links"])
        out_scrape["links"] = out_scrape["links"][:15]

    cap_langs = out_scrape.get("caption_languages")
    if (
        out_scrape.get("has_transcript")
        and isinstance(cap_langs, list)
        and len(cap_langs) > 6
    ):
        active_lang = out_scrape.get("caption_lang")
        short_langs: list[str] = []
        if isinstance(active_lang, str) and active_lang:
            short_langs.append(active_lang)
        for code in cap_langs:
            if code not in short_langs:
                short_langs.append(code)
            if len(short_langs) >= 5:
                break
        out_scrape["caption_languages_count"] = len(cap_langs)
        out_scrape["caption_languages"] = short_langs

    md = out_scrape.get("markdown")
    if not isinstance(md, str) or len(md) <= 800:
        return out_scrape

    # Derive reusable directive prefix from existing next_value if present
    prefix = ""
    prev_nv = str(out_scrape.get("next_value") or "")
    if prev_nv:
        parts = [p for p in prev_nv.split(",") if p and not p.startswith("offset=")]
        prefix = ",".join(parts)
    elif out_scrape.get("mode") == "lens_youtube":
        sec = str(out_scrape.get("section") or "all")
        cc = int(out_scrape.get("comment_count") or 0)
        prefix = lens_engine.build_next_value_prefix(
            is_youtube=True,
            max_comments=cc,
            section=sec,
        )

    eff_offset = int(out_scrape.get("offset") or 0)
    total_chars = int(out_scrape.get("markdown_chars") or (eff_offset + len(md)))

    for _ in range(4):
        size_b = len(_serialize_mcp_json(out_scrape).encode("utf-8"))
        if size_b <= max_bytes:
            break
        cur_md = str(out_scrape["markdown"])
        if len(cur_md) <= 800:
            break
        overflow = size_b - max_bytes
        cut_chars = max(overflow, 96)
        new_len = max(800, len(cur_md) - cut_chars)
        trimmed = cur_md[:new_len]
        remaining = max(0, total_chars - (eff_offset + len(trimmed)))
        out_scrape["markdown"] = trimmed
        out_scrape["returned_chars"] = len(trimmed)
        out_scrape["remaining_chars"] = remaining
        out_scrape["truncated"] = remaining > 0
        if remaining > 0:
            next_off = eff_offset + len(trimmed)
            out_scrape["next_offset"] = next_off
            nv = f"{prefix},offset={next_off}" if prefix else f"offset={next_off}"
            out_scrape["next_value"] = nv
            if remaining > lens_engine.LENS_BULK_READ_THRESHOLD:
                out_scrape["bulk_read_value"] = (
                    f"{nv},max_chars={lens_engine.LENS_BULK_READ_MAX_CHARS}"
                )
            else:
                out_scrape.pop("bulk_read_value", None)
    return out_scrape


def _parse_lens_scrape_options(value: str | None) -> dict[str, Any]:
    """Parse lightweight `key=val` scrape directives from `value` without adding schema params."""
    raw = str(value or "").strip()
    if not raw or raw.lower() == "firecrawl":
        return {}
    opts: dict[str, Any] = {}
    for token in raw.split(","):
        part = token.strip()
        if not part:
            continue
        if "=" not in part:
            low_part = part.lower()
            if low_part == "no_comments":
                opts["include_comments"] = False
                opts["max_comments"] = 0
            elif low_part == "refresh":
                opts["refresh"] = True
            continue
        k, v = part.split("=", 1)
        key = k.strip().lower()
        val = v.strip()
        if key in ("comments", "max_comments") and val.isdigit():
            n = int(val)
            opts["max_comments"] = n
            opts["include_comments"] = n > 0
        elif key == "offset" and val.isdigit():
            opts["offset"] = int(val)
        elif key == "max_chars" and val.isdigit():
            opts["max_chars"] = int(val)
        elif key in ("lang", "langs") and val:
            langs = [
                x.strip().lower()
                for x in val.replace("|", "+").replace("/", "+").split("+")
                if x.strip()
            ]
            if langs:
                opts["preferred_langs"] = tuple(langs)
        elif key == "section" and val.lower() in lens_engine.LENS_VALID_SECTIONS:
            opts["section"] = val.lower()
        elif key == "refresh":
            opts["refresh"] = val.lower() not in ("0", "false", "no", "off")
    return opts


@mcp.tool(
    name="arisu_cu_browser_action",
    description=(
        "Fast DOM browser control over isolated Chrome CDP plus Arisu Lens v3 local zero-credit "
        "web/document reader, mapper & search (launch, navigate, snapshot, click, fill, select, "
        "wait_for, set_viewport, batch, eval, screenshot, scrape, search, map)."
    ),
    structured_output=False,
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
def arisu_cu_browser_action(
    action: Annotated[
        Literal[
            "launch",
            "connect",
            "tabs",
            "switch_tab",
            "close_tab",
            "navigate",
            "snapshot",
            "click",
            "fill",
            "select",
            "wait_for",
            "set_viewport",
            "batch",
            "eval",
            "screenshot",
            "scrape",
            "search",
            "map",
        ],
        Field(description="CDP browser fast-lane or Arisu Lens v3 scrape/search/map operation"),
    ],
    url: Annotated[
        str | None, Field(description="Target URL for launch, navigate, scrape, or map")
    ] = None,
    target_match: Annotated[
        str | None, Field(description="Tab URL or title substring filter")
    ] = None,
    ref_id: Annotated[int | None, Field(description="Element ref_id [1..N] from snapshot")] = None,
    selector: Annotated[
        str | None, Field(description="CSS selector for click, fill, select, or wait_for")
    ] = None,
    text: Annotated[
        str | None, Field(description="Visible text/label match for click, fill, or wait_for")
    ] = None,
    value: Annotated[
        str | None, Field(description="Input text or option value for fill/select")
    ] = None,
    expression: Annotated[
        str | None, Field(description="JavaScript expression for action='eval'")
    ] = None,
    steps: Annotated[
        list[dict[str, Any]] | None,
        Field(description="Ordered step list for action='batch' (max 20)"),
    ] = None,
    viewport: Annotated[
        list[int] | None,
        Field(description="Viewport [width, height] for action='set_viewport'"),
    ] = None,
    timeout_s: Annotated[
        float, Field(description="Wait timeout seconds for wait_for (0.2..20s)")
    ] = CDP_WAIT_DEFAULT_TIMEOUT_S,
    profile: Annotated[
        str, Field(description="Isolated profile name (e.g. 'default', 'work')")
    ] = "default",
    monitor: Annotated[
        str, Field(description="Target monitor on launch ('1', '2', 'active')")
    ] = "2",
    press_enter: Annotated[bool, Field(description="Submit/press Enter after fill")] = False,
    snapshot_after: Annotated[
        bool, Field(description="Include DOM snapshot after navigate/click/fill/batch")
    ] = True,
    approval_token: Annotated[
        str | None, Field(description="Single-use HUD approval token")
    ] = None,
    wait_after_s: Annotated[
        float, Field(description="Post-action wait before snapshot (0..5s)")
    ] = 0.0,
) -> list[TextContent | ImageContent]:
    t0 = time.perf_counter()
    redact = False
    completed_batch: list[dict[str, Any]] = []
    batch_flags: dict[str, Any] = {"redact": False, "failed_step_index": 0, "failed_op": ""}
    try:
        _CORNER_FAILSAFE.start()
        check_ready()
        if url is not None:
            check_browser_target_denylist(None, url)
        if target_match is not None:
            check_browser_target_denylist(target_match, target_match)

        cdp = get_cdp_client()
        hud = get_hud_client()

        if action == "scrape":
            if not url:
                raise InvalidParamComboError("action='scrape' requires url")
            check_browser_target_denylist(None, url)
            use_firecrawl = str(value or "").strip().lower() == "firecrawl"
            hud.send_event(
                "state",
                state="working",
                text="Firecrawl scrape~" if use_firecrawl else "Arisu Lens scrape~",
                mood="wink",
            )
            fc_timeout = max(float(timeout_s), 10.0)
            if use_firecrawl:
                try:
                    scraped = firecrawl_client.scrape_url(url, timeout_s=fc_timeout)
                except firecrawl_client.FirecrawlNotConfiguredError as exc:
                    _AUDIT.log(
                        session_id=_SESSION.session_id,
                        tool="arisu_cu_browser_action",
                        status="blocked",
                        target_window=url,
                        code=exc.code,
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                        args={"action": "scrape", "url": url, "engine": "firecrawl"},
                    )
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps(
                                {
                                    "ok": False,
                                    "action": "scrape",
                                    "code": exc.code,
                                    "error": exc.message,
                                    "fallback_hint": (
                                        "Omit value='firecrawl' to use free local Arisu Lens "
                                        "(0 credits), or call navigate + snapshot."
                                    ),
                                }
                            ),
                        )
                    ]
            else:
                lens_opts = _parse_lens_scrape_options(value)
                explicit_max_chars = "max_chars" in lens_opts
                call_opts = dict(lens_opts)
                if "max_comments" in lens_opts:
                    call_opts["comments_explicit"] = True
                if "preferred_langs" in lens_opts:
                    call_opts["strict_lang_order"] = True
                if not explicit_max_chars:
                    call_opts["max_chars"] = lens_engine.LENS_MCP_INLINE_MAX_CHARS
                call_opts["compact_continuation"] = True
                scraped = lens_engine.scrape_url(url, timeout_s=fc_timeout, **call_opts)
            check_browser_target_denylist(scraped.get("title"), scraped.get("url"))
            out_scrape = {"action": "scrape", **scraped}
            if not use_firecrawl and not explicit_max_chars:
                out_scrape = _fit_mcp_scrape_inline_budget(out_scrape)
            _AUDIT.log(
                session_id=_SESSION.session_id,
                tool="arisu_cu_browser_action",
                status="ok",
                target_window=str(scraped.get("title") or url),
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                args={
                    "action": "scrape",
                    "url": url,
                    "engine": scraped.get("engine", "firecrawl"),
                },
            )
            return [TextContent(type="text", text=_serialize_mcp_json(out_scrape))]

        if action == "search":
            query = str(text or "").strip()
            use_firecrawl = str(value or "").strip().lower() == "firecrawl"
            if not query and not use_firecrawl:
                query = str(value or "").strip()
            if not query:
                raise InvalidParamComboError("action='search' requires text (search query)")
            hud.send_event(
                "state",
                state="working",
                text="Firecrawl search~" if use_firecrawl else "Arisu Lens search~",
                mood="wink",
            )
            fc_timeout = max(float(timeout_s), 10.0)
            if use_firecrawl:
                try:
                    searched = firecrawl_client.search_web(query, timeout_s=fc_timeout)
                except firecrawl_client.FirecrawlNotConfiguredError as exc:
                    _AUDIT.log(
                        session_id=_SESSION.session_id,
                        tool="arisu_cu_browser_action",
                        status="blocked",
                        target_window=query,
                        code=exc.code,
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                        args={"action": "search", "query": query, "engine": "firecrawl"},
                    )
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps(
                                {
                                    "ok": False,
                                    "action": "search",
                                    "code": exc.code,
                                    "error": exc.message,
                                    "fallback_hint": (
                                        "Omit value='firecrawl' to use free local Arisu Lens "
                                        "(0 credits), or use built-in search_web."
                                    ),
                                }
                            ),
                        )
                    ]
            else:
                searched = lens_engine.search_web(query, timeout_s=fc_timeout)
            safe_results: list[dict[str, str]] = []
            blocked_count = 0
            for item in searched.get("results", []):
                try:
                    check_browser_target_denylist(item.get("title"), item.get("url"))
                    safe_results.append(item)
                except ArisuError:
                    blocked_count += 1
            out_search = {
                "action": "search",
                **searched,
                "results": safe_results,
                "count": len(safe_results),
                "filtered_by_policy": blocked_count,
            }
            _AUDIT.log(
                session_id=_SESSION.session_id,
                tool="arisu_cu_browser_action",
                status="ok",
                target_window=query,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                args={
                    "action": "search",
                    "query": query,
                    "count": len(safe_results),
                    "engine": searched.get("engine", "firecrawl"),
                },
            )
            return [TextContent(type="text", text=_serialize_mcp_json(out_search))]

        if action == "map":
            if not url:
                raise InvalidParamComboError("action='map' requires url")
            check_browser_target_denylist(None, url)
            hud.send_event("state", state="working", text="Arisu Lens map~", mood="wink")
            fc_timeout = max(float(timeout_s), 10.0)
            mapped = lens_engine.map_site(url, query=text, timeout_s=fc_timeout)
            safe_urls: list[str] = []
            blocked_count = 0
            for item_url in mapped.get("urls", []):
                try:
                    check_browser_target_denylist(None, item_url)
                    safe_urls.append(item_url)
                except ArisuError:
                    blocked_count += 1
            out_map = {
                "action": "map",
                **mapped,
                "urls": safe_urls,
                "count": len(safe_urls),
                "filtered_by_policy": blocked_count,
            }
            _AUDIT.log(
                session_id=_SESSION.session_id,
                tool="arisu_cu_browser_action",
                status="ok",
                target_window=url,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                args={"action": "map", "url": url, "query": text, "count": len(safe_urls)},
            )
            return [TextContent(type="text", text=_serialize_mcp_json(out_map))]

        if (
            action == "batch"
            and isinstance(steps, list)
            and steps
            and all(
                isinstance(s, dict) and str(s.get("op", "")).strip().lower() == "scrape"
                for s in steps
            )
        ):
            batch_urls: list[str] = []
            per_url_opts: list[dict[str, Any]] = []
            default_val_opts = _parse_lens_scrape_options(value)
            for idx, raw_step in enumerate(steps):
                s_url = str(raw_step.get("url") or "").strip()
                if not s_url:
                    raise InvalidParamComboError(f"Batch step {idx} ('scrape') requires url")
                check_browser_target_denylist(None, s_url)
                batch_urls.append(s_url)
                step_val = raw_step.get("value")
                step_opts = (
                    _parse_lens_scrape_options(str(step_val))
                    if step_val is not None
                    else dict(default_val_opts)
                )
                if "max_comments" in step_opts:
                    step_opts["comments_explicit"] = True
                if "preferred_langs" in step_opts:
                    step_opts["strict_lang_order"] = True
                per_url_opts.append(step_opts)
            hud.send_event(
                "state",
                state="working",
                text=f"Arisu Lens batch ({len(batch_urls)} URL)~",
                mood="wink",
            )
            fc_timeout = max(float(timeout_s), 10.0)
            adaptive_each = 4000 if len(batch_urls) <= 2 else 6000
            has_any_opts = any(bool(o) for o in per_url_opts)
            batch_kwargs: dict[str, Any] = {
                "timeout_s": fc_timeout,
                "max_chars_each": adaptive_each,
            }
            if has_any_opts:
                batch_kwargs["per_url_options"] = per_url_opts
            batch_res = lens_engine.scrape_many(batch_urls, **batch_kwargs)
            safe_items: list[dict[str, Any]] = []
            for item in batch_res.get("results", []):
                if item.get("ok"):
                    check_browser_target_denylist(item.get("title"), item.get("url"))
                safe_items.append(item)
            out_bscrape = {"action": "batch", **batch_res, "results": safe_items}
            _AUDIT.log(
                session_id=_SESSION.session_id,
                tool="arisu_cu_browser_action",
                status="ok",
                target_window=f"lens_batch({len(batch_urls)})",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                args={"action": "batch", "op": "scrape", "count": len(batch_urls)},
            )
            return [TextContent(type="text", text=_serialize_mcp_json(out_bscrape))]

        if action == "launch":
            monitors = enumerate_monitors()
            mon = resolve_monitor(monitors, monitor)
            mon_rect = (mon.left, mon.top, mon.width, mon.height)
            _BREAKER.check_and_record(
                "arisu_cu_browser_action",
                url or profile,
                {"action": "launch", "profile": profile, "url": url},
            )
            hud.send_event("state", state="working", text=f"Chrome CDP ({profile})~", mood="wink")
            launch_res = cdp.launch_or_connect(profile=profile, url=url, monitor_rect=mon_rect)
            tab = cdp.resolve_tab(int(launch_res["port"]), target_match)
            check_browser_target_denylist(tab.title, tab.url)
            _SESSION.mutation_count += 1
            out: dict[str, Any] = {
                "ok": True,
                "action": "launch",
                **launch_res,
                "tab": tab.to_dict(),
            }
            if url and snapshot_after:
                out["snapshot"] = cdp.snapshot(tab.ws_url)
            _AUDIT.log(
                session_id=_SESSION.session_id,
                tool="arisu_cu_browser_action",
                status="ok",
                target_window=tab.title or tab.url,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                args={"action": "launch", "profile": profile, "url": url},
            )
            return [TextContent(type="text", text=json.dumps(out))]

        if action == "connect":
            port = cdp.discover_port(profile=profile)
            if port is None:
                raise BrowserConnectionError(
                    "No active CDP browser found; call arisu_cu_browser_action(action='launch')"
                )
            tabs = cdp.list_tabs(port)
            safe_tabs = []
            for t in tabs:
                check_browser_target_denylist(t.title, t.url)
                safe_tabs.append(t.to_dict())
            _AUDIT.log(
                session_id=_SESSION.session_id,
                tool="arisu_cu_browser_action",
                status="ok",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                args={"action": "connect", "profile": profile},
            )
            return [
                TextContent(
                    type="text",
                    text=json.dumps(
                        {"ok": True, "action": "connect", "port": port, "tabs": safe_tabs}
                    ),
                )
            ]

        port = cdp.discover_port(profile=profile)
        if port is None and action in ("navigate", "batch"):
            monitors = enumerate_monitors()
            mon = resolve_monitor(monitors, monitor)
            mon_rect = (mon.left, mon.top, mon.width, mon.height)
            launch_res = cdp.launch_or_connect(profile=profile, url=None, monitor_rect=mon_rect)
            port = int(launch_res["port"])
        if port is None:
            raise BrowserConnectionError(
                "No active CDP browser found; call arisu_cu_browser_action(action='launch')"
            )

        if action == "tabs":
            tabs = cdp.list_tabs(port)
            safe_tabs = []
            for t in tabs:
                check_browser_target_denylist(t.title, t.url)
                safe_tabs.append(t.to_dict())
            _AUDIT.log(
                session_id=_SESSION.session_id,
                tool="arisu_cu_browser_action",
                status="ok",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                args={"action": "tabs", "port": port},
            )
            return [
                TextContent(
                    type="text",
                    text=json.dumps(
                        {"ok": True, "action": "tabs", "port": port, "tabs": safe_tabs}
                    ),
                )
            ]

        tab = cdp.resolve_tab(port, target_match)
        check_browser_target_denylist(tab.title, tab.url)
        res_out: dict[str, Any] = {"ok": True, "action": action, "port": port, "tab": tab.to_dict()}

        if action == "switch_tab":
            hud.send_event("state", state="working", text="Pindah tab Chrome~", mood="smile")
            if snapshot_after:
                res_out["snapshot"] = cdp.snapshot(tab.ws_url)
        elif action == "close_tab":
            _BREAKER.check_and_record(
                "arisu_cu_browser_action",
                tab.title or tab.url,
                {"action": "close_tab", "target_id": tab.target_id},
            )
            cdp.close_tab(port, tab.target_id)
            _SESSION.mutation_count += 1
        elif action == "navigate":
            if not url:
                raise InvalidParamComboError("url is required for action='navigate'")
            _BREAKER.check_and_record(
                "arisu_cu_browser_action",
                tab.title or tab.url,
                {"action": "navigate", "url": url},
            )
            hud.send_event("state", state="searching", text=f"Buka {url[:26]}~", mood="focused")
            nav_res = cdp.navigate(tab.ws_url, url)
            check_browser_target_denylist(
                str(nav_res.get("title") or ""), str(nav_res.get("url") or url)
            )
            _browser_wait(wait_after_s, 0.0)
            res_out["navigation"] = nav_res
            if snapshot_after:
                snap = cdp.snapshot(tab.ws_url)
                check_browser_target_denylist(
                    str(snap.get("title") or ""), str(snap.get("url") or url)
                )
                res_out["snapshot"] = snap
            _SESSION.mutation_count += 1
        elif action == "wait_for":
            if not selector and not text and not url:
                raise InvalidParamComboError(
                    "selector, text, or url substring is required for action='wait_for'"
                )
            hud.send_event("state", state="searching", text="Menunggu elemen DOM…", mood="focused")
            wres = cdp.wait_for(
                tab.ws_url,
                selector=selector,
                text=text,
                url_contains=url,
                timeout_s=timeout_s,
            )
            check_browser_target_denylist(
                str(wres.get("title") or tab.title), str(wres.get("url") or tab.url)
            )
            res_out["wait"] = wres
            if snapshot_after:
                res_out["snapshot"] = cdp.snapshot(tab.ws_url)
        elif action == "set_viewport":
            if not viewport or len(viewport) != 2:
                raise InvalidParamComboError(
                    "viewport=[width, height] is required for action='set_viewport'"
                )
            hud.send_event(
                "state",
                state="working",
                text=f"Viewport {viewport[0]}x{viewport[1]}~",
                mood="smile",
            )
            res_out["viewport"] = cdp.set_viewport(tab.ws_url, int(viewport[0]), int(viewport[1]))
            if snapshot_after:
                res_out["snapshot"] = cdp.snapshot(tab.ws_url)
        elif action == "batch":
            if not steps:
                raise InvalidParamComboError("steps is required for action='batch'")
            hud.send_event(
                "state",
                state="working",
                text=f"Batch web ({len(steps)} langkah)…",
                mood="focused",
            )
            _run_browser_batch_steps(
                cdp,
                hud,
                tab,
                steps,
                default_approval_token=approval_token,
                default_timeout_s=timeout_s,
                completed=completed_batch,
                state_flags=batch_flags,
            )
            redact = bool(batch_flags.get("redact"))
            res_out["executed"] = True
            res_out["step_count"] = len(completed_batch)
            res_out["steps"] = completed_batch
            _browser_wait(wait_after_s, 0.0)
            if snapshot_after:
                snap = cdp.snapshot(tab.ws_url)
                check_browser_target_denylist(
                    str(snap.get("title") or ""), str(snap.get("url") or "")
                )
                res_out["snapshot"] = snap
            get_facts = getattr(cdp, "get_session_facts", None)
            if callable(get_facts):
                res_out["session_facts"] = get_facts(tab.ws_url)
        elif action == "snapshot":
            _browser_wait(wait_after_s, 0.0)
            hud.send_event("state", state="searching", text="Baca DOM halaman~", mood="smile")
            snap = cdp.snapshot(tab.ws_url)
            check_browser_target_denylist(
                str(snap.get("title") or tab.title), str(snap.get("url") or tab.url)
            )
            res_out["snapshot"] = snap
        elif action == "click":
            if ref_id is None and not selector and not text:
                raise InvalidParamComboError(
                    "ref_id, selector, or text is required for action='click'"
                )
            sec = cdp.inspect_element_security(
                tab.ws_url, ref_id=ref_id, selector=selector, text=text
            )
            if not sec.get("found"):
                raise BrowserElementNotFoundError(str(ref_id or selector or text))
            if (
                is_sensitive_button_name(sec.get("text"))
                or is_sensitive_button_name(sec.get("label"))
                or is_sensitive_button_name(text)
            ):
                label_desc = str(sec.get("text") or sec.get("label") or text or selector or ref_id)
                _enforce_out_of_band_approval(
                    tool="arisu_cu_browser_action",
                    target_window=tab.title or tab.url,
                    action_desc=f"Browser click '{label_desc}'",
                    payload={
                        "action": "click",
                        "ref_id": ref_id,
                        "selector": selector,
                        "text": text,
                    },
                    approval_token=approval_token,
                )
            _BREAKER.check_and_record(
                "arisu_cu_browser_action",
                tab.title or tab.url,
                {"action": "click", "ref_id": ref_id, "selector": selector, "text": text},
            )
            cue = str(sec.get("text") or text or selector or ref_id)[:22]
            hud.send_event("state", state="working", text=f"Klik DOM '{cue}'~", mood="wink")
            act = cdp.click_element(tab.ws_url, ref_id=ref_id, selector=selector, text=text)
            if not act.get("clicked"):
                raise BrowserElementNotFoundError(str(ref_id or selector or text))
            res_out["executed"] = True
            res_out["click"] = act
            _browser_wait(wait_after_s, 0.35)
            if snapshot_after:
                snap = cdp.snapshot(tab.ws_url)
                check_browser_target_denylist(
                    str(snap.get("title") or ""), str(snap.get("url") or "")
                )
                res_out["snapshot"] = snap
            get_facts = getattr(cdp, "get_session_facts", None)
            if callable(get_facts):
                res_out["session_facts"] = get_facts(tab.ws_url)
            _SESSION.mutation_count += 1
        elif action in ("fill", "select"):
            if (ref_id is None and not selector and not text) or value is None:
                raise InvalidParamComboError(
                    "ref_id/selector/text and value are required for fill or select"
                )
            sec = cdp.inspect_element_security(
                tab.ws_url, ref_id=ref_id, selector=selector, text=text
            )
            if not sec.get("found"):
                raise BrowserElementNotFoundError(str(ref_id or selector or text))
            is_pw = sec.get("is_password")
            if is_pw is None or is_pw is True:
                redact = True
            _enforce_password_guard(
                is_pw,
                tool="arisu_cu_browser_action",
                target_window=tab.title or tab.url,
                payload={"action": action, "ref_id": ref_id, "selector": selector, "text": text},
                approval_token=approval_token,
            )
            _BREAKER.check_and_record(
                "arisu_cu_browser_action",
                tab.title or tab.url,
                {
                    "action": action,
                    "ref_id": ref_id,
                    "selector": selector,
                    "text": text,
                    "press_enter": press_enter,
                },
            )
            hud.send_event(
                "state", state="typing", text=f"Isi DOM ({len(value)} kar)~", mood="focused"
            )
            act = cdp.fill_element(
                tab.ws_url,
                value,
                ref_id=ref_id,
                selector=selector,
                text=text,
                press_enter=press_enter,
            )
            if not act.get("filled"):
                raise BrowserElementNotFoundError(str(ref_id or selector or text))
            res_out["executed"] = True
            res_out["fill"] = act
            _browser_wait(wait_after_s, 0.9 if press_enter else 0.35)
            if snapshot_after:
                snap = cdp.snapshot(tab.ws_url)
                check_browser_target_denylist(
                    str(snap.get("title") or ""), str(snap.get("url") or "")
                )
                res_out["snapshot"] = snap
            get_facts = getattr(cdp, "get_session_facts", None)
            if callable(get_facts):
                res_out["session_facts"] = get_facts(tab.ws_url)
            _SESSION.mutation_count += 1
        elif action == "eval":
            if not expression:
                raise InvalidParamComboError("expression is required for action='eval'")
            _BREAKER.check_and_record(
                "arisu_cu_browser_action",
                tab.title or tab.url,
                {"action": "eval", "expr_len": len(expression)},
            )
            hud.send_event("state", state="working", text="Eksekusi skrip DOM~", mood="focused")
            res_out["executed"] = True
            res_out["result"] = cdp.eval_js(tab.ws_url, expression, await_promise=True)
            _SESSION.mutation_count += 1
        elif action == "screenshot":
            _browser_wait(wait_after_s, 0.0)
            hud.send_event("state", state="searching", text="Potret tab Chrome~", mood="wink")
            monitors = enumerate_monitors()
            mon = resolve_monitor(monitors, monitor)
            shot_meta, b64 = cdp.capture_tab_webp(tab.ws_url, monitor_index=mon.index)
            res_out.update(shot_meta)
            res_out["vision_notice"] = (
                "CRITICAL: If Antigravity offloads this image to file:///.../media_0.webp, "
                "you MUST call read_file on that .webp path before taking any action."
            )
            _AUDIT.log(
                session_id=_SESSION.session_id,
                tool="arisu_cu_browser_action",
                status="ok",
                target_window=tab.title or tab.url,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                args={"action": "screenshot", "target_match": target_match},
            )
            return [
                TextContent(type="text", text=json.dumps(res_out)),
                ImageContent(type="image", data=b64, mimeType="image/webp"),
            ]

        _AUDIT.log(
            session_id=_SESSION.session_id,
            tool="arisu_cu_browser_action",
            status="ok",
            target_window=tab.title or tab.url,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            args={
                "action": action,
                "url": url,
                "ref_id": ref_id,
                "selector": selector,
                "text": text,
                "value": "[REDACTED]" if redact and value is not None else value,
                "press_enter": press_enter,
                "step_count": len(steps) if steps else None,
                "approval_token": approval_token,
            },
            redact_text=redact,
        )
        return [TextContent(type="text", text=json.dumps(res_out))]
    except ArisuError as exc:
        if batch_flags.get("redact"):
            redact = True
        _notify_hud_error(exc.code)
        _AUDIT.log(
            session_id=_SESSION.session_id,
            tool="arisu_cu_browser_action",
            status="blocked",
            target_window=str(url or target_match or profile),
            code=exc.code,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            args={
                "action": action,
                "url": url,
                "value": "[REDACTED]" if redact and value is not None else value,
                "approval_token": approval_token,
            },
            redact_text=redact,
        )
        if action == "batch":
            return [
                TextContent(
                    type="text",
                    text=json.dumps(
                        {
                            "ok": False,
                            "code": exc.code,
                            "error": exc.message,
                            "failed_step_index": batch_flags.get("failed_step_index", 0),
                            "failed_op": batch_flags.get("failed_op", ""),
                            "completed_steps": completed_batch,
                            "partial_executed": len(completed_batch) > 0,
                        }
                    ),
                )
            ]
        return _err_contents(exc.code, exc.message)
    except Exception as exc:
        _notify_hud_error("BROWSER_ERROR")
        return _err_contents("BROWSER_ERROR", str(exc))


def _wait_for_uia_element(
    *,
    monitor: str,
    window_title: str | None = None,
    name_contains: str | None = None,
    control_type: str | None = None,
    timeout_s: float = 3.0,
) -> dict[str, Any]:
    """Event-driven abortable poll until a matching UIA element appears on screen."""
    check_ready()
    if window_title:
        check_window_denylist(window_title)
    clamped = min(max(float(timeout_s), 0.2), 15.0)
    t0 = time.monotonic()
    deadline = t0 + clamped
    name_q = (name_contains or "").strip().lower()
    type_q = (control_type or "").strip().lower()
    uia_client = get_uia_client()

    while True:
        check_ready()
        monitors = enumerate_monitors()
        fg_hwnd, fg_rect = get_foreground_window_info()
        cursor_px = get_cursor_pos()
        target_mon = resolve_monitor(monitors, monitor, fg_rect=fg_rect, cursor_pos=cursor_px)
        if not window_title:
            _check_monitor_denylist(target_mon, monitors)
        target_hwnd = (
            None
            if window_title
            else _resolve_hwnd_on_monitor(target_mon, monitors, fg_hwnd, fg_rect)
        )
        try:
            root_name, elements = uia_client.inspect_tree(
                target_mon,
                window_title=window_title,
                hwnd=target_hwnd,
                max_depth=UIA_VERIFY_MAX_DEPTH,
                max_items=UIA_VERIFY_MAX_ITEMS,
                interactive_only=True,
            )
            check_window_denylist(root_name)
            uia_client.update_som_registry(elements)
            for el in elements:
                name_ok = not name_q or name_q in el.name.lower()
                type_ok = not type_q or type_q in el.control_type.lower()
                if name_ok and type_ok:
                    return {
                        "matched": True,
                        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                        "root_window_title": root_name,
                        "element": {
                            "id": el.element_id,
                            "name": el.name,
                            "type": el.control_type,
                            "center_norm": list(el.center_norm),
                        },
                    }
        except ArisuError:
            raise
        except Exception:
            pass
        if time.monotonic() >= deadline:
            raise ArisuError(
                "UIA_WAIT_TIMEOUT",
                f"Timed out after {clamped:.1f}s waiting for UIA control "
                f"(name='{name_contains}', type='{control_type}')",
            )
        abortable_sleep(min(0.12, max(0.02, deadline - time.monotonic())))


def _check_uia_exists(
    *,
    monitor: int | str = "active",
    window_title: str | None = None,
    name_contains: str | None = None,
    control_type: str | None = None,
) -> dict[str, Any]:
    """Single non-blocking UIA probe returning whether a matching element currently exists."""
    name_q = (name_contains or "").strip().lower()
    type_q = (control_type or "").strip().lower()
    if not name_q and not type_q:
        raise InvalidParamComboError(
            "if_uia_exists/wait_uia_disappear requires 'name_contains' or 'control_type'"
        )
    monitors = enumerate_monitors()
    fg_hwnd, fg_rect = get_foreground_window_info()
    cursor_px = get_cursor_pos()
    target_mon = resolve_monitor(monitors, monitor, fg_rect=fg_rect, cursor_pos=cursor_px)
    _check_monitor_denylist(target_mon, monitors)
    target_hwnd = (
        find_window(monitors, window_title).hwnd
        if window_title
        else _resolve_hwnd_on_monitor(target_mon, monitors, fg_hwnd, fg_rect)
    )
    uia_client = get_uia_client()
    root_name, elements = uia_client.inspect_tree(
        target_mon,
        hwnd=target_hwnd,
        max_depth=UIA_VERIFY_MAX_DEPTH,
        max_items=UIA_VERIFY_MAX_ITEMS,
        interactive_only=True,
    )
    check_window_denylist(root_name)
    uia_client.update_som_registry(elements)
    for el in elements:
        name_ok = not name_q or name_q in el.name.lower()
        type_ok = not type_q or type_q in el.control_type.lower()
        if name_ok and type_ok:
            return {
                "exists": True,
                "root_window_title": root_name,
                "element": {
                    "id": el.element_id,
                    "name": el.name,
                    "type": el.control_type,
                    "center_norm": list(el.center_norm),
                },
            }
    return {"exists": False, "root_window_title": root_name, "element": None}


def _wait_for_uia_disappear(
    *,
    monitor: int | str = "active",
    window_title: str | None = None,
    name_contains: str | None = None,
    control_type: str | None = None,
    timeout_s: float = 3.0,
) -> dict[str, Any]:
    """Poll UIA until the matching element disappears or timeout expires."""
    clamped = min(max(float(timeout_s), 0.1), 15.0)
    t0 = time.monotonic()
    deadline = t0 + clamped
    while True:
        check_ready()
        res = _check_uia_exists(
            monitor=monitor,
            window_title=window_title,
            name_contains=name_contains,
            control_type=control_type,
        )
        if not res["exists"]:
            return {
                "disappeared": True,
                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                "root_window_title": res["root_window_title"],
            }
        if time.monotonic() >= deadline:
            raise ArisuError(
                "UIA_WAIT_TIMEOUT",
                f"Timed out after {clamped:.1f}s waiting for UIA control to disappear "
                f"(name='{name_contains}', type='{control_type}')",
            )
        abortable_sleep(min(0.12, max(0.02, deadline - time.monotonic())))


def _resolve_element_id_by_name(element_name: str) -> int | None:
    """Resolve an element_id from the current UIA SoM registry by case-insensitive substring."""
    q = element_name.strip().lower()
    if not q:
        return None
    uia = get_uia_client()
    registry = getattr(uia, "_som_registry", None)
    if not isinstance(registry, dict):
        return None
    partial_id: int | None = None
    for el_id, box in registry.items():
        name_low = str(getattr(box, "name", "") or "").strip().lower()
        if name_low == q:
            return int(el_id)
        if partial_id is None and q in name_low:
            partial_id = int(el_id)
    return partial_id


@mcp.tool(
    name="arisu_cu_batch_actions",
    description=(
        "Execute ordered Windows desktop Win32/UIA steps fail-fast with per-step guardrails "
        "and a single text-first ('uia') or visual verification at the end."
    ),
    structured_output=False,
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=False,
    ),
)
def arisu_cu_batch_actions(
    steps: Annotated[
        list[dict[str, Any]],
        Field(description="Ordered desktop step dicts (max 20)"),
    ],
    expected_window: Annotated[
        str | None, Field(description="Default target window title substring for steps")
    ] = None,
    monitor: Annotated[
        str, Field(description="Default monitor: 'active', 'primary', 'secondary', '1'/'2'")
    ] = "active",
    approval_token: Annotated[
        str | None, Field(description="Single-use HUD approval token")
    ] = None,
    verify_mode: Annotated[
        Literal["none", "uia", "uia_diff", "delta", "clean", "grid", "som"],
        Field(description="Final verify mode ('uia', 'uia_diff', 'delta', 'grid', 'som', 'none')"),
    ] = "uia",
    wait_after_s: Annotated[
        float, Field(description="Wait seconds before final verification (0..5s)")
    ] = 0.0,
    speed: Annotated[
        Literal["natural", "fast"],
        Field(description="Default speed tier for batch steps ('natural' or 'fast')"),
    ] = "natural",
) -> list[TextContent | ImageContent]:
    t0 = time.perf_counter()
    completed: list[dict[str, Any]] = []
    before_rgb = None
    try:
        _CORNER_FAILSAFE.start()
        _DOUBLE_ESC.start()
        _KEYBOARD_TAKEOVER.start()
        _KEYBOARD_TAKEOVER.set_armed(True)
        check_ready()
        if not isinstance(steps, list) or not steps:
            raise InvalidParamComboError("steps must be a non-empty list")
        if len(steps) > BATCH_MAX_STEPS:
            raise InvalidParamComboError(
                f"steps exceeds max {BATCH_MAX_STEPS} operations per batch"
            )
        if verify_mode == "delta":
            monitors_pre = enumerate_monitors()
            _, fg_rect_pre = get_foreground_window_info()
            mon_pre = resolve_monitor(
                monitors_pre, monitor, fg_rect=fg_rect_pre, cursor_pos=get_cursor_pos()
            )
            before_rgb = get_cached_monitor_frame(mon_pre.index)

        hud = get_hud_client()
        hud.send_event(
            "state",
            state="working",
            text=f"Batch desktop ({len(steps)} langkah, {speed})…",
            mood="focused",
        )

        last_monitor = monitor

        def _run_step_list(
            step_list: list[dict[str, Any]], depth: int = 0
        ) -> dict[str, Any] | None:
            nonlocal last_monitor
            for idx, raw_step in enumerate(step_list):
                check_ready()
                if not isinstance(raw_step, dict):
                    raise InvalidParamComboError(f"Batch step {idx} must be a dict")
                op = str(raw_step.get("op") or raw_step.get("action") or "").strip().lower()
                step_mon = str(raw_step.get("monitor") or monitor)
                step_win = raw_step.get("expected_window")
                if step_win is None:
                    step_win = expected_window
                step_tok = raw_step.get("approval_token") or approval_token
                step_speed: Literal["natural", "fast"] = (
                    "fast" if str(raw_step.get("speed") or speed).lower() == "fast" else "natural"
                )
                last_monitor = step_mon

                if op == "window":
                    w_act = str(
                        raw_step.get("window_action") or raw_step.get("sub_action") or "focus"
                    )
                    title_arg = str(raw_step.get("title_or_hwnd") or step_win or "")
                    if not title_arg:
                        raise InvalidParamComboError(
                            f"Batch step {idx} ('window') requires 'title_or_hwnd'"
                        )
                    sub_items = arisu_cu_window_action(
                        action=w_act,  # type: ignore[arg-type]
                        title_or_hwnd=title_arg,
                        target_monitor=raw_step.get("target_monitor"),
                        verify_mode="none",
                    )
                elif op in ("click", "double_click", "right_click", "move", "drag"):
                    el_id = raw_step.get("element_id")
                    if el_id is None and raw_step.get("element_name"):
                        el_id = _resolve_element_id_by_name(str(raw_step["element_name"]))
                        if el_id is None:
                            raise ArisuError(
                                "ELEMENT_NOT_FOUND",
                                f"UIA element matching '{raw_step['element_name']}' not found",
                            )
                    sub_items = arisu_cu_mouse_action(
                        action=op,  # type: ignore[arg-type]
                        x=int(raw_step.get("x", 0)),
                        y=int(raw_step.get("y", 0)),
                        monitor=step_mon,
                        end_x=raw_step.get("end_x"),
                        end_y=raw_step.get("end_y"),
                        expected_window=step_win,
                        element_id=el_id,
                        type_text=raw_step.get("type_text"),
                        press_enter=bool(raw_step.get("press_enter", False)),
                        approval_token=step_tok,
                        verify_mode="none",
                        speed=step_speed,
                    )
                elif op in ("type", "press", "hotkey"):
                    if not step_win:
                        raise InvalidParamComboError(
                            f"Batch step {idx} ('{op}') requires expected_window"
                        )
                    default_tm = "fast" if step_speed == "fast" else "natural"
                    sub_items = arisu_cu_keyboard_action(
                        action=op,  # type: ignore[arg-type]
                        expected_window=str(step_win),
                        text=raw_step.get("text"),
                        keys=raw_step.get("keys"),
                        approval_token=step_tok,
                        typing_mode=raw_step.get("typing_mode", default_tm),
                        press_enter=bool(raw_step.get("press_enter", False)),
                        verify_mode="none",
                    )
                elif op == "scroll":
                    sub_items = arisu_cu_scroll_action(
                        x=int(raw_step.get("x", 500)),
                        y=int(raw_step.get("y", 500)),
                        direction=raw_step.get("direction", "down"),
                        amount=int(raw_step.get("amount", 3)),
                        monitor=step_mon,
                        verify_mode="none",
                    )
                elif op == "wait_uia":
                    wres = _wait_for_uia_element(
                        monitor=step_mon,
                        window_title=raw_step.get("window_title"),
                        name_contains=raw_step.get("name_contains"),
                        control_type=raw_step.get("control_type"),
                        timeout_s=float(raw_step.get("timeout_s", 3.0)),
                    )
                    completed.append({"index": len(completed), "op": op, "ok": True, **wres})
                    continue
                elif op == "wait_uia_disappear":
                    wres = _wait_for_uia_disappear(
                        monitor=step_mon,
                        window_title=raw_step.get("window_title"),
                        name_contains=raw_step.get("name_contains"),
                        control_type=raw_step.get("control_type"),
                        timeout_s=float(raw_step.get("timeout_s", 3.0)),
                    )
                    completed.append({"index": len(completed), "op": op, "ok": True, **wres})
                    continue
                elif op == "wait_pixel_settle":
                    monitors_w = enumerate_monitors()
                    _, fg_rect_w = get_foreground_window_info()
                    mon_w = resolve_monitor(
                        monitors_w, step_mon, fg_rect=fg_rect_w, cursor_pos=get_cursor_pos()
                    )
                    sres = get_stream_watcher().wait_for_pixel_settle(
                        mon_w,
                        timeout_s=float(raw_step.get("timeout_s", 2.0)),
                        stable_ms=int(raw_step.get("stable_ms", 120)),
                        diff_threshold=float(raw_step.get("diff_threshold", 2.5)),
                    )
                    completed.append({"index": len(completed), "op": op, "ok": True, **sres})
                    continue
                elif op == "assert_window":
                    target_assert = str(raw_step.get("window_title") or step_win or "")
                    if not target_assert:
                        raise InvalidParamComboError(
                            f"Batch step {idx} ('assert_window') requires expected_window"
                        )
                    fg_now = get_foreground_window_title()
                    verify_expected_window(target_assert, fg_now, required=True)
                    check_window_denylist(fg_now)
                    completed.append(
                        {
                            "index": len(completed),
                            "op": op,
                            "ok": True,
                            "foreground_window_title": fg_now,
                        }
                    )
                    continue
                elif op == "if_uia_exists":
                    if depth >= 1:
                        raise InvalidParamComboError(
                            "Nested if_uia_exists beyond depth 1 is not allowed"
                        )
                    chk = _check_uia_exists(
                        monitor=step_mon,
                        window_title=raw_step.get("window_title"),
                        name_contains=raw_step.get("name_contains"),
                        control_type=raw_step.get("control_type"),
                    )
                    branch_name = "then" if chk["exists"] else "else"
                    branch_steps = raw_step.get("then_steps" if chk["exists"] else "else_steps")
                    completed.append(
                        {
                            "index": len(completed),
                            "op": op,
                            "ok": True,
                            "exists": chk["exists"],
                            "branch": branch_name,
                        }
                    )
                    if isinstance(branch_steps, list) and branch_steps:
                        if len(completed) + len(branch_steps) > BATCH_MAX_STEPS:
                            raise InvalidParamComboError(
                                f"Branch exceeds max {BATCH_MAX_STEPS} total batch operations"
                            )
                        err_payload = _run_step_list(branch_steps, depth=depth + 1)
                        if err_payload is not None:
                            return err_payload
                    continue
                elif op == "sleep":
                    sec_s = min(max(float(raw_step.get("seconds", 0.2)), 0.0), MAX_WAIT_SECONDS)
                    abortable_sleep(sec_s)
                    completed.append(
                        {"index": len(completed), "op": op, "ok": True, "slept_s": sec_s}
                    )
                    continue
                else:
                    raise InvalidParamComboError(
                        f"Unsupported desktop batch op '{op}' at step {idx}"
                    )

                sub_data = (
                    json.loads(sub_items[0].text) if isinstance(sub_items[0], TextContent) else {}
                )
                if not sub_data.get("ok"):
                    return {
                        "ok": False,
                        "code": sub_data.get("code", "BATCH_STEP_FAILED"),
                        "error": sub_data.get("error", f"Step {idx} ({op}) failed"),
                        "failed_step_index": idx,
                        "failed_op": op,
                        "completed_steps": completed,
                        "partial_executed": len(completed) > 0,
                    }
                completed.append(
                    {
                        "index": len(completed),
                        "op": op,
                        "ok": True,
                        "target_window": sub_data.get("target_window_title")
                        or sub_data.get("title")
                        or sub_data.get("foreground_window_title", ""),
                    }
                )
                if raw_step.get("wait_after_s"):
                    abortable_sleep(
                        min(max(float(raw_step["wait_after_s"]), 0.0), MAX_WAIT_SECONDS)
                    )
            return None

        batch_err = _run_step_list(steps, depth=0)
        if batch_err is not None:
            return [TextContent(type="text", text=json.dumps(batch_err))]

        res_out: dict[str, Any] = {
            "ok": True,
            "speed": speed,
            "step_count": len(completed),
            "steps": completed,
            "foreground_window_title": get_foreground_window_title(),
        }
        _AUDIT.log(
            session_id=_SESSION.session_id,
            tool="arisu_cu_batch_actions",
            status="ok",
            monitor=last_monitor,
            target_window=res_out["foreground_window_title"],
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            args={"step_count": len(completed), "verify_mode": verify_mode, "speed": speed},
        )
        return _append_inline_verification(
            res_out,
            monitor=last_monitor,
            wait_after_s=wait_after_s,
            verify_mode=verify_mode,
            default_wait_s=UIA_VERIFY_WAIT_DEFAULT_S,
            before_rgb=before_rgb,
        )
    except ArisuError as exc:
        _notify_hud_error(exc.code)
        _AUDIT.log(
            session_id=_SESSION.session_id,
            tool="arisu_cu_batch_actions",
            status="blocked",
            monitor=monitor,
            code=exc.code,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            args={"completed_count": len(completed)},
        )
        return [
            TextContent(
                type="text",
                text=json.dumps(
                    {
                        "ok": False,
                        "code": exc.code,
                        "error": exc.message,
                        "failed_step_index": len(completed),
                        "completed_steps": completed,
                        "partial_executed": len(completed) > 0,
                    }
                ),
            )
        ]
    except Exception as exc:
        _notify_hud_error("BATCH_ERROR")
        return _err_contents("BATCH_ERROR", str(exc))
    finally:
        _KEYBOARD_TAKEOVER.set_armed(False)


@mcp.tool(
    name="arisu_cu_wait_and_verify",
    description="Wait and capture a verification screenshot or zoomed region.",
    structured_output=False,
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
def arisu_cu_wait_and_verify(
    seconds: Annotated[float, Field(description="Wait seconds (0.1..5.0)")] = DEFAULT_WAIT_SECONDS,
    monitor: Annotated[
        str, Field(description="Monitor: 'active', 'primary', 'secondary', '1'/'2'")
    ] = "active",
    mode: Annotated[
        Literal["clean", "grid", "som"],
        Field(description="Overlay mode: 'clean', 'grid', or 'som'"),
    ] = "grid",
    fmt: Annotated[Literal["webp", "jpeg"], Field(description="Format: 'webp' or 'jpeg'")] = "webp",
    region: Annotated[
        list[int] | None,
        Field(description="Optional zoom box [x1, y1, x2, y2] in 0..1000"),
    ] = None,
) -> list[TextContent | ImageContent]:
    try:
        get_hud_client().send_event(
            "state", state="searching", text="Memverifikasi tampilan…", mood="smile"
        )
        clamped = min(max(float(seconds), 0.1), MAX_WAIT_SECONDS)
        abortable_sleep(clamped)
        return _capture_payload(monitor=monitor, mode=mode, fmt=fmt, region=region)
    except ArisuError as exc:
        _notify_hud_error(exc.code)
        return [TextContent(type="text", text=_err_json(exc.code, exc.message))]
    except Exception as exc:
        _notify_hud_error("WAIT_VERIFY_ERROR")
        return [TextContent(type="text", text=_err_json("WAIT_VERIFY_ERROR", str(exc)))]


@mcp.tool(
    name="arisu_cu_session_control",
    description="Control Arisu session lifecycle (start, pause, resume, handoff, extend, stop).",
    structured_output=False,
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
def arisu_cu_session_control(
    action: Annotated[
        Literal["start", "pause", "resume", "stop", "handoff", "extend"],
        Field(description="Session lifecycle command"),
    ],
    task_label: Annotated[str | None, Field(description="Task label or hand-off prompt")] = None,
) -> str:
    hud = get_hud_client()
    extra_fields: dict[str, Any] = {}
    if action == "start":
        reset_abort()
        set_paused(False)
        clear_capture_cache()
        clear_uia_diff_cache()
        _BREAKER.reset()
        _PROBE.reset()
        _SESSION.session_id = f"sess_{uuid.uuid4().hex[:8]}"
        _SESSION.active = True
        _SESSION.task_label = (task_label or "").strip()[:80]
        _SESSION.mutation_count = 0
        _CORNER_FAILSAFE.start()
        _DOUBLE_ESC.start()
        _KEYBOARD_TAKEOVER.start()
        try:
            mons = enumerate_monitors()
            if mons:
                get_stream_watcher().start(resolve_monitor(mons, "active"))
        except Exception:
            pass
        hud.ensure_hud_running()
        hud.send_event(
            "session_start",
            session_id=_SESSION.session_id,
            task_label=_SESSION.task_label or "Siap bantu!",
            mood="wink",
        )
    elif action == "extend":
        new_cap = _BREAKER.extend_cap(50)
        extra_fields["max_actions"] = new_cap
        hud.send_event(
            "state",
            state="working",
            text=f"Batas aksi ditambah -> {new_cap}~",
            mood="smile",
        )
    elif action == "pause":
        set_paused(True)
        hud.send_event("session_pause", paused=True)
    elif action == "resume":
        reset_abort()
        set_paused(False)
        hud.send_event("session_pause", paused=False)
    elif action == "handoff":
        instruction = (task_label or "").strip()[
            :80
        ] or "Selesaikan login/verifikasi manual, lalu klik LANJUT di HUD"
        hud_status = hud.ensure_hud_running()
        if not hud_status.get("running"):
            return _err_json(
                "HUD_NOT_RUNNING",
                "Arisu HUD is offline; cannot prompt interactive Co-Pilot hand-off",
            )
        req = hud.request_handoff(instruction)
        hid = str(req.get("handoff_id") or "")
        if not req.get("ok") or not hid:
            return _err_json("HUD_WS_ERROR", "Failed to register Co-Pilot hand-off on HUD")
        deadline = time.monotonic() + 180.0
        try:
            while time.monotonic() < deadline:
                abortable_sleep(0.25)
                st_res = hud.get_handoff_status(hid)
                st = str(st_res.get("status") or "")
                if st == "resumed":
                    clear_capture_cache()
                    _BREAKER.reset()
                    _AUDIT.log(
                        session_id=_SESSION.session_id,
                        tool="arisu_cu_session_control",
                        status="ok",
                        args={"action": "handoff", "status": "resumed"},
                    )
                    return json.dumps(
                        {
                            "ok": True,
                            "action": "handoff",
                            "status": "resumed",
                            "session_id": _SESSION.session_id,
                            "active": _SESSION.active,
                            "hud": hud.get_hud_status(),
                            "notice": (
                                "User finished manual step; capture the screen before "
                                "taking the next action."
                            ),
                        }
                    )
                if st == "cancelled":
                    raise HandoffCancelledError()
            raise HandoffTimeoutError(180.0)
        except ArisuError as exc:
            _notify_hud_error(exc.code)
            return _err_json(exc.code, exc.message)
    elif action == "stop":
        trigger_abort("Stopped via arisu_cu_session_control")
        _CORNER_FAILSAFE.stop()
        _DOUBLE_ESC.stop()
        _KEYBOARD_TAKEOVER.stop()
        get_stream_watcher().stop()
        clear_capture_cache()
        _SESSION.active = False
        set_paused(False)
        hud.send_event("session_stop", session_id=_SESSION.session_id)
    else:
        return _err_json("INVALID_SESSION_ACTION", f"Unsupported action '{action}'")

    _AUDIT.log(
        session_id=_SESSION.session_id,
        tool="arisu_cu_session_control",
        status="ok",
        args={"action": action, "task_label": _SESSION.task_label},
    )
    return json.dumps(
        {
            "ok": True,
            "action": action,
            "session_id": _SESSION.session_id,
            "active": _SESSION.active,
            "task_label": _SESSION.task_label,
            "paused": PAUSED_EVENT.is_set(),
            "aborted": ABORT_EVENT.is_set(),
            "mutation_count": _SESSION.mutation_count,
            "hud": hud.get_hud_status(),
            **extra_fields,
        }
    )


def main() -> None:
    enable_per_monitor_dpi_v2()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
