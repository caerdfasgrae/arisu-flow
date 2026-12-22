"""Safe, atomic, transparent `.env` configuration manager (SSOT for CLI wizard & Web UI)."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from arisu_flow.secrets import REDACTED, SecretStore, load_dotenv_file

CHANNEL_SCHEMAS: dict[str, dict[str, Any]] = {
    "telegram": {
        "label": "Telegram",
        "description": "Send alerts and digests through the Telegram Bot API.",
        "info": (
            "Uses the standard Telegram Bot API with automatic chunking for messages "
            "over 3,900 characters."
        ),
        "fields": [
            {
                "key": "TELEGRAM_BOT_TOKEN",
                "label": "Bot token",
                "secret": True,
                "required": True,
                "placeholder": "123456789:AA...",
                "hint": "Created via @BotFather on Telegram.",
            },
            {
                "key": "TELEGRAM_CHAT_ID",
                "label": "Chat ID",
                "secret": False,
                "required": True,
                "placeholder": "123456789",
                "hint": "Numeric user or group chat ID.",
                "info": (
                    "Send one message to your bot, then inspect the getUpdates API "
                    "or ask @userinfobot for the numeric ID."
                ),
            },
        ],
    },
    "email": {
        "label": "Email (SMTP)",
        "description": "Send plain text and HTML cards over standard SMTP.",
        "info": (
            "Supports SSL (465) and STARTTLS (587). Each email includes plain text "
            "and a responsive Moonlit Sapphire HTML card."
        ),
        "fields": [
            {
                "key": "SMTP_HOST",
                "label": "SMTP host",
                "secret": False,
                "required": False,
                "default": "smtp.gmail.com",
                "placeholder": "smtp.gmail.com",
                "hint": "Defaults to smtp.gmail.com.",
            },
            {
                "key": "SMTP_PORT",
                "label": "SMTP port",
                "secret": False,
                "required": False,
                "default": "465",
                "placeholder": "465",
                "hint": "465 for SSL, 587 for STARTTLS.",
            },
            {
                "key": "SMTP_USER",
                "label": "Sender address",
                "secret": False,
                "required": True,
                "placeholder": "you@example.com",
                "hint": "Email account used to authenticate.",
            },
            {
                "key": "SMTP_PASSWORD",
                "label": "App password",
                "secret": True,
                "required": True,
                "placeholder": "xxxx xxxx xxxx xxxx",
                "hint": "SMTP password or 16-character App Password.",
                "info": (
                    "For Gmail with 2-Step Verification, create a 16-character App Password "
                    "under Google Account Security instead of using your account password."
                ),
            },
            {
                "key": "NOTIFY_EMAIL_TO",
                "label": "Recipient",
                "secret": False,
                "required": False,
                "placeholder": "recipient@example.com",
                "hint": "Defaults to the sender address if left blank.",
            },
        ],
    },
    "discord": {
        "label": "Discord",
        "description": "Post messages to a Discord channel via webhook.",
        "fields": [
            {
                "key": "DISCORD_WEBHOOK_URL",
                "label": "Webhook URL",
                "secret": True,
                "required": True,
                "placeholder": "https://discord.com/api/webhooks/...",
                "hint": "Channel Settings > Integrations > Webhooks.",
            },
        ],
    },
    "ntfy": {
        "label": "ntfy",
        "description": "Push notifications to mobile or desktop without an account.",
        "fields": [
            {
                "key": "NTFY_TOPIC",
                "label": "Topic",
                "secret": False,
                "required": True,
                "placeholder": "arisu-alerts-9f2k",
                "hint": "Pick a unique, hard-to-guess topic name.",
                "info": (
                    "Topics on public ntfy.sh have no password by default, so anyone "
                    "who guesses the topic name can subscribe to it."
                ),
            },
            {
                "key": "NTFY_SERVER",
                "label": "Server URL",
                "secret": False,
                "required": False,
                "default": "https://ntfy.sh",
                "placeholder": "https://ntfy.sh",
                "hint": "Defaults to https://ntfy.sh.",
            },
        ],
    },
    "llm": {
        "label": "LLM Summary",
        "description": "Optional endpoint for llm.complete steps (falls back cleanly if unset).",
        "info": (
            "Works with the Gemini REST API or any OpenAI-compatible server such as local "
            "Ollama, OpenRouter, Groq, or OpenAI. Leave empty to run purely deterministic flows."
        ),
        "fields": [
            {
                "key": "GEMINI_API_KEY",
                "label": "Gemini API key",
                "secret": True,
                "required": False,
                "placeholder": "AIza...",
                "hint": "Optional. Leave blank if using an OpenAI-compatible server.",
            },
            {
                "key": "LLM_BASE_URL",
                "label": "Base URL",
                "secret": False,
                "required": False,
                "placeholder": "http://localhost:11434/v1",
                "hint": "OpenAI-compatible /v1 endpoint (Ollama, OpenRouter, OpenAI).",
                "info": (
                    "Use http://localhost:11434/v1 for local Ollama. API key can stay "
                    "blank for unauthenticated local servers."
                ),
            },
            {
                "key": "LLM_API_KEY",
                "label": "API key",
                "secret": True,
                "required": False,
                "placeholder": "sk-...",
                "hint": "Optional for local Ollama; required for hosted APIs.",
            },
            {
                "key": "LLM_MODEL",
                "label": "Model",
                "secret": False,
                "required": False,
                "placeholder": "gemini-2.5-flash",
                "hint": "Defaults to gemini-2.5-flash (Gemini) or gpt-4o-mini (OpenAI-compat).",
            },
        ],
    },
}


def default_user_env_path() -> Path:
    explicit = (os.environ.get("ARISU_FLOW_ENV_FILE") or "").strip()
    if explicit:
        return Path(explicit)
    return Path.home() / ".arisu-flow" / ".env"


def _secret_keys_set() -> set[str]:
    keys: set[str] = set()
    for ch in CHANNEL_SCHEMAS.values():
        for field in ch["fields"]:
            if field.get("secret"):
                keys.add(field["key"])
    return keys


def _all_known_keys() -> set[str]:
    keys: set[str] = set()
    for ch in CHANNEL_SCHEMAS.values():
        for field in ch["fields"]:
            keys.add(field["key"])
    return keys


def _format_env_value(val: str) -> str:
    cleaned = val.replace("\r", "").replace("\n", "")
    if any(ch in cleaned for ch in (" ", "#", "'", '"', "=")):
        escaped = cleaned.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return cleaned


def get_channel_config_status(
    env_path: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Return safe channel status & non-secret values (NEVER exposes raw secrets)."""
    target = Path(env_path) if env_path else default_user_env_path()
    store = SecretStore(env=env, dotenv_path=target)
    file_vals = load_dotenv_file(target)

    channels_out: dict[str, Any] = {}
    for ch_id, schema in CHANNEL_SCHEMAS.items():
        fields_out: list[dict[str, Any]] = []
        has_required = any(bool(f.get("required")) for f in schema["fields"])
        required_ok = True
        any_set = False
        for f in schema["fields"]:
            key = f["key"]
            is_set = store.has(key)
            if is_set:
                any_set = True
            if f.get("required") and not is_set:
                required_ok = False
            in_file = bool(file_vals.get(key, "").strip())
            value_display = ""
            if not f.get("secret"):
                value_display = store.get(key, str(f.get("default", "")))
            fields_out.append(
                {
                    "key": key,
                    "label": f["label"],
                    "secret": bool(f.get("secret")),
                    "required": bool(f.get("required")),
                    "placeholder": f.get("placeholder", ""),
                    "hint": f.get("hint", ""),
                    "info": f.get("info", ""),
                    "default": f.get("default", ""),
                    "is_set": is_set,
                    "in_env_file": in_file,
                    "value": "" if f.get("secret") else value_display,
                }
            )
        channels_out[ch_id] = {
            "id": ch_id,
            "label": schema["label"],
            "description": schema["description"],
            "info": schema.get("info", ""),
            "configured": required_ok if has_required else any_set,
            "fields": fields_out,
        }

    return {
        "env_path": str(target),
        "env_file_exists": target.exists(),
        "channels": channels_out,
    }


