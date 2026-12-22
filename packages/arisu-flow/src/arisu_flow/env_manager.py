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
        "label": "Telegram Bot",
        "description": "Kirim pesan & digest otomatis lewat Bot API (tanpa biaya per task).",
        "fields": [
            {
                "key": "TELEGRAM_BOT_TOKEN",
                "label": "Bot Token",
                "secret": True,
                "required": True,
                "placeholder": "123456789:AA...",
                "hint": "Dapatkan dari @BotFather di Telegram.",
            },
            {
                "key": "TELEGRAM_CHAT_ID",
                "label": "Chat ID",
                "secret": False,
                "required": True,
                "placeholder": "123456789",
                "hint": "ID chat pribadi atau grup tujuan.",
            },
        ],
    },
    "email": {
        "label": "Email SMTP (Arisu HTML Card)",
        "description": (
            "Kirim email teks dan kartu HTML Moonlit Sapphire lewat SMTP (mis. Gmail App Password)."
        ),
        "fields": [
            {
                "key": "SMTP_HOST",
                "label": "SMTP Host",
                "secret": False,
                "required": False,
                "default": "smtp.gmail.com",
                "placeholder": "smtp.gmail.com",
                "hint": "Default: smtp.gmail.com.",
            },
            {
                "key": "SMTP_PORT",
                "label": "SMTP Port",
                "secret": False,
                "required": False,
                "default": "465",
                "placeholder": "465",
                "hint": "465 (SSL) atau 587 (STARTTLS).",
            },
            {
                "key": "SMTP_USER",
                "label": "SMTP User (Email Pengirim)",
                "secret": False,
                "required": True,
                "placeholder": "email@example.com",
                "hint": "Alamat email akun pengirim.",
            },
            {
                "key": "SMTP_PASSWORD",
                "label": "SMTP Password / App Password",
                "secret": True,
                "required": True,
                "placeholder": "xxxx xxxx xxxx xxxx",
                "hint": "Untuk Gmail, gunakan 16-karakter App Password.",
            },
            {
                "key": "NOTIFY_EMAIL_TO",
                "label": "Email Penerima",
                "secret": False,
                "required": False,
                "placeholder": "recipient@example.com",
                "hint": "Kosongkan jika sama dengan SMTP User.",
            },
        ],
    },
    "discord": {
        "label": "Discord Webhook",
        "description": "Kirim notifikasi cepat ke channel server Discord.",
        "fields": [
            {
                "key": "DISCORD_WEBHOOK_URL",
                "label": "Webhook URL",
                "secret": True,
                "required": True,
                "placeholder": "https://discord.com/api/webhooks/...",
                "hint": "Buat di Channel Settings > Integrations > Webhooks.",
            },
        ],
    },
    "ntfy": {
        "label": "ntfy Push",
        "description": (
            "Notifikasi push ringan ke HP atau desktop tanpa akun via ntfy.sh atau server sendiri."
        ),
        "fields": [
            {
                "key": "NTFY_TOPIC",
                "label": "Topic Name",
                "secret": False,
                "required": True,
                "placeholder": "arisu-alerts-unique",
                "hint": "Gunakan nama topic yang sulit ditebak.",
            },
            {
                "key": "NTFY_SERVER",
                "label": "Server URL (Opsional)",
                "secret": False,
                "required": False,
                "default": "https://ntfy.sh",
                "placeholder": "https://ntfy.sh",
                "hint": "Default: https://ntfy.sh.",
            },
        ],
    },
    "llm": {
        "label": "AI / LLM Ringkasan (BYOK Opsional)",
        "description": (
            "Opsional untuk meringkas konten otomatis di workflow headless "
            "(Gemini API atau endpoint OpenAI-compatible seperti Ollama/OpenRouter)."
        ),
        "fields": [
            {
                "key": "GEMINI_API_KEY",
                "label": "Gemini API Key (Opsional)",
                "secret": True,
                "required": False,
                "placeholder": "AIza...",
                "hint": "Kosongkan jika memakai OpenAI-compatible atau mode deterministik.",
            },
            {
                "key": "LLM_BASE_URL",
                "label": "OpenAI-Compatible Base URL (Opsional)",
                "secret": False,
                "required": False,
                "placeholder": "http://localhost:11434/v1",
                "hint": "Untuk Ollama lokal, OpenRouter, DeepSeek, Groq, atau OpenAI.",
            },
            {
                "key": "LLM_API_KEY",
                "label": "OpenAI-Compatible API Key (Opsional)",
                "secret": True,
                "required": False,
                "placeholder": "sk-...",
                "hint": "Biarkan kosong untuk Ollama lokal tanpa auth.",
            },
            {
                "key": "LLM_MODEL",
                "label": "Default Model (Opsional)",
                "secret": False,
                "required": False,
                "placeholder": "gemini-2.5-flash",
                "hint": "Default Gemini: gemini-2.5-flash.",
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
