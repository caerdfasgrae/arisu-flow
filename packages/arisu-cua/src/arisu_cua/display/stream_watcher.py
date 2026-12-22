"""Continuous local perception ring-buffer, pixel-settle detection, and auto-ROI delta capture."""

from __future__ import annotations

import contextlib
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageChops, ImageStat

from arisu_cua.config import (
    DELTA_MAX_AREA_RATIO,
    DELTA_PAD_NORM,
    DELTA_PIXEL_THRESHOLD,
    PIXEL_SETTLE_DIFF_THRESHOLD,
    PIXEL_SETTLE_STABLE_MS,
    PIXEL_SETTLE_TIMEOUT_S,
    STREAM_POLL_INTERVAL_S,
    STREAM_RING_BUFFER_SIZE,
    STREAM_THUMB_WIDTH,
)
from arisu_cua.display.capture import _grab_mss_rgb
from arisu_cua.display.monitors import MonitorInfo
from arisu_cua.safety.killswitch import abortable_sleep, check_ready


def _to_diff_thumb(rgb: Image.Image, target_w: int = STREAM_THUMB_WIDTH) -> Image.Image:
    """Convert RGB frame into a compact grayscale thumbnail for sub-millisecond diffing."""
    gray = rgb.convert("L")
    w, h = gray.size
    if w > target_w and w > 0 and h > 0:
        target_h = max(1, round(h * (target_w / float(w))))
        gray = gray.resize((target_w, target_h), Image.Resampling.BILINEAR)
    return gray


def compute_frame_diff(
    prev_thumb: Image.Image,
    curr_thumb: Image.Image,
    *,
    pixel_threshold: int = DELTA_PIXEL_THRESHOLD,
    pad_norm: int = DELTA_PAD_NORM,
    min_box_w_norm: int = 180,
    min_box_h_norm: int = 140,
) -> dict[str, Any]:
    """Compute mean abs diff and normalized 0..1000 changed bounding box between two thumbnails."""
    if prev_thumb.size != curr_thumb.size:
        curr_thumb = curr_thumb.resize(prev_thumb.size, Image.Resampling.BILINEAR)

    diff_img = ImageChops.difference(prev_thumb, curr_thumb)
    mean_diff = float(ImageStat.Stat(diff_img).mean[0])

    mask = diff_img.point(lambda p: 255 if p >= pixel_threshold else 0)
    bbox = mask.getbbox()
    if bbox is None:
        return {
            "has_change": False,
            "mean_diff": round(mean_diff, 2),
            "changed_area_ratio": 0.0,
            "diff_bbox_norm": None,
        }

    w, h = prev_thumb.size
    x1, y1, x2, y2 = bbox
    nx1 = max(0, round((x1 / float(w)) * 1000) - pad_norm)
    ny1 = max(0, round((y1 / float(h)) * 1000) - pad_norm)
    nx2 = min(1000, round((x2 / float(w)) * 1000) + pad_norm)
    ny2 = min(1000, round((y2 / float(h)) * 1000) + pad_norm)

    # Expand very small changed boxes around their center so surrounding UI context is readable.
    if (nx2 - nx1) < min_box_w_norm:
        cx = (nx1 + nx2) // 2
        half_w = min_box_w_norm // 2
        nx1 = max(0, min(1000 - min_box_w_norm, cx - half_w))
        nx2 = min(1000, nx1 + min_box_w_norm)
    if (ny2 - ny1) < min_box_h_norm:
        cy = (ny1 + ny2) // 2
        half_h = min_box_h_norm // 2
        ny1 = max(0, min(1000 - min_box_h_norm, cy - half_h))
        ny2 = min(1000, ny1 + min_box_h_norm)

    area_ratio = ((nx2 - nx1) * (ny2 - ny1)) / 1_000_000.0
    return {
        "has_change": True,
        "mean_diff": round(mean_diff, 2),
        "changed_area_ratio": round(area_ratio, 4),
        "diff_bbox_norm": [int(nx1), int(ny1), int(nx2), int(ny2)],
    }


def compute_delta_roi(
    before_rgb: Image.Image,
    after_rgb: Image.Image,
    *,
    pixel_threshold: int = DELTA_PIXEL_THRESHOLD,
    pad_norm: int = DELTA_PAD_NORM,
    max_area_ratio: float = DELTA_MAX_AREA_RATIO,
) -> dict[str, Any]:
    """Compare full RGB before/after frames and decide whether to send a localized ROI crop."""
    prev_t = _to_diff_thumb(before_rgb)
    curr_t = _to_diff_thumb(after_rgb)
    diff = compute_frame_diff(
        prev_t,
        curr_t,
        pixel_threshold=pixel_threshold,
        pad_norm=pad_norm,
    )
    use_crop = bool(diff["has_change"] and diff["changed_area_ratio"] <= max_area_ratio)
    return {
        **diff,
        "use_crop": use_crop,
    }


@dataclass(frozen=True)
class FrameSample:
    ts: float
    monitor_index: int
    thumb: Image.Image
    mean_diff: float
    diff_bbox_norm: list[int] | None


def _default_grab_monitor_rgb(mon: MonitorInfo) -> Image.Image:
    return _grab_mss_rgb(
        {
            "left": mon.left,
            "top": mon.top,
            "width": mon.width,
            "height": mon.height,
        }
    )


