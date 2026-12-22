"""Live E2E benchmark for Arisu Computer Use 2.0 on Windows 11 desktop.

Measures real empirical latency for:
- Session start (HUD + ScreenStreamWatcher + DoubleEscInterruptMonitor)
- Full-screen capture baseline (WebP bytes)
- Fast reactive batch (`speed="fast"`, `assert_window`, `wait_pixel_settle`, `verify_mode="delta"`)
- Delta ROI crop vs full-screen payload reduction
"""

from __future__ import annotations

import json
import time

from arisu_cua import server


def main() -> None:
    report: dict = {"ok": False}
    t_total = time.perf_counter()

    try:
        # 1. Start Arisu 2.0 session (HUD + StreamWatcher + Double-Esc Interrupt)
        t0 = time.perf_counter()
        start_res = json.loads(
            server.arisu_cu_session_control(
                action="start",
                task_label="Arisu 2.0 Live E2E Benchmark",
            )
        )
        t_start_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        report["session_start"] = {"ok": start_res.get("ok"), "ms": t_start_ms}

        # 2. Launch Notepad cleanly via allowlisted launcher
        t1 = time.perf_counter()
        launch_items = server.arisu_cu_window_action(
            action="launch",
            title_or_hwnd="notepad",
            verify_mode="none",
        )
        launch_res = json.loads(launch_items[0].text)
        t_launch_ms = round((time.perf_counter() - t1) * 1000.0, 1)
        report["launch_notepad"] = {
            "ok": launch_res.get("ok"),
            "title": launch_res.get("title"),
            "ms": t_launch_ms,
        }
        if not launch_res.get("ok"):
            print(json.dumps(report, indent=2))
            return

        # 3. Baseline full-screen capture (also primes the before-action cache for delta ROI)
        t2 = time.perf_counter()
        cap_items = server.arisu_cu_capture_screen(monitor="active", mode="grid", fmt="webp")
        cap_meta = json.loads(cap_items[0].text)
        t_cap_ms = round((time.perf_counter() - t2) * 1000.0, 1)
        full_bytes = int(cap_meta.get("raw_bytes", 0))
        report["baseline_full_capture"] = {
            "ms": t_cap_ms,
            "raw_bytes": full_bytes,
            "size": [cap_meta.get("width"), cap_meta.get("height")],
        }

        # 4. Run Arisu 2.0 Fast Reactive Batch with wait_pixel_settle + verify_mode="delta"
        demo_text = (
            "=== ARISU COMPUTER USE 2.0 — LIVE E2E BENCHMARK ===\n"
            "Mode: Antigravity-Native + Local High-Speed Core (Zero Cloud Video Cost)\n"
            "Features Active: StreamWatcher | Smart Pixel-Settle | Auto-ROI Delta | "
            "Two-Stage Safety Probe | Double-Esc Interrupt\n"
            "@cherubin7th: Local open-source computer use — no giant AI required!"
        )
        t3 = time.perf_counter()
        batch_items = server.arisu_cu_batch_actions(
            steps=[
                {"op": "assert_window", "expected_window": "Notepad"},
                {"op": "wait_pixel_settle", "timeout_s": 1.0, "stable_ms": 80},
                {"op": "type", "text": demo_text, "typing_mode": "paste", "press_enter": True},
                {"op": "wait_pixel_settle", "timeout_s": 1.0, "stable_ms": 80},
            ],
            expected_window="Notepad",
            speed="fast",
            verify_mode="delta",
        )
        t_batch_ms = round((time.perf_counter() - t3) * 1000.0, 1)
        batch_meta = json.loads(batch_items[0].text)
        inline = batch_meta.get("inline_verify", {})
        delta_roi = inline.get("delta_roi", {})
        delta_bytes = int(inline.get("raw_bytes", 0))

        bytes_saved_pct = (
            round((1.0 - (delta_bytes / float(full_bytes))) * 100.0, 1)
            if full_bytes > 0 and delta_bytes > 0
            else 0.0
        )

        report["reactive_fast_batch"] = {
            "ok": batch_meta.get("ok"),
            "speed": batch_meta.get("speed"),
            "step_count": batch_meta.get("step_count"),
            "total_batch_ms": t_batch_ms,
            "steps_summary": [
                {
                    "op": s.get("op"),
                    "ok": s.get("ok"),
                    "elapsed_ms": s.get("elapsed_ms"),
                    "settled": s.get("settled"),
                }
                for s in batch_meta.get("steps", [])
            ],
            "delta_verify": {
                "raw_bytes": delta_bytes,
                "bytes_saved_vs_full_pct": bytes_saved_pct,
                "size": [inline.get("width"), inline.get("height")],
                "delta_roi": delta_roi,
            },
        }
        report["ok"] = bool(batch_meta.get("ok"))
    finally:
        # 5. Always stop session cleanly so HUD closes
        stop_res = json.loads(server.arisu_cu_session_control(action="stop"))
        report["session_stop"] = {"ok": stop_res.get("ok"), "aborted": stop_res.get("aborted")}
        report["total_e2e_ms"] = round((time.perf_counter() - t_total) * 1000.0, 1)

    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
