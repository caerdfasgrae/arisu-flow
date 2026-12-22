"""Compact UIA tree diffing (`verify_mode='uia_diff'`) for 60-80% text token reduction."""

from __future__ import annotations

import json
import threading
from typing import Any

_DIFF_LOCK = threading.Lock()
_PREV_UIA_SNAPSHOTS: dict[int, list[dict[str, Any]]] = {}


def _element_key(el: dict[str, Any]) -> tuple[str, str]:
    return (
        str(el.get("type") or "").strip().lower(),
        str(el.get("name") or "").strip().lower(),
    )


def clear_uia_diff_cache() -> None:
    """Clear stored previous UIA snapshots across all monitors."""
    with _DIFF_LOCK:
        _PREV_UIA_SNAPSHOTS.clear()


def compute_uia_diff(
    prev_elements: list[dict[str, Any]] | None,
    curr_elements: list[dict[str, Any]],
    *,
    full_fallback_ratio: float = 0.70,
) -> dict[str, Any]:
    """Compute minimal added/removed/changed diff between two compact UIA element lists."""
    full_chars = len(json.dumps(curr_elements, ensure_ascii=False))
    if not prev_elements:
        return {
            "is_diff": False,
            "fallback_reason": "NO_BASELINE",
            "added": [],
            "removed": [],
            "changed": [],
            "unchanged_count": 0,
            "elements": curr_elements,
            "full_chars": full_chars,
            "diff_chars": full_chars,
            "token_savings_est_pct": 0.0,
        }

    prev_map: dict[tuple[str, str], dict[str, Any]] = {}
    for el in prev_elements:
        key = _element_key(el)
        if key not in prev_map:
            prev_map[key] = el

    curr_map: dict[tuple[str, str], dict[str, Any]] = {}
    added: list[dict[str, Any]] = []
    changed: list[dict[str, Any]] = []
    unchanged_count = 0

    for el in curr_elements:
        key = _element_key(el)
        curr_map[key] = el
        prev_el = prev_map.get(key)
        if prev_el is None:
            added.append(el)
        else:
            prev_c = prev_el.get("center_norm") or [0, 0]
            curr_c = el.get("center_norm") or [0, 0]
            moved = abs(int(curr_c[0]) - int(prev_c[0])) > 12 or abs(
                int(curr_c[1]) - int(prev_c[1])
            ) > 12
            if moved or bool(prev_el.get("is_password")) != bool(el.get("is_password")):
                changed.append(el)
            else:
                unchanged_count += 1

    removed = [
        {"name": el.get("name", ""), "type": el.get("type", "")}
        for key, el in prev_map.items()
        if key not in curr_map
    ]

    total = max(len(curr_elements), 1)
    change_ratio = (len(added) + len(changed)) / float(total)
    if change_ratio > full_fallback_ratio:
        return {
            "is_diff": False,
            "fallback_reason": "HIGH_CHANGE_RATIO",
            "change_ratio": round(change_ratio, 3),
            "added": [],
            "removed": [],
            "changed": [],
            "unchanged_count": unchanged_count,
            "elements": curr_elements,
            "full_chars": full_chars,
            "diff_chars": full_chars,
            "token_savings_est_pct": 0.0,
        }

    diff_payload = {"added": added, "removed": removed, "changed": changed}
    diff_chars = len(json.dumps(diff_payload, ensure_ascii=False))
    savings_pct = (
        round(max(0.0, (1.0 - (diff_chars / float(full_chars))) * 100.0), 1)
        if full_chars > 0
        else 0.0
    )
    return {
        "is_diff": True,
        "added": added,
        "removed": removed,
        "changed": changed,
        "unchanged_count": unchanged_count,
        "full_chars": full_chars,
        "diff_chars": diff_chars,
        "token_savings_est_pct": savings_pct,
    }


def record_and_diff_uia(
    monitor_index: int,
    curr_elements: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compare `curr_elements` against cached monitor baseline and update the cache."""
    with _DIFF_LOCK:
        prev = _PREV_UIA_SNAPSHOTS.get(monitor_index)
        diff = compute_uia_diff(prev, curr_elements)
        _PREV_UIA_SNAPSHOTS[monitor_index] = list(curr_elements)
    return diff