def preview_env_update(
    env_path: Path | str,
    updates: Mapping[str, str],
    *,
    remove_keys: list[str] | None = None,
) -> dict[str, Any]:
    """Compute a transparent, secret-masked diff preview without modifying disk."""
    target = Path(env_path)
    existing = load_dotenv_file(target)
    secret_keys = _secret_keys_set()
    allowed_keys = _all_known_keys()
    to_remove = set(remove_keys or [])

    changes: list[dict[str, Any]] = []
    for key, raw_val in updates.items():
        if key not in allowed_keys:
            raise ValueError(f"Unsupported configuration key: {key!r}")
        val = str(raw_val).strip()
        if not val:
            continue
        is_secret = key in secret_keys
        old_val = existing.get(key)
        action = "add" if old_val is None else ("unchanged" if old_val == val else "update")
        if action != "unchanged":
            changes.append(
                {
                    "key": key,
                    "action": action,
                    "secret": is_secret,
                    "preview_value": REDACTED if is_secret else val,
                }
            )

    for key in sorted(to_remove):
        if key not in allowed_keys:
            raise ValueError(f"Unsupported configuration key to remove: {key!r}")
        if key in existing:
            changes.append(
                {
                    "key": key,
                    "action": "remove",
                    "secret": key in secret_keys,
                    "preview_value": "",
                }
            )

    return {
        "ok": True,
        "env_path": str(target),
        "file_exists": target.exists(),
        "change_count": len(changes),
        "changes": changes,
    }


def apply_env_update(
    env_path: Path | str,
    updates: Mapping[str, str],
    *,
    remove_keys: list[str] | None = None,
) -> dict[str, Any]:
    """Atomically update `.env`, preserving unrelated keys and comments."""
    target = Path(env_path)
    preview = preview_env_update(target, updates, remove_keys=remove_keys)
    clean_updates = {k: str(v).strip() for k, v in updates.items() if str(v).strip()}
    to_remove = set(remove_keys or [])

    lines: list[str] = []
    if target.exists():
        lines = target.read_text(encoding="utf-8", errors="ignore").splitlines()
    else:
        lines = ["# Arisu Flow local BYOK configuration (never commit to Git)"]

    written_keys: set[str] = set()
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            new_lines.append(line)
            continue
        raw_key = stripped.split("=", 1)[0].strip()
        if raw_key.startswith("export "):
            raw_key = raw_key[len("export ") :].strip()
        if raw_key in to_remove:
            continue
        if raw_key in clean_updates:
            new_lines.append(f"{raw_key}={_format_env_value(clean_updates[raw_key])}")
            written_keys.add(raw_key)
        else:
            new_lines.append(line)

    for key, val in clean_updates.items():
        if key not in written_keys and key not in to_remove:
            new_lines.append(f"{key}={_format_env_value(val)}")

    target.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(new_lines).rstrip() + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".arisu_env_", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        if os.name != "nt":
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise

    return {
        "ok": True,
        "saved": True,
        "env_path": str(target),
        "change_count": preview["change_count"],
        "changes": preview["changes"],
    }