class ScreenStreamWatcher:
    """Low-CPU background ring-buffer watcher with smart pixel-settle detection."""

    def __init__(
        self,
        *,
        ring_size: int = STREAM_RING_BUFFER_SIZE,
        poll_interval_s: float = STREAM_POLL_INTERVAL_S,
        frame_grabber: Callable[[MonitorInfo], Image.Image] | None = None,
    ) -> None:
        self._ring_size = max(int(ring_size), 4)
        self._poll_interval_s = max(float(poll_interval_s), 0.02)
        self._frame_grabber = frame_grabber or _default_grab_monitor_rgb
        self._lock = threading.Lock()
        self._samples: dict[int, deque[FrameSample]] = {}
        self._active_monitor: MonitorInfo | None = None
        self._stop_ev = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def sample_once(self, mon: MonitorInfo, now: float | None = None) -> FrameSample:
        """Grab one frame for `mon`, diff against the last buffered thumbnail, and store it."""
        ts = time.monotonic() if now is None else float(now)
        rgb = self._frame_grabber(mon)
        thumb = _to_diff_thumb(rgb)
        with self._lock:
            buf = self._samples.setdefault(mon.index, deque(maxlen=self._ring_size))
            if buf:
                diff = compute_frame_diff(buf[-1].thumb, thumb)
                mean_diff = float(diff["mean_diff"])
                bbox = diff["diff_bbox_norm"]
            else:
                mean_diff = 0.0
                bbox = None
            sample = FrameSample(
                ts=ts,
                monitor_index=mon.index,
                thumb=thumb,
                mean_diff=mean_diff,
                diff_bbox_norm=bbox,
            )
            buf.append(sample)
        return sample

    def get_latest(self, monitor_index: int) -> FrameSample | None:
        with self._lock:
            buf = self._samples.get(monitor_index)
            return buf[-1] if buf else None

    def get_stats(self, monitor_index: int | None = None) -> dict[str, Any]:
        with self._lock:
            if monitor_index is not None:
                buf = self._samples.get(monitor_index)
                latest = buf[-1] if buf else None
                return {
                    "running": self.is_running,
                    "monitor": monitor_index,
                    "buffered_frames": len(buf) if buf else 0,
                    "last_diff": latest.mean_diff if latest else 0.0,
                    "last_bbox_norm": latest.diff_bbox_norm if latest else None,
                }
            return {
                "running": self.is_running,
                "monitors": {idx: len(buf) for idx, buf in self._samples.items()},
            }

    def clear(self) -> None:
        with self._lock:
            self._samples.clear()

    def start(self, mon: MonitorInfo) -> None:
        """Start background polling for `mon` (updates target monitor if already running)."""
        self._active_monitor = mon
        if self.is_running:
            return
        self._stop_ev.clear()

        def _loop() -> None:
            while not self._stop_ev.is_set():
                target = self._active_monitor
                if target is not None:
                    with contextlib.suppress(Exception):
                        self.sample_once(target)
                self._stop_ev.wait(timeout=self._poll_interval_s)

        self._thread = threading.Thread(target=_loop, daemon=True, name="arisu-stream-watcher")
        self._thread.start()

    def stop(self) -> None:
        self._stop_ev.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        self._active_monitor = None

    def wait_for_pixel_settle(
        self,
        mon: MonitorInfo,
        *,
        timeout_s: float = PIXEL_SETTLE_TIMEOUT_S,
        stable_ms: int = PIXEL_SETTLE_STABLE_MS,
        diff_threshold: float = PIXEL_SETTLE_DIFF_THRESHOLD,
        poll_s: float = 0.05,
        min_wait_s: float = 0.04,
    ) -> dict[str, Any]:
        """Wait until screen pixels stabilize (mean_diff <= threshold for stable_ms)."""
        check_ready()
        clamped_timeout = min(max(float(timeout_s), 0.1), 5.0)
        stable_s = max(int(stable_ms), 40) / 1000.0
        interval_s = min(max(float(poll_s), 0.02), 0.25)

        t0 = time.monotonic()
        deadline = t0 + clamped_timeout
        if min_wait_s > 0:
            abortable_sleep(min(min_wait_s, clamped_timeout))

        prev_thumb = _to_diff_thumb(self._frame_grabber(mon))
        stable_since: float | None = None
        last_diff = 0.0
        merged_bbox: list[int] | None = None
        samples = 1

        while True:
            check_ready()
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                return {
                    "settled": False,
                    "elapsed_ms": round((now - t0) * 1000.0, 1),
                    "last_diff": round(last_diff, 2),
                    "changed_bbox_norm": merged_bbox,
                    "samples": samples,
                }

            abortable_sleep(min(interval_s, remaining))
            curr_thumb = _to_diff_thumb(self._frame_grabber(mon))
            samples += 1
            diff = compute_frame_diff(prev_thumb, curr_thumb)
            last_diff = float(diff["mean_diff"])
            prev_thumb = curr_thumb
            now = time.monotonic()

            if diff["diff_bbox_norm"] is not None:
                bx1, by1, bx2, by2 = diff["diff_bbox_norm"]
                if merged_bbox is None:
                    merged_bbox = [bx1, by1, bx2, by2]
                else:
                    merged_bbox = [
                        min(merged_bbox[0], bx1),
                        min(merged_bbox[1], by1),
                        max(merged_bbox[2], bx2),
                        max(merged_bbox[3], by2),
                    ]

            if last_diff <= diff_threshold:
                if stable_since is None:
                    stable_since = now
                elif (now - stable_since) >= stable_s:
                    return {
                        "settled": True,
                        "elapsed_ms": round((now - t0) * 1000.0, 1),
                        "last_diff": round(last_diff, 2),
                        "changed_bbox_norm": merged_bbox,
                        "samples": samples,
                    }
            else:
                stable_since = None


_WATCHER_SINGLETON: ScreenStreamWatcher | None = None


def get_stream_watcher() -> ScreenStreamWatcher:
    global _WATCHER_SINGLETON
    if _WATCHER_SINGLETON is None:
        _WATCHER_SINGLETON = ScreenStreamWatcher()
    return _WATCHER_SINGLETON
