"""Optional BYOK LLM completion connector (`llm.complete`, zero external SDKs)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from arisu_flow.connectors.base import ConnectorContext, ConnectorRegistry

DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
DEFAULT_OPENAI_BASE = "https://api.openai.com/v1"
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"


def _post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        body = ""
        with contextlib.suppress(Exception):
            body = exc.read(4096).decode("utf-8", errors="replace")
        raise RuntimeError(f"LLM HTTP {exc.code}: {body[:300]}") from exc


def _call_gemini_sync(
    *,
    api_key: str,
    model: str,
    prompt: str,
    system: str,
    temperature: float,
    max_tokens: int,
    timeout_s: float,
) -> dict[str, Any]:
    encoded_model = urllib.parse.quote(model, safe="")
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{encoded_model}:generateContent?key={urllib.parse.quote(api_key, safe='')}"
    )
    payload: dict[str, Any] = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": temperature,
            "maxOutputTokens": max_tokens,
        },
    }
    if system:
        payload["systemInstruction"] = {"parts": [{"text": system}]}

    data = _post_json(
        url,
        payload,
        headers={"Content-Type": "application/json", "User-Agent": "Arisu-Flow/0.2"},
        timeout_s=timeout_s,
    )
    candidates = data.get("candidates") or []
    parts_text: list[str] = []
    if candidates:
        content = candidates[0].get("content") or {}
        for part in content.get("parts") or []:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts_text.append(part["text"])
    text = "\n".join(parts_text).strip()
    usage = data.get("usageMetadata") or {}
    return {
        "ok": bool(text),
        "provider": "gemini",
        "model": model,
        "text": text,
        "usage": {
            "prompt_tokens": usage.get("promptTokenCount"),
            "output_tokens": usage.get("candidatesTokenCount"),
        },
    }


def _call_openai_compat_sync(
    *,
    base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    system: str,
    temperature: float,
    max_tokens: int,
    timeout_s: float,
) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}/chat/completions"
    messages: list[dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Arisu-Flow/0.2",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    data = _post_json(url, payload, headers=headers, timeout_s=timeout_s)
    choices = data.get("choices") or []
    text = ""
    if choices:
        msg = choices[0].get("message") or {}
        text = str(msg.get("content") or "").strip()
    return {
        "ok": bool(text),
        "provider": "openai_compat",
        "model": model,
        "text": text,
        "usage": data.get("usage") or {},
    }


async def llm_complete(params: dict[str, Any], ctx: ConnectorContext) -> dict[str, Any]:
    """Optional BYOK text completion via Gemini REST or any OpenAI-compatible endpoint."""
    prompt = str(params.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("llm.complete requires non-empty 'prompt'")
    system = str(params.get("system") or "").strip()
    provider = str(params.get("provider") or "auto").strip().lower()
    temperature = float(params.get("temperature", 0.2))
    max_tokens = int(params.get("max_tokens", 600))
    timeout_s = min(max(float(params.get("timeout_s", 30.0)), 5.0), 120.0)
    optional = bool(params.get("optional", False))
    fallback_text = str(params.get("fallback_text") or "").strip()

    gemini_key = str(params.get("api_key") or ctx.secrets.get("GEMINI_API_KEY")).strip()
    oai_key = str(
        params.get("api_key") or ctx.secrets.get("LLM_API_KEY") or ctx.secrets.get("OPENAI_API_KEY")
    ).strip()
    oai_base = str(
        params.get("base_url") or ctx.secrets.get("LLM_BASE_URL") or DEFAULT_OPENAI_BASE
    ).strip()

    if gemini_key:
        ctx.secrets.redactor.register(gemini_key)
    if oai_key:
        ctx.secrets.redactor.register(oai_key)

    if provider == "auto":
        if gemini_key:
            provider = "gemini"
        elif oai_key or (oai_base != DEFAULT_OPENAI_BASE):
            provider = "openai_compat"
        else:
            provider = "gemini"

    if provider == "gemini":
        model = str(params.get("model") or ctx.secrets.get("LLM_MODEL") or DEFAULT_GEMINI_MODEL)
        has_creds = bool(gemini_key)
    elif provider == "openai_compat":
        model = str(params.get("model") or ctx.secrets.get("LLM_MODEL") or DEFAULT_OPENAI_MODEL)
        has_creds = bool(oai_key) or (oai_base != DEFAULT_OPENAI_BASE)
    else:
        raise ValueError(
            f"Unsupported llm.complete provider {provider!r} (use gemini|openai_compat)"
        )

    if ctx.dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "provider": provider,
            "model": model,
            "configured": has_creds,
            "prompt_chars": len(prompt),
            "text": fallback_text or f"[dry-run {provider}/{model} prompt={len(prompt)} chars]",
        }

    if not has_creds:
        if optional:
            return {
                "ok": True,
                "skipped_no_key": True,
                "provider": provider,
                "model": model,
                "text": fallback_text,
            }
        raise RuntimeError(
            f"LLM credentials missing for provider {provider!r}. "
            "Set GEMINI_API_KEY or LLM_API_KEY / LLM_BASE_URL (or pass optional: true)."
        )

    if provider == "gemini":
        return await asyncio.to_thread(
            _call_gemini_sync,
            api_key=gemini_key,
            model=model,
            prompt=prompt,
            system=system,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_s=timeout_s,
        )
    return await asyncio.to_thread(
        _call_openai_compat_sync,
        base_url=oai_base,
        api_key=oai_key,
        model=model,
        prompt=prompt,
        system=system,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout_s=timeout_s,
    )


def register_llm_connectors(registry: ConnectorRegistry) -> None:
    registry.register(
        "llm.complete",
        llm_complete,
        mutating=False,
        description="Optional BYOK LLM completion via Gemini REST or OpenAI-compatible API",
    )
