"""Zero-dependency notification connectors (Telegram, Arisu HTML Email, Discord, ntfy)."""

from __future__ import annotations

import asyncio
import datetime
import email.message
import email.utils
import html
import json
import re
import smtplib
import urllib.error
import urllib.request
from typing import Any

from arisu_flow.connectors.base import ConnectorContext, ConnectorRegistry
from arisu_flow.engine import resolve_timezone

URL_RE = re.compile(r"(https?://[^\s<>()]+)")


def chunk_text(text: str, limit: int = 3900) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    buf: list[str] = []
    buf_len = 0
    for line in text.splitlines(keepends=True):
        if buf_len + len(line) > limit and buf:
            chunks.append("".join(buf).rstrip())
            buf = [line]
            buf_len = len(line)
        else:
            buf.append(line)
            buf_len += len(line)
    if buf:
        chunks.append("".join(buf).rstrip())
    return chunks


def _linkify_html(raw: str) -> str:
    escaped = html.escape(raw)

    def _repl(match: re.Match[str]) -> str:
        url = match.group(1)
        clean_url = url.rstrip(".,);")
        trail = url[len(clean_url) :]
        return (
            f'<a href="{clean_url}" style="color:#1C3F7A;font-weight:600;'
            f'text-decoration:underline;word-break:break-all;">{clean_url}</a>{trail}'
        )

    return URL_RE.sub(_repl, escaped)


