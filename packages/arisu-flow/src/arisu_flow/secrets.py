"""BYOK secret loading (.env + OS env) and recursive secret redaction."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

REDACTED = "***REDACTED***"

SENSITIVE_KEY_MARKERS: tuple[str, ...] = (
    "secret",
    "password",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "webhook_url",
    "private_key",
)


def parse_dotenv(text: str) -> dict[str, str]:
    """Parse a simple `.env` file without mutating `os.environ`."""
    parsed: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        parsed[key] = value
    return parsed


def load_dotenv_file(env_path: Path | str | None = None) -> dict[str, str]:
    if env_path is None:
        return {}
    p = Path(env_path)
    if not p.exists() or not p.is_file():
        return {}
    return parse_dotenv(p.read_text(encoding="utf-8", errors="ignore"))


def _is_sensitive_key(key: str) -> bool:
    low = key.lower().strip()
    return any(marker in low for marker in SENSITIVE_KEY_MARKERS)


class SecretRedactor:
    """Tracks resolved secret values and recursively scrubs them from logs & outputs."""

    def __init__(self) -> None:
        self._secrets: set[str] = set()

    def register(self, value: str | None) -> None:
        if not value:
            return
        cleaned = str(value).strip()
        if len(cleaned) >= 4:
            self._secrets.add(cleaned)

    def redact_str(self, text: str) -> str:
        if not text or not self._secrets:
            return text
        out = text
        for secret in sorted(self._secrets, key=len, reverse=True):
            if secret in out:
                out = out.replace(secret, REDACTED)
        return out

    def redact_value(self, obj: Any, *, key_hint: str | None = None) -> Any:
        if isinstance(obj, str):
            stripped = obj.strip()
            is_template = stripped.startswith("{{") and stripped.endswith("}}")
            if (
                key_hint
                and _is_sensitive_key(key_hint)
                and stripped
                and obj != REDACTED
                and not is_template
            ):
                return REDACTED
            return self.redact_str(obj)
        if isinstance(obj, dict):
            return {k: self.redact_value(v, key_hint=str(k)) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.redact_value(item) for item in obj]
        if isinstance(obj, tuple):
            return [self.redact_value(item) for item in obj]
        return obj


class SecretStore:
    """Read-only secret resolver backed by OS env (priority) + optional `.env` file."""

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        dotenv_path: Path | str | None = None,
        redactor: SecretRedactor | None = None,
    ) -> None:
        self._dotenv = load_dotenv_file(dotenv_path)
        self._env: Mapping[str, str] = os.environ if env is None else env
        self.redactor = redactor or SecretRedactor()

        # Pre-register known credential env vars if already set so accidental echoes are scrubbed
        for k in list(self._dotenv.keys()) + list(self._env.keys()):
            if _is_sensitive_key(k):
                val = self._env.get(k) or self._dotenv.get(k)
                self.redactor.register(val)

    def has(self, name: str) -> bool:
        val = self._env.get(name)
        if val is not None and val.strip():
            return True
        dval = self._dotenv.get(name)
        return bool(dval and dval.strip())

    def get(self, name: str, default: str = "") -> str:
        val = self._env.get(name)
        if val is None or not val.strip():
            val = self._dotenv.get(name, default)
        val = (val or default).strip()
        if val:
            self.redactor.register(val)
        return val

    def env_map(self) -> dict[str, str]:
        merged = dict(self._dotenv)
        merged.update(self._env)
        return merged

    def secret_proxy(self) -> _SecretMappingProxy:
        return _SecretMappingProxy(self)


class _SecretMappingProxy(Mapping[str, str]):
    """Mapping view used by template resolution so every secret read is auto-registered."""

    def __init__(self, store: SecretStore) -> None:
        self._store = store

    def __getitem__(self, key: str) -> str:
        if not self._store.has(key):
            raise KeyError(f"Secret {key!r} is not set in environment or .env")
        return self._store.get(key)

    def __iter__(self):
        return iter(())

    def __len__(self) -> int:
        return 0

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and self._store.has(key)
