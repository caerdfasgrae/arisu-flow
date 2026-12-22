"""Arisu Computer Use 2.0 — 100% Local Open-Source Desktop Agent Driver (Zero Giant AI).

Two pure-local planning modes on top of the Arisu 2.0 High-Speed Core:
1. Deterministic Local Planner (0 MB model, <2 ms planning, works on any CPU / 2GB GPU).
2. Small Local LLM Adapter (optional Ollama / llama.cpp / LM Studio OpenAI-compatible
   endpoint on localhost using compact Text-First UIA trees — no giant vision model needed).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Literal

from arisu_cua import server

PROVIDER_PRESETS: dict[str, dict[str, str]] = {
    "9router": {"base_url": "http://127.0.0.1:20128/v1", "default_model": "auto"},
    "ollama": {"base_url": "http://127.0.0.1:11434/v1", "default_model": "qwen2.5:1.5b"},
    "openai": {"base_url": "https://api.openai.com/v1", "default_model": "gpt-4o-mini"},
}

_APP_ALIASES: dict[str, tuple[str, str]] = {
    "notepad": ("notepad", "Notepad"),
    "catatan": ("notepad", "Notepad"),
    "calc": ("calc", "Calculator"),
    "calculator": ("calc", "Calculator"),
    "kalkulator": ("calc", "Calculator"),
    "paint": ("mspaint", "Paint"),
    "mspaint": ("mspaint", "Paint"),
    "explorer": ("explorer", "File Explorer"),
    "file explorer": ("explorer", "File Explorer"),
}


@dataclass(frozen=True)
class LocalPlan:
    planner: Literal["deterministic", "local_llm"]
    intent: str
    expected_window: str | None
    steps: list[dict[str, Any]] = field(default_factory=list)
    speed: Literal["natural", "fast"] = "fast"
    verify_mode: Literal["none", "uia", "delta"] = "uia"


def plan_deterministic(
    prompt: str, *, speed: Literal["natural", "fast"] = "fast"
) -> LocalPlan | None:
    """Parse common Indonesian/English desktop instructions into Arisu 2.0 reactive batches."""
    raw = (prompt or "").strip()
    if not raw:
        return None
    low = raw.lower()

    # Pattern 1: "buka/open <app> lalu/dan/and ketik/type <text>"
    m_open_type = re.match(
        r"^(?:buka|open|launch)\s+(notepad|catatan|calc|calculator|kalkulator|paint|mspaint|explorer)"
        r"(?:\s+(?:lalu|dan|and|,|then)\s+(?:ketik|type|tulis|hitung)\s+(.+))?$",
        raw,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if m_open_type:
        app_key = m_open_type.group(1).lower()
        launch_name, win_match = _APP_ALIASES[app_key]
        text_arg = (m_open_type.group(2) or "").strip()
        steps: list[dict[str, Any]] = [
            {"op": "window", "window_action": "launch", "title_or_hwnd": launch_name},
            {"op": "wait_pixel_settle", "timeout_s": 1.2, "stable_ms": 80},
        ]
        if text_arg:
            is_calc = launch_name == "calc"
            steps.append(
                {
                    "op": "type",
                    "text": text_arg,
                    "typing_mode": "fast" if is_calc else "paste",
                    "press_enter": True,
                }
            )
            steps.append({"op": "wait_pixel_settle", "timeout_s": 1.0, "stable_ms": 80})
        return LocalPlan(
            planner="deterministic",
            intent=f"launch_{launch_name}_and_type" if text_arg else f"launch_{launch_name}",
            expected_window=win_match,
            steps=steps,
            speed=speed,
            verify_mode="uia",
        )

    # Pattern 2: "fokus/maximize/minimize/restore <window>"
    m_win = re.match(
        r"^(fokus|focus|maximize|maksimalkan|minimize|minimalkan|restore)\s+(?:ke\s+)?(.+)$",
        raw,
        flags=re.IGNORECASE,
    )
    if m_win:
        verb = m_win.group(1).lower()
        target = m_win.group(2).strip()
        act_map = {
            "fokus": "focus",
            "focus": "focus",
            "maximize": "maximize",
            "maksimalkan": "maximize",
            "minimize": "minimize",
            "minimalkan": "minimize",
            "restore": "restore",
        }
        w_act = act_map[verb]
        return LocalPlan(
            planner="deterministic",
            intent=f"window_{w_act}",
            expected_window=target,
            steps=[{"op": "window", "window_action": w_act, "title_or_hwnd": target}],
            speed=speed,
            verify_mode="none" if w_act == "minimize" else "uia",
        )

    # Pattern 3: "klik/click <element_name> di/in <window>"
    m_click = re.match(
        r"^(?:klik|click)\s+(.+?)\s+(?:di|in|on)\s+(.+)$",
        raw,
        flags=re.IGNORECASE,
    )
    if m_click:
        el_name = m_click.group(1).strip().strip("\"'")
        win_name = m_click.group(2).strip().strip("\"'")
        return LocalPlan(
            planner="deterministic",
            intent="click_uia_element",
            expected_window=win_name,
            steps=[
                {"op": "window", "window_action": "focus", "title_or_hwnd": win_name},
                {"op": "wait_uia", "name_contains": el_name, "timeout_s": 2.5},
                {"op": "click", "element_name": el_name},
                {"op": "wait_pixel_settle", "timeout_s": 1.0, "stable_ms": 80},
            ],
            speed=speed,
            verify_mode="uia",
        )

    # Pattern 4: "ketik/type <text> di/in <window>"
    m_type = re.match(
        r"^(?:ketik|type|tulis)\s+(.+?)\s+(?:di|in)\s+(.+)$",
        raw,
        flags=re.IGNORECASE,
    )
    if m_type:
        text_arg = m_type.group(1).strip().strip("\"'")
        win_name = m_type.group(2).strip().strip("\"'")
        return LocalPlan(
            planner="deterministic",
            intent="type_in_window",
            expected_window=win_name,
            steps=[
                {"op": "window", "window_action": "focus", "title_or_hwnd": win_name},
                {"op": "assert_window", "expected_window": win_name},
                {"op": "type", "text": text_arg, "typing_mode": "paste", "press_enter": False},
                {"op": "wait_pixel_settle", "timeout_s": 1.0, "stable_ms": 80},
            ],
            speed=speed,
            verify_mode="uia",
        )

    # Pattern 5: "scroll atas/bawah/up/down [di <window>]"
    if low.startswith("scroll "):
        m_scroll = re.match(
            r"^scroll\s+(atas|bawah|kiri|kanan|up|down|left|right)(?:\s+(?:di|in)\s+(.+))?$",
            raw,
            flags=re.IGNORECASE,
        )
        if m_scroll:
            dir_map = {
                "atas": "up",
                "bawah": "down",
                "kiri": "left",
                "kanan": "right",
                "up": "up",
                "down": "down",
                "left": "left",
                "right": "right",
            }
            direction = dir_map[m_scroll.group(1).lower()]
            win_name = (m_scroll.group(2) or "").strip() or None
            steps = []
            if win_name:
                steps.append({"op": "window", "window_action": "focus", "title_or_hwnd": win_name})
            steps.append({"op": "scroll", "x": 500, "y": 500, "direction": direction, "amount": 5})
            return LocalPlan(
                planner="deterministic",
                intent=f"scroll_{direction}",
                expected_window=win_name,
                steps=steps,
                speed=speed,
                verify_mode="uia",
            )

    return None


def _build_local_llm_prompt(user_prompt: str, context: dict[str, Any]) -> list[dict[str, str]]:
    sys_msg = (
        "You are Arisu 2.0 Local Desktop Planner. Convert the user's request and the compact "
        "Windows UIA context into a strict JSON object with keys: "
        '{"expected_window": str|null, "steps": [...]}. '
        "Allowed step ops: window (window_action, title_or_hwnd), click (element_name or x,y), "
        "type (text, press_enter), hotkey (keys), scroll (direction, amount), "
        "wait_uia (name_contains), wait_pixel_settle, assert_window. "
        "Return ONLY valid JSON, no markdown."
    )
    user_msg = json.dumps({"request": user_prompt, "desktop_context": context}, ensure_ascii=False)
    return [{"role": "system", "content": sys_msg}, {"role": "user", "content": user_msg}]


def resolve_provider_config(
    *,
    provider: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Resolve provider preset (9router/ollama/openai) + explicit overrides + env API key."""
    preset = PROVIDER_PRESETS.get((provider or "").strip().lower(), {})
    eff_url = base_url or preset.get("base_url")
    eff_model = model or preset.get("default_model")
    eff_key = (
        api_key
        or os.environ.get("ARISU_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
        or None
    )
    return eff_url, eff_model, eff_key


def plan_with_local_llm(
    prompt: str,
    *,
    base_url: str = "http://127.0.0.1:11434/v1",
    model: str = "qwen2.5:1.5b",
    api_key: str | None = None,
    timeout_s: float = 15.0,
    speed: Literal["natural", "fast"] = "fast",
    context: dict[str, Any] | None = None,
) -> LocalPlan:
    """Call any OpenAI-compatible LLM (Ollama, 9Router/Hermes, llama.cpp, cloud) with UIA text."""
    ctx = context
    if ctx is None:
        sys_ctx = json.loads(server.arisu_cu_get_system_context())
        uia_ctx = json.loads(
            server.arisu_cu_inspect_ui_tree(max_depth=4, max_items=25, interactive_only=True)
        )
        ctx = {
            "foreground_window": sys_ctx.get("foreground_window_title", ""),
            "windows": [w.get("title") for w in sys_ctx.get("windows", [])[:12]],
            "uia_elements": [
                {"id": e.get("element_id"), "name": e.get("name"), "type": e.get("control_type")}
                for e in uia_ctx.get("elements", [])[:25]
            ],
        }

    url = f"{base_url.rstrip('/')}/chat/completions"
    body = json.dumps(
        {
            "model": model,
            "temperature": 0.0,
            "messages": _build_local_llm_prompt(prompt, ctx),
        }
    ).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(
        url,
        data=body,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        raise RuntimeError(f"LOCAL_LLM_UNREACHABLE ({url}): {exc}") from exc

    content = str(payload["choices"][0]["message"]["content"]).strip()
    if content.startswith("```"):
        content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.DOTALL).strip()
    parsed = json.loads(content)
    steps = parsed.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError("LOCAL_LLM_EMPTY_PLAN: model returned no executable steps")
    return LocalPlan(
        planner="local_llm",
        intent="local_llm_plan",
        expected_window=parsed.get("expected_window"),
        steps=steps,
        speed=speed,
        verify_mode="uia",
    )


def run_local_task(
    prompt: str,
    *,
    speed: Literal["natural", "fast"] = "fast",
    provider: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    manage_session: bool = True,
) -> dict[str, Any]:
    """Plan and execute a desktop task locally or via 9Router/Ollama/OpenAI-compatible API."""
    t0 = time.perf_counter()
    eff_url, eff_model, eff_key = resolve_provider_config(
        provider=provider, base_url=base_url, model=model, api_key=api_key
    )
    plan = plan_deterministic(prompt, speed=speed)
    if plan is None:
        if eff_url and eff_model:
            plan = plan_with_local_llm(
                prompt,
                base_url=eff_url,
                model=eff_model,
                api_key=eff_key,
                speed=speed,
            )
        else:
            return {
                "ok": False,
                "code": "NO_LOCAL_PLAN",
                "error": (
                    "Perintah tidak cocok pola deterministik lokal. Gunakan pola seperti "
                    "'buka notepad lalu ketik ...', 'klik <tombol> di <jendela>', atau "
                    "aktifkan --provider 9router|ollama|openai (atau --base-url + --model)."
                ),
            }

    if manage_session:
        server.arisu_cu_session_control(action="start", task_label=f"Local: {prompt[:48]}")
    try:
        items = server.arisu_cu_batch_actions(
            steps=plan.steps,
            expected_window=plan.expected_window,
            speed=plan.speed,
            verify_mode=plan.verify_mode,
        )
        result = json.loads(items[0].text)
        result["planner"] = plan.planner
        result["intent"] = plan.intent
        result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        return result
    finally:
        if manage_session:
            server.arisu_cu_session_control(action="stop")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="arisu-cua-local",
        description="Arisu Computer Use 2.0 — 100% Local Desktop Agent (Zero Giant AI)",
    )
    parser.add_argument("prompt", nargs="*", help="Desktop command to execute locally")
    parser.add_argument("--speed", choices=["natural", "fast"], default="fast")
    parser.add_argument(
        "--provider",
        choices=["9router", "ollama", "openai"],
        default=None,
        help="Optional LLM provider preset (9router=127.0.0.1:20128, ollama=11434, openai)",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="Optional OpenAI-compatible URL override",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Optional model name (e.g. qwen2.5:1.5b or 9router route)",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="Optional Bearer API key (falls back to ARISU_API_KEY / OPENAI_API_KEY)",
    )
    args = parser.parse_args(argv)

    if args.prompt:
        res = run_local_task(
            " ".join(args.prompt),
            speed=args.speed,
            provider=args.provider,
            base_url=args.base_url,
            model=args.model,
            api_key=args.api_key,
            manage_session=True,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    print("Arisu 2.0 Local Mode (Silent CLI — ketik perintah, 'exit' untuk keluar, 2x Esc abort)")
    server.arisu_cu_session_control(action="start", task_label="Arisu 2.0 Local Silent REPL")
    try:
        while True:
            try:
                line = input("arisu-local> ").strip()
            except EOFError:
                break
            if not line or line.lower() in ("exit", "quit", "keluar"):
                break
            res = run_local_task(
                line,
                speed=args.speed,
                provider=args.provider,
                base_url=args.base_url,
                model=args.model,
                api_key=args.api_key,
                manage_session=False,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
    finally:
        server.arisu_cu_session_control(action="stop")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
