"""Deterministic empirical benchmark suite for Arisu Computer Use 2.1.

Measures:
1. Payload & estimated token cost: Full WebP grid vs Delta ROI crop vs UIA full vs UIA diff.
2. Pointer execution throughput: speed="natural" vs speed="fast" (effective actions/sec).
3. Local frame-diff latency (`compute_delta_roi` on 1080p frames).
4. Zero-LLM deterministic planner latency (`plan_deterministic`).
"""

from __future__ import annotations

import json
import time
from io import BytesIO
from types import SimpleNamespace

from PIL import Image, ImageDraw

from arisu_cua.display.stream_watcher import compute_delta_roi
from arisu_cua.input import win32_input
from arisu_cua.local_agent import plan_deterministic
from arisu_cua.perception.uia_diff import compute_uia_diff
from arisu_cua.safety.killswitch import reset_abort, set_paused


def _encode_webp_bytes(img: Image.Image, quality: int = 72) -> int:
    buf = BytesIO()
    img.save(buf, format="WEBP", quality=quality)
    return len(buf.getvalue())


def bench_payload_efficiency() -> dict:
    # 1. Synthetic realistic desktop 1024x576 frame with small dialog change
    full = Image.new("RGB", (1024, 576), (24, 28, 38))
    draw = ImageDraw.Draw(full)
    for row in range(0, 576, 36):
        draw.rectangle([16, row + 4, 1008, row + 28], fill=(34, 40, 54), outline=(58, 68, 90))
    after = full.copy()
    ImageDraw.Draw(after).rectangle(
        [680, 210, 860, 280], fill=(70, 140, 240), outline=(240, 248, 255)
    )

    t0 = time.perf_counter()
    delta = compute_delta_roi(full, after)
    diff_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    full_webp = _encode_webp_bytes(full)
    x1, y1, x2, y2 = delta["diff_bbox_norm"]
    crop_box = (
        round(x1 * 1024 / 1000),
        round(y1 * 576 / 1000),
        round(x2 * 1024 / 1000),
        round(y2 * 576 / 1000),
    )
    delta_webp = _encode_webp_bytes(after.crop(crop_box))
    img_savings_pct = round((1.0 - delta_webp / float(full_webp)) * 100.0, 1)

    # 2. UIA full (30 controls) vs UIA diff (1 control added)
    uia_base = [
        {
            "id": i,
            "name": f"Control Item {i}",
            "type": "ButtonControl",
            "center_norm": [60 + (i % 10) * 80, 120 + (i // 10) * 60],
            "is_password": False,
        }
        for i in range(1, 31)
    ]
    uia_next = [
        *uia_base,
        {
            "id": 31,
            "name": "Confirm Save",
            "type": "ButtonControl",
            "center_norm": [500, 480],
            "is_password": False,
        },
    ]
    t1 = time.perf_counter()
    uia_diff = compute_uia_diff(uia_base, uia_next)
    uia_diff_ms = round((time.perf_counter() - t1) * 1000.0, 3)

    return {
        "full_grid_webp_bytes": full_webp,
        "delta_roi_webp_bytes": delta_webp,
        "delta_roi_bytes_saved_pct": img_savings_pct,
        "frame_diff_latency_ms": diff_ms,
        "uia_full_chars": uia_diff["full_chars"],
        "uia_diff_chars": uia_diff["diff_chars"],
        "uia_diff_token_savings_pct": uia_diff["token_savings_est_pct"],
        "uia_diff_latency_ms": uia_diff_ms,
    }


def bench_pointer_speed_tiers() -> dict:
    reset_abort()
    set_paused(False)
    orig_cursor = win32_input.get_cursor_pos
    orig_send = win32_input._send_inputs
    orig_sleep = win32_input.abortable_sleep
    simulated_ms = {"total": 0.0}

    def _fake_sleep(sec: float) -> None:
        simulated_ms["total"] += sec * 1000.0

    win32_input.get_cursor_pos = lambda: (0, 0)
    win32_input._send_inputs = lambda _items: None
    win32_input.abortable_sleep = _fake_sleep
    vrect = SimpleNamespace(left=0, top=0, width=1600, height=900)
    try:
        n_clicks = 10
        simulated_ms["total"] = 0.0
        for _ in range(n_clicks):
            win32_input.execute_mouse_action("click", 1200, 600, v_rect=vrect, speed="natural")
        natural_ms_per_click = round(simulated_ms["total"] / n_clicks, 1)

        simulated_ms["total"] = 0.0
        for _ in range(n_clicks):
            win32_input.execute_mouse_action("click", 1200, 600, v_rect=vrect, speed="fast")
        fast_ms_per_click = round(simulated_ms["total"] / n_clicks, 1)
    finally:
        win32_input.get_cursor_pos = orig_cursor
        win32_input._send_inputs = orig_send
        win32_input.abortable_sleep = orig_sleep

    speedup = round(natural_ms_per_click / max(fast_ms_per_click, 0.1), 1)
    fast_cpm = round(60_000.0 / max(fast_ms_per_click, 0.1))
    return {
        "natural_ms_per_click": natural_ms_per_click,
        "fast_ms_per_click": fast_ms_per_click,
        "fast_vs_natural_speedup_x": speedup,
        "fast_theoretical_clicks_per_min": fast_cpm,
    }


def bench_zero_llm_planner() -> dict:
    prompts = [
        "buka notepad lalu ketik Halo Arisu 2.1",
        "klik Save di Notepad",
        "scroll bawah di Chrome",
        "fokus Visual Studio Code",
    ]
    t0 = time.perf_counter()
    iters = 200
    for _ in range(iters):
        for p in prompts:
            plan_deterministic(p)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    avg_us = round((elapsed_ms * 1000.0) / (iters * len(prompts)), 1)
    return {
        "samples": iters * len(prompts),
        "avg_plan_latency_us": avg_us,
    }


def main() -> None:
    results = {
        "payload_efficiency": bench_payload_efficiency(),
        "pointer_speed_tiers": bench_pointer_speed_tiers(),
        "zero_llm_planner": bench_zero_llm_planner(),
    }
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