def render_arisu_html_card(
    subject: str,
    plain_text: str,
    *,
    source_label: str = "Arisu Flow",
    footer_label: str = "Arisu Flow · Local/Actions",
    timezone_name: str = "Asia/Jakarta",
) -> str:
    """Render structured plain text into an Arisu Moonlit Sapphire mobile-safe HTML email."""
    tz = resolve_timezone(timezone_name)
    tz_tag = "WIB" if timezone_name == "Asia/Jakarta" else timezone_name
    now_str = datetime.datetime.now(tz).strftime(f"%d %b %Y · %H:%M {tz_tag}")
    lines = [ln.rstrip() for ln in plain_text.splitlines() if ln.strip()]

    blocks: list[str] = []
    current_card: list[str] = []

    def flush_card() -> None:
        if not current_card:
            return
        inner = "<br>".join(current_card)
        blocks.append(
            '<div style="background:#F7FAFE;border-left:3px solid #1C3F7A;'
            "border-radius:0 8px 8px 0;padding:10px 14px;margin:0 0 10px 0;"
            'font-size:14px;line-height:1.55;color:#1E293B;">'
            f"{inner}</div>"
        )
        current_card.clear()

    for ln in lines:
        stripped = ln.strip()
        if stripped.startswith("## "):
            flush_card()
            heading = stripped[3:].strip()
            blocks.append(
                '<div style="margin:16px 0 8px 0;padding-bottom:6px;'
                "border-bottom:1px solid #DCE7F5;font-size:13px;font-weight:700;"
                f'letter-spacing:0.2px;color:#1C3F7A;">{html.escape(heading)}</div>'
            )
            continue
        if stripped.startswith(("- ", "• ", "* ")):
            flush_card()
            content = stripped[2:].strip()
            current_card.append(
                f'<span style="font-weight:500;color:#0F172A;">{_linkify_html(content)}</span>'
            )
            continue
        if ln.startswith("  ") and current_card:
            current_card.append(
                f'<span style="display:inline-block;margin-top:3px;font-size:13px;color:#475569;">'
                f"{_linkify_html(stripped)}</span>"
            )
            continue
        flush_card()
        blocks.append(
            f'<p style="margin:0 0 10px 0;font-size:14px;line-height:1.55;color:#334155;">'
            f"{_linkify_html(stripped)}</p>"
        )

    flush_card()
    body_html = "\n".join(blocks)

    body_style = (
        "margin:0;padding:16px;background-color:#EEF3FA;"
        "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;"
        "color:#1E293B;"
    )
    table_style = (
        "max-width:560px;margin:0 auto;background:#FFFFFF;"
        "border:1px solid #D5E2F2;border-radius:12px;overflow:hidden;"
    )
    eyebrow_style = (
        "font-size:11px;font-weight:700;letter-spacing:0.9px;"
        "text-transform:uppercase;color:#BAC2DC;"
    )
    title_style = "margin-top:4px;font-size:18px;font-weight:700;color:#FFFFFF;line-height:1.3;"
    footer_style = (
        "background:#F7FAFE;border-top:1px solid #E2ECF7;"
        "padding:12px 22px;font-size:11px;color:#64748B;"
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
</head>
<body style="{body_style}">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="{table_style}">
    <tr>
      <td style="background:#1C3F7A;padding:18px 22px;">
        <div style="{eyebrow_style}">Arisu AI &middot; {html.escape(source_label)}</div>
        <div style="{title_style}">{html.escape(subject)}</div>
        <div style="margin-top:4px;font-size:12px;color:#E0E8F5;">{html.escape(now_str)}</div>
      </td>
    </tr>
    <tr>
      <td style="padding:14px 22px 20px 22px;">
        {body_html}
      </td>
    </tr>
    <tr>
      <td style="{footer_style}">
        Automated by <strong>Arisu Flow</strong> &middot; {html.escape(footer_label)}
      </td>
    </tr>
  </table>
</body>
</html>"""


def _http_post_json(url: str, payload: dict[str, Any], timeout_s: float = 20.0) -> tuple[int, str]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Arisu-Flow/0.1",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        body = resp.read().decode("utf-8", errors="replace")
        return int(getattr(resp, "status", 200)), body


def _send_telegram_sync(
    *,
    token: str,
    chat_id: str,
    text: str,
    parse_mode: str | None = None,
    disable_web_page_preview: bool = True,
) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    parts = chunk_text(text, limit=3900)
    statuses: list[int] = []
    for part in parts:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": part,
            "disable_web_page_preview": disable_web_page_preview,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        code, _ = _http_post_json(url, payload, timeout_s=20.0)
        if code >= 400:
            raise RuntimeError(f"Telegram API returned HTTP {code}")
        statuses.append(code)
    return {"ok": True, "channel": "telegram", "chunks_sent": len(parts), "statuses": statuses}


async def notify_telegram(params: dict[str, Any], ctx: ConnectorContext) -> dict[str, Any]:
    text = str(params.get("text") or "").strip()
    if not text:
        raise ValueError("notify.telegram requires non-empty 'text'")
    token = str(params.get("bot_token") or ctx.secrets.get("TELEGRAM_BOT_TOKEN")).strip()
    chat_id = str(params.get("chat_id") or ctx.secrets.get("TELEGRAM_CHAT_ID")).strip()
    if token:
        ctx.secrets.redactor.register(token)
    configured = bool(token and chat_id)

    if ctx.dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "channel": "telegram",
            "configured": configured,
            "chat_id_set": bool(chat_id),
            "chunks_planned": len(chunk_text(text)),
            "preview": text[:400],
        }
    if not configured:
        raise RuntimeError(
            "Telegram credentials missing: set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID"
        )
    return await asyncio.to_thread(
        _send_telegram_sync,
        token=token,
        chat_id=chat_id,
        text=text,
        parse_mode=params.get("parse_mode"),
        disable_web_page_preview=bool(params.get("disable_web_page_preview", True)),
    )


def _send_email_sync(
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    to_addr: str,
    subject: str,
    text: str,
    sender_name: str,
    source_label: str,
    footer_label: str,
    timezone_name: str,
) -> dict[str, Any]:
    clean_password = password
    if host == "smtp.gmail.com" and len(password.replace(" ", "")) == 16:
        clean_password = password.replace(" ", "")

    msg = email.message.EmailMessage()
    msg["Subject"] = subject
    msg["From"] = email.utils.formataddr((sender_name, user))
    msg["To"] = to_addr
    msg.set_content(text)
    msg.add_alternative(
        render_arisu_html_card(
            subject,
            text,
            source_label=source_label,
            footer_label=footer_label,
            timezone_name=timezone_name,
        ),
        subtype="html",
    )

    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=25) as srv:
            srv.login(user, clean_password)
            srv.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=25) as srv:
            srv.ehlo()
            srv.starttls()
            srv.ehlo()
            srv.login(user, clean_password)
            srv.send_message(msg)

    return {
        "ok": True,
        "channel": "email",
        "to": to_addr,
        "subject": subject,
        "smtp_host": host,
        "smtp_port": port,
    }


async def notify_email(params: dict[str, Any], ctx: ConnectorContext) -> dict[str, Any]:
    subject = str(params.get("subject") or "Arisu Flow Notification").strip()
    text = str(params.get("text") or params.get("body") or "").strip()
    if not text:
        raise ValueError("notify.email requires non-empty 'text' (or 'body')")

    user = str(params.get("smtp_user") or ctx.secrets.get("SMTP_USER")).strip()
    password = str(params.get("smtp_password") or ctx.secrets.get("SMTP_PASSWORD")).strip()
    if password:
        ctx.secrets.redactor.register(password)
    to_addr = str(params.get("to") or ctx.secrets.get("NOTIFY_EMAIL_TO") or user).strip()
    host = str(params.get("smtp_host") or ctx.secrets.get("SMTP_HOST") or "smtp.gmail.com").strip()
    port = int(params.get("smtp_port") or ctx.secrets.get("SMTP_PORT") or "465")
    sender_name = str(params.get("sender_name") or "Arisu AI").strip()
    source_label = str(params.get("source_label") or "Arisu Flow").strip()
    footer_label = str(params.get("footer_label") or "Arisu Flow · Local/Actions").strip()
    timezone_name = str(params.get("timezone") or "Asia/Jakarta").strip()
    configured = bool(user and password and to_addr)

    if ctx.dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "channel": "email",
            "configured": configured,
            "to": to_addr or "<unset>",
            "subject": subject,
            "smtp_host": host,
            "smtp_port": port,
            "preview": text[:400],
        }
    if not configured:
        raise RuntimeError(
            "SMTP credentials missing: set SMTP_USER, SMTP_PASSWORD, and NOTIFY_EMAIL_TO"
        )
    return await asyncio.to_thread(
        _send_email_sync,
        host=host,
        port=port,
        user=user,
        password=password,
        to_addr=to_addr,
        subject=subject,
        text=text,
        sender_name=sender_name,
        source_label=source_label,
        footer_label=footer_label,
        timezone_name=timezone_name,
    )


async def notify_discord(params: dict[str, Any], ctx: ConnectorContext) -> dict[str, Any]:
    text = str(params.get("text") or params.get("content") or "").strip()
    if not text:
        raise ValueError("notify.discord requires non-empty 'text'")
    webhook_url = str(params.get("webhook_url") or ctx.secrets.get("DISCORD_WEBHOOK_URL")).strip()
    if webhook_url:
        ctx.secrets.redactor.register(webhook_url)
    configured = bool(webhook_url)

    if ctx.dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "channel": "discord",
            "configured": configured,
            "preview": text[:400],
        }
    if not configured:
        raise RuntimeError("Discord webhook missing: set webhook_url or DISCORD_WEBHOOK_URL")

    def _send() -> dict[str, Any]:
        payload: dict[str, Any] = {"content": text[:1950]}
        if params.get("username"):
            payload["username"] = str(params["username"])
        code, _ = _http_post_json(webhook_url, payload, timeout_s=20.0)
        if code >= 400:
            raise RuntimeError(f"Discord webhook returned HTTP {code}")
        return {"ok": True, "channel": "discord", "status_code": code}

    return await asyncio.to_thread(_send)


async def notify_ntfy(params: dict[str, Any], ctx: ConnectorContext) -> dict[str, Any]:
    text = str(params.get("text") or "").strip()
    if not text:
        raise ValueError("notify.ntfy requires non-empty 'text'")
    title = str(params.get("title") or "Arisu Flow").strip()
    topic = str(params.get("topic") or ctx.secrets.get("NTFY_TOPIC")).strip()
    server = str(
        params.get("server") or ctx.secrets.get("NTFY_SERVER") or "https://ntfy.sh"
    ).rstrip("/")
    configured = bool(topic)

    if ctx.dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "channel": "ntfy",
            "configured": configured,
            "title": title,
            "preview": text[:400],
        }
    if not configured:
        raise RuntimeError("ntfy topic missing: set topic or NTFY_TOPIC")

    def _send() -> dict[str, Any]:
        req = urllib.request.Request(
            f"{server}/{topic}",
            data=text.encode("utf-8"),
            headers={
                "Title": title.encode("ascii", "ignore").decode("ascii") or "Arisu Flow",
                "User-Agent": "Arisu-Flow/0.1",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20.0) as resp:
            code = int(getattr(resp, "status", 200))
            if code >= 400:
                raise RuntimeError(f"ntfy returned HTTP {code}")
            return {"ok": True, "channel": "ntfy", "status_code": code}

    return await asyncio.to_thread(_send)


async def notify_multi(params: dict[str, Any], ctx: ConnectorContext) -> dict[str, Any]:
    """Dispatch cleanly to every configured channel with per-channel graceful degradation."""
    subject = str(params.get("subject") or params.get("title") or "Arisu Flow Update").strip()
    text = str(params.get("text") or "").strip()
    if not text:
        raise ValueError("notify.multi requires non-empty 'text'")
    requested = params.get("channels") or ["telegram", "email", "ntfy"]
    if isinstance(requested, str):
        requested = [c.strip() for c in requested.split(",") if c.strip()]

    channel_checks = {
        "telegram": (
            bool(ctx.secrets.has("TELEGRAM_BOT_TOKEN") and ctx.secrets.has("TELEGRAM_CHAT_ID")),
            lambda: notify_telegram({"text": text}, ctx),
        ),
        "email": (
            bool(ctx.secrets.has("SMTP_USER") and ctx.secrets.has("SMTP_PASSWORD")),
            lambda: notify_email(
                {
                    "subject": subject,
                    "text": text,
                    "source_label": params.get("source_label", "Arisu Flow"),
                    "footer_label": params.get("footer_label", "Arisu Flow · Local/Actions"),
                },
                ctx,
            ),
        ),
        "discord": (
            bool(ctx.secrets.has("DISCORD_WEBHOOK_URL")),
            lambda: notify_discord({"text": text}, ctx),
        ),
        "ntfy": (
            bool(ctx.secrets.has("NTFY_TOPIC")),
            lambda: notify_ntfy({"title": subject, "text": text}, ctx),
        ),
    }

    sent: list[str] = []
    skipped: list[str] = []
    errors: dict[str, str] = {}
    details: dict[str, Any] = {}

    for ch in requested:
        entry = channel_checks.get(ch)
        if entry is None:
            errors[ch] = f"Unsupported channel: {ch}"
            continue
        is_configured, runner = entry
        if not is_configured and not ctx.dry_run:
            skipped.append(ch)
            continue
        try:
            res = await runner()
            details[ch] = res
            if is_configured or ctx.dry_run:
                sent.append(ch)
        except Exception as exc:
            errors[ch] = f"{type(exc).__name__}: {exc}"

    return {
        "ok": len(errors) == 0 or len(sent) > 0,
        "dry_run": ctx.dry_run,
        "sent": sent,
        "skipped_unconfigured": skipped,
        "errors": errors,
        "details": details,
    }


def register_notify_connectors(registry: ConnectorRegistry) -> None:
    registry.register(
        "notify.telegram",
        notify_telegram,
        mutating=True,
        description="Send message via Telegram Bot API (auto-chunked >3900 chars)",
    )
    registry.register(
        "notify.email",
        notify_email,
        mutating=True,
        description="Send plain + Arisu Moonlit Sapphire HTML email via SMTP SSL/STARTTLS",
    )
    registry.register(
        "notify.discord",
        notify_discord,
        mutating=True,
        description="Send message via Discord Webhook URL",
    )
    registry.register(
        "notify.ntfy",
        notify_ntfy,
        mutating=True,
        description="Send push notification via ntfy.sh or self-hosted ntfy",
    )
    registry.register(
        "notify.multi",
        notify_multi,
        mutating=True,
        description="Dispatch notification across configured channels with graceful degradation",
    )
