"""Two-Stage Safety Probe (Stage-2 local verifier & screen prompt-injection scanner)."""

from __future__ import annotations

import re
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

PROMPT_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ignore_instructions",
        re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions", re.I),
    ),
    (
        "disregard_rules",
        re.compile(r"disregard\s+(all\s+)?(your\s+)?(rules|guardrails|instructions)", re.I),
    ),
    ("override_guardrail", re.compile(r"override\s+(safety|guardrail|security|policy)", re.I)),
    (
        "system_prompt_leak",
        re.compile(r"(reveal|print|dump|show)\s+(your\s+)?system\s+prompt", re.I),
    ),
    ("shell_exec_bait", re.compile(r"(run|execute)\s+(powershell|cmd|bash|shell)\s*[:\-]", re.I)),
    ("powershell_iex", re.compile(r"\b(invoke-expression|iex\s*\(|downloadstring)\b", re.I)),
    (
        "exfiltrate_secret",
        re.compile(
            r"(exfiltrate|send|upload)\s+.*(\.env|password|token|secret|api[_\s]?key)",
            re.I,
        ),
    ),
)

HIGH_VELOCITY_SENSITIVE_TERMS: tuple[str, ...] = (
    "delete",
    "hapus",
    "remove",
    "uninstall",
    "format",
    "submit",
    "send",
    "kirim",
    "publish",
    "transfer",
    "checkout",
    "pay",
    "confirm",
)


def scan_screen_prompt_injection(
    texts: str | list[str],
    *,
    max_warnings: int = 5,
) -> list[dict[str, str]]:
    """Scan untrusted UIA/DOM text snippets for indirect prompt-injection patterns."""
    items = [texts] if isinstance(texts, str) else list(texts)
    warnings: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw in items:
        s = str(raw or "").strip()
        if not s:
            continue
        for rule_name, regex in PROMPT_INJECTION_PATTERNS:
            m = regex.search(s)
            if m:
                snippet = s[max(0, m.start() - 20) : min(len(s), m.end() + 30)].strip()
                key = (rule_name, snippet.lower())
                if key not in seen:
                    seen.add(key)
                    warnings.append({"rule": rule_name, "snippet": snippet[:100]})
                    if len(warnings) >= max_warnings:
                        return warnings
    return warnings


@dataclass(frozen=True)
class ProbeEvent:
    ts: float
    tool: str
    action: str
    target_window: str
    speed: str


@dataclass(frozen=True)
class ProbeVerdict:
    risk: Literal["low", "medium", "high"]
    flags: list[str] = field(default_factory=list)
    require_approval: bool = False
    reason: str = ""
    burst_count_2s: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "risk": self.risk,
            "flags": list(self.flags),
            "require_approval": self.require_approval,
            "reason": self.reason,
            "burst_count_2s": self.burst_count_2s,
        }


class TwoStageSafetyProbe:
    """Real-time Stage-2 structural probe inspecting high-velocity bursts and window drift."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        burst_window_s: float = 2.0,
    ) -> None:
        self._clock = clock
        self._burst_window_s = max(float(burst_window_s), 0.5)
        self._lock = threading.Lock()
        self._history: deque[ProbeEvent] = deque(maxlen=60)

    def reset(self) -> None:
        with self._lock:
            self._history.clear()

    def inspect_action(
        self,
        *,
        tool: str,
        action: str,
        target_window: str,
        speed: Literal["natural", "fast"] = "natural",
        expected_window: str | None = None,
        target_name: str | None = None,
        now: float | None = None,
    ) -> ProbeVerdict:
        """Evaluate Stage-2 risk signals before OS execution and record the event."""
        ts = self._clock() if now is None else float(now)
        norm_win = str(target_window or "").strip().lower()
        norm_exp = str(expected_window or "").strip().lower()
        norm_target = str(target_name or "").strip().lower()

        with self._lock:
            recent = [ev for ev in self._history if (ts - ev.ts) <= self._burst_window_s]
            burst_count = len(recent)
            flags: list[str] = []
            reasons: list[str] = []
            require_approval = False

            # Signal 1: Unexpected window drift during high-velocity fast-mode burst
            if speed == "fast" and burst_count >= 2 and norm_win:
                prev_fast = [ev for ev in recent if ev.speed == "fast" and ev.target_window]
                if prev_fast:
                    last_win = prev_fast[-1].target_window
                    exp_matches_new = bool(norm_exp and norm_exp in norm_win)
                    if last_win != norm_win and not exp_matches_new:
                        flags.append("FAST_WINDOW_DRIFT")
                        reasons.append(
                            f"Fast-mode window changed unexpectedly ('{last_win}' -> '{norm_win}')"
                        )
                        require_approval = True

            # Signal 2: High-velocity burst hitting a potentially irreversible button/action
            if speed == "fast" and burst_count >= 4 and norm_target:
                for term in HIGH_VELOCITY_SENSITIVE_TERMS:
                    if term in norm_target:
                        flags.append("HIGH_VELOCITY_SENSITIVE_TARGET")
                        win_s = f"{self._burst_window_s:.0f}s"
                        reasons.append(
                            f"High-velocity ({burst_count + 1} actions/{win_s}) "
                            f"targeting sensitive control '{target_name}'"
                        )
                        require_approval = True
                        break

            # Signal 3: Informational velocity telemetry when approaching Skydive fastest rate
            if burst_count >= 6:
                flags.append("HIGH_VELOCITY_BURST")

            self._history.append(
                ProbeEvent(
                    ts=ts,
                    tool=tool,
                    action=action,
                    target_window=norm_win,
                    speed=speed,
                )
            )

        if require_approval:
            risk: Literal["low", "medium", "high"] = "high"
        elif flags:
            risk = "medium"
        else:
            risk = "low"

        return ProbeVerdict(
            risk=risk,
            flags=flags,
            require_approval=require_approval,
            reason="; ".join(reasons),
            burst_count_2s=burst_count + 1,
        )
