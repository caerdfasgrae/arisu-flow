"""Unit tests for Arisu 2.0 Phase 2.1: StreamWatcher, Pixel-Settle & Auto-ROI Delta."""

from __future__ import annotations

from PIL import Image, ImageDraw

from arisu_cua.display.monitors import MonitorInfo
from arisu_cua.display.stream_watcher import (
    ScreenStreamWatcher,
    compute_delta_roi,
    compute_frame_diff,
)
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


def _solid_rgb(color: tuple[int, int, int], size: tuple[int, int] = (640, 360)) -> Image.Image:
    return Image.new("RGB", size, color)


def test_compute_delta_roi_localized_change_uses_crop() -> None:
    before = _solid_rgb((20, 20, 30))
    after = before.copy()
    draw = ImageDraw.Draw(after)
    draw.rectangle([400, 120, 480, 170], fill=(240, 240, 255))

    res = compute_delta_roi(before, after)
    assert res["has_change"] is True
    assert res["use_crop"] is True
    assert res["diff_bbox_norm"] is not None
    x1, y1, x2, y2 = res["diff_bbox_norm"]
    assert 0 <= x1 < x2 <= 1000
    assert 0 <= y1 < y2 <= 1000
    assert res["changed_area_ratio"] <= 0.45


def test_compute_delta_roi_fullscreen_change_falls_back_to_full() -> None:
    before = _solid_rgb((10, 10, 10))
    after = _solid_rgb((230, 230, 230))

    res = compute_delta_roi(before, after)
    assert res["has_change"] is True
    assert res["use_crop"] is False
    assert res["changed_area_ratio"] > 0.45


def test_compute_delta_roi_identical_frames_reports_no_change() -> None:
    before = _solid_rgb((40, 50, 60))
    after = before.copy()

    res = compute_delta_roi(before, after)
    assert res["has_change"] is False
    assert res["use_crop"] is False
    assert res["diff_bbox_norm"] is None


def test_stream_watcher_ring_buffer_and_pixel_settle() -> None:
    reset_abort()
    set_paused(False)
    mon = _dummy_mon()

    # Sequence: 2 changing frames (animation), then identical settled frames
    f0 = _solid_rgb((20, 20, 20))
    f1 = _solid_rgb((20, 20, 20))
    ImageDraw.Draw(f1).rectangle([50, 50, 180, 120], fill=(200, 200, 200))
    f2 = _solid_rgb((20, 20, 20))
    ImageDraw.Draw(f2).rectangle([120, 50, 260, 120], fill=(240, 240, 240))
    frames = [f0, f1, f2, f2, f2, f2, f2, f2]
    idx = {"i": 0}

    def _grab(_m: MonitorInfo) -> Image.Image:
        i = min(idx["i"], len(frames) - 1)
        idx["i"] += 1
        return frames[i]

    watcher = ScreenStreamWatcher(ring_size=8, poll_interval_s=0.02, frame_grabber=_grab)
    s1 = watcher.sample_once(mon)
    s2 = watcher.sample_once(mon)
    assert s1.mean_diff == 0.0
    assert s2.mean_diff > 0.0
    assert s2.diff_bbox_norm is not None

    # Reset sequence for wait_for_pixel_settle
    idx["i"] = 0
    res = watcher.wait_for_pixel_settle(
        mon,
        timeout_s=1.5,
        stable_ms=60,
        diff_threshold=2.0,
        poll_s=0.02,
        min_wait_s=0.0,
    )
    assert res["settled"] is True
    assert res["samples"] >= 4
    assert res["changed_bbox_norm"] is not None
    assert res["elapsed_ms"] < 1200.0


def test_compute_frame_diff_handles_mismatched_sizes() -> None:
    a = Image.new("L", (160, 90), 10)
    b = Image.new("L", (320, 180), 10)
    res = compute_frame_diff(a, b)
    assert res["has_change"] is False
    assert res["mean_diff"] == 0.0
