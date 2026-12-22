"""Externalizable privacy & denylist policy loader (open-source safe defaults + user overrides)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from arisu_cua.config import get_app_data_dir

UNIVERSAL_WINDOW_DENYLIST: tuple[str, ...] = (
    "1password",
    "bitwarden",
    "keepass",
    "credential manager",
    ".env",
    "secret",
    "payroll",
    "user account control",
)

UNIVERSAL_BROWSER_URL_DENYLIST: tuple[str, ...] = (
    "1password",
    "bitwarden",
    "keepass",
    "lastpass",
    "credential",
    ".env",
    ".ssh",
    "id_rsa",
    "private_key",
    "payroll",
)


def get_policy_path() -> Path:
    """Return user-local policy.json path (overridable via ARISU_POLICY_PATH)."""
    env_override = os.environ.get("ARISU_POLICY_PATH", "").strip()
    if env_override:
        return Path(env_override)
    return get_app_data_dir() / "policy.json"


def load_user_policy(path: Path | None = None) -> dict[str, Any]:
    """Load optional user policy JSON safely; returns empty dict if absent or malformed."""
    policy_path = path or get_policy_path()
    if not policy_path.exists():
        return {}
    try:
        raw = json.loads(policy_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _merge_rules(defaults: tuple[str, ...], extras: Any) -> tuple[str, ...]:
    merged = list(defaults)
    seen = {r.lower() for r in merged}
    if isinstance(extras, list):
        for item in extras:
            s = str(item or "").strip().lower()
            if s and s not in seen:
                seen.add(s)
                merged.append(s)
    return tuple(merged)


def get_effective_window_denylist(path: Path | None = None) -> tuple[str, ...]:
    """Merge universal open-source window denylist with optional user extra rules."""
    user = load_user_policy(path)
    return _merge_rules(UNIVERSAL_WINDOW_DENYLIST, user.get("extra_window_denylist"))


def get_effective_browser_url_denylist(path: Path | None = None) -> tuple[str, ...]:
    """Merge universal open-source browser URL denylist with optional user extra rules."""
    user = load_user_policy(path)
    return _merge_rules(UNIVERSAL_BROWSER_URL_DENYLIST, user.get("extra_browser_url_denylist"))


def ensure_user_policy_file(
    *,
    extra_window_denylist: list[str] | None = None,
    extra_browser_url_denylist: list[str] | None = None,
    path: Path | None = None,
) -> Path:
    """Create or update user policy.json without clobbering existing custom rules."""
    policy_path = path or get_policy_path()
    policy_path.parent.mkdir(parents=True, exist_ok=True)
    current = load_user_policy(policy_path)
    win_rules = list(
        _merge_rules(
            tuple(str(x) for x in current.get("extra_window_denylist", []) if x),
            extra_window_denylist or [],
        )
    )
    url_rules = list(
        _merge_rules(
            tuple(str(x) for x in current.get("extra_browser_url_denylist", []) if x),
            extra_browser_url_denylist or [],
        )
    )
    data = {
        "schema_version": 1,
        "extra_window_denylist": win_rules,
        "extra_browser_url_denylist": url_rules,
    }
    policy_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return policy_path
