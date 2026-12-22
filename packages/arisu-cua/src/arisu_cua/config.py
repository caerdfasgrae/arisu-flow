"""Configuration paths and defaults for arisu-computer-use."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

APP_NAME = "arisu-computer-use"
DEFAULT_IMAGE_FORMAT = "webp"
DEFAULT_MAX_SIZE = 1024
DEFAULT_IMAGE_QUALITY = 72
DEFAULT_WAIT_SECONDS = 0.8
MAX_WAIT_SECONDS = 5.0
UIA_TIMEOUT_SECONDS = 2.0
WINDOW_VERIFY_DEFAULT_S = 0.35
UIA_VERIFY_WAIT_DEFAULT_S = 0.25
UIA_VERIFY_MAX_DEPTH = 6
UIA_VERIFY_MAX_ITEMS = 35
FOCUS_WAIT_MAX_S = 0.9
FOCUS_POLL_S = 0.06
WINDOW_ENUM_LIMIT = 80
CLIPBOARD_PASTE_THRESHOLD = 120
BATCH_MAX_STEPS = 20
CDP_DEFAULT_PORT = 9222
CDP_SNAPSHOT_TEXT_LIMIT = 4000
CDP_SNAPSHOT_ELEMENTS_LIMIT = 80
CDP_WAIT_POLL_S = 0.08
CDP_WAIT_DEFAULT_TIMEOUT_S = 5.0
CDP_CONSOLE_BUFFER_LIMIT = 50
CDP_NETWORK_BUFFER_LIMIT = 50
CDP_VISITED_URLS_LIMIT = 30

RATE_LIMIT_MAX_ACTIONS = 60
RATE_LIMIT_WINDOW_SECONDS = 60.0
REPEAT_LOOP_THRESHOLD = 5
SESSION_HARD_CAP = 100

# V2 (Skydive-inspired) high-speed local perception, speed tiers & safety probe defaults
STREAM_THUMB_WIDTH = 320
STREAM_RING_BUFFER_SIZE = 30
STREAM_POLL_INTERVAL_S = 0.08
PIXEL_SETTLE_DIFF_THRESHOLD = 2.5
PIXEL_SETTLE_STABLE_MS = 120
PIXEL_SETTLE_TIMEOUT_S = 2.0
DELTA_PIXEL_THRESHOLD = 18
DELTA_PAD_NORM = 35
DELTA_MAX_AREA_RATIO = 0.45
FAST_SPEED_RATE_LIMIT_MAX = 300
DOUBLE_ESC_WINDOW_S = 0.40

# V2.3 Firecrawl REST API v2 defaults (zero extra dependency)
FIRECRAWL_API_BASE = "https://api.firecrawl.dev/v2"
FIRECRAWL_DEFAULT_TIMEOUT_S = 20.0
FIRECRAWL_MAX_MARKDOWN_CHARS = 12000


def get_app_data_dir() -> Path:
    """Return user-space writable AppData/config directory without admin privileges."""
    if sys.platform != "win32":
        xdg = os.environ.get("XDG_CONFIG_HOME")
        if xdg:
            return Path(xdg) / APP_NAME
        return Path.home() / ".config" / APP_NAME
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / APP_NAME
    return Path.home() / "AppData" / "Local" / APP_NAME


def get_config_path() -> Path:
    return get_app_data_dir() / "config.json"


def load_user_config(config_path: Path | None = None) -> dict[str, Any]:
    """Load persisted user-space setup preferences (returns {} if absent or invalid)."""
    path = config_path or get_config_path()
    if not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def save_user_config(data: dict[str, Any], config_path: Path | None = None) -> Path:
    """Persist user-space setup preferences outside the git repository."""
    path = config_path or get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


def resolve_firecrawl_api_key(config_path: Path | None = None) -> str | None:
    """Resolve FIRECRAWL_API_KEY from environment first, then user-space config.json."""
    env_key = (os.environ.get("FIRECRAWL_API_KEY") or "").strip()
    if env_key:
        return env_key
    cfg = load_user_config(config_path)
    cfg_key = str(cfg.get("firecrawl_api_key") or "").strip()
    return cfg_key or None


def get_hud_bridge_path() -> Path:
    return get_app_data_dir() / "hud_bridge.json"


def get_audit_log_path() -> Path:
    return get_app_data_dir() / "logs" / "audit.jsonl"


def get_cdp_state_path() -> Path:
    return get_app_data_dir() / "cdp_browser.json"


def get_cdp_profile_dir(profile: str = "default") -> Path:
    """Return isolated user-space Chrome profile directory (never touches main User Data)."""
    clean = re.sub(r"[^a-zA-Z0-9_-]", "_", (profile or "default").strip()).strip("_") or "default"
    if clean != "default":
        agent_browser_dir = Path.home() / ".agent-browser" / "profiles" / clean
        if agent_browser_dir.exists():
            return agent_browser_dir
    return get_app_data_dir() / "chrome_profiles" / clean
