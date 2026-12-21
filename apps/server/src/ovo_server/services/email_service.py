"""Async email delivery (Step 7): verification, password reset, OAuth linking.

Providers: ``none`` (no-op + warning log), ``smtp`` (stdlib ``smtplib`` via
``asyncio.to_thread`` — port 465 uses implicit SSL, other ports use STARTTLS
when ``smtp_use_tls``), ``resend`` (Resend HTTP API via ``httpx``).

Every template links into the HashRouter UI
(``{public_base_url}/#/...``) with URL-encoded tokens and HTML-escaped text.

Test seam: ``set_email_sender(hook)`` installs a process-wide async callable
``(settings, to, subject, html) -> None``; while installed it makes
``email_enabled`` True and intercepts every send without any network.
"""

from __future__ import annotations

import asyncio
import html
import logging
import smtplib
from collections.abc import Awaitable, Callable
from email.message import EmailMessage
from urllib.parse import quote

import httpx

from ovo_server.core.config import Settings

logger = logging.getLogger(__name__)

SenderHook = Callable[[Settings, str, str, str], Awaitable[None]]

# Process-wide test seam (None in production).
_SENDER: SenderHook | None = None

RESEND_API_URL = "https://api.resend.com/emails"
SMTP_SSL_PORT = 465


def set_email_sender(sender: SenderHook | None) -> None:
    """Install/clear the test sender hook (None restores real providers)."""
    global _SENDER
    _SENDER = sender


def email_enabled(settings: Settings) -> bool:
    """True when an email can actually be delivered right now."""
    if _SENDER is not None:
        return True
    if settings.email_provider == "smtp":
        return bool(settings.smtp_host)
    if settings.email_provider == "resend":
        return bool(settings.resend_api_key)
    return False


async def send_email(settings: Settings, *, to: str, subject: str, html_body: str) -> bool:
    """Deliver one HTML email; returns True on success, logs and returns False on failure.

    Never raises for provider misconfiguration or transport errors — callers
    treat delivery as best-effort and never leak delivery state to clients.
    """
    try:
        if _SENDER is not None:
            await _SENDER(settings, to, subject, html_body)
            return True
        if not email_enabled(settings):
            logger.warning(
                "email delivery disabled (email_provider=%r) — dropping email to %s",
                settings.email_provider,
                to,
            )
            return False
        if settings.email_provider == "smtp":
            await asyncio.to_thread(_send_smtp, settings, to, subject, html_body)
            return True
        if settings.email_provider == "resend":
            await _send_resend(settings, to, subject, html_body)
            return True
        logger.warning(
            "unknown email_provider %r — dropping email to %s",
            settings.email_provider,
            to,
        )
        return False
    except Exception as exc:  # noqa: BLE001 — delivery is best-effort
        logger.warning("email delivery to %s failed: %s", to, exc)
        return False


def _send_smtp(settings: Settings, to: str, subject: str, html_body: str) -> None:
    """Blocking SMTP send (runs inside ``asyncio.to_thread``)."""
    message = EmailMessage()
    message["From"] = settings.email_from
    message["To"] = to
    message["Subject"] = subject
    message.set_content(html_body, subtype="html")

    if settings.smtp_port == SMTP_SSL_PORT:
        with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=30) as smtp:
            if settings.smtp_user:
                smtp.login(settings.smtp_user, settings.smtp_password)
            smtp.send_message(message)
        return

    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as smtp:
        if settings.smtp_use_tls:
            smtp.starttls()
        if settings.smtp_user:
            smtp.login(settings.smtp_user, settings.smtp_password)
        smtp.send_message(message)


async def _send_resend(settings: Settings, to: str, subject: str, html_body: str) -> None:
    """Deliver through the Resend HTTP API."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.post(
            RESEND_API_URL,
            headers={"Authorization": f"Bearer {settings.resend_api_key}"},
            json={
                "from": settings.email_from,
                "to": [to],
                "subject": subject,
                "html": html_body,
            },
        )
        response.raise_for_status()


# -- templates (HashRouter links, URL-encoded tokens, escaped HTML) ----------------


def _base(settings: Settings) -> str:
    return settings.public_base_url.rstrip("/")


def verify_email_link(settings: Settings, token: str) -> str:
    return f"{_base(settings)}/#/verify-email?token={quote(token, safe='')}"


def reset_password_link(settings: Settings, token: str) -> str:
    return f"{_base(settings)}/#/reset-password?token={quote(token, safe='')}"


def oauth_complete_link(settings: Settings, token: str) -> str:
    return f"{_base(settings)}/#/oauth/complete?link_token={quote(token, safe='')}"


def _page(title: str, heading: str, body: str) -> str:
    return (
        "<!doctype html>"
        "<html><head>"
        f"<title>{html.escape(title)}</title>"
        "</head><body>"
        f"<h1>{html.escape(heading)}</h1>"
        f"{body}"
        "<hr><p><small>The OpenOctopus team</small></p>"
        "</body></html>"
    )


def render_register_otp_email(
    settings: Settings, *, email: str, code: str
) -> tuple[str, str]:
    """Returns ``(subject, html_body)`` for the 6-digit registration OTP email."""
    del settings  # reserved for future branding customization
    subject = "Your OpenOctopus verification code"
    escaped_code = html.escape(code)
    body = (
        f"<p>Hi {html.escape(email)},</p>"
        "<p>Use the verification code below to finish creating your OpenOctopus account:</p>"
        '<p style="font-size:28px;font-weight:700;letter-spacing:6px;'
        'font-family:ui-monospace,SFMono-Regular,Menlo,monospace;'
        'padding:12px 16px;background:#f4f4f5;border-radius:8px;display:inline-block;">'
        f"{escaped_code}</p>"
        "<p>This code expires in 10 minutes. If you did not request it, ignore this email.</p>"
    )
    return subject, _page(subject, "Verify your email", body)


def render_change_email_otp_email(
    settings: Settings, *, new_email: str, code: str
) -> tuple[str, str]:
    """Returns ``(subject, html_body)`` for the 6-digit email-change OTP."""
    del settings  # reserved for future branding customization
    subject = "Confirm your new OpenOctopus email"
    escaped_code = html.escape(code)
    body = (
        f"<p>Hi {html.escape(new_email)},</p>"
        "<p>Use the verification code below to confirm changing your OpenOctopus email:</p>"
        '<p style="font-size:28px;font-weight:700;letter-spacing:6px;'
        'font-family:ui-monospace,SFMono-Regular,Menlo,monospace;'
        'padding:12px 16px;background:#f4f4f5;border-radius:8px;display:inline-block;">'
        f"{escaped_code}</p>"
        "<p>This code expires in 10 minutes. If you did not request this change, ignore it.</p>"
    )
    return subject, _page(subject, "Confirm your new email", body)


def render_verify_email(
    settings: Settings, *, email: str, display_name: str, token: str
) -> tuple[str, str]:
    """Returns ``(subject, html_body)`` for the email-verification message."""
    link = verify_email_link(settings, token)
    subject = "Verify your OpenOctopus email"
    body = (
        f"<p>Hi {html.escape(display_name or email)},</p>"
        f'<p><a href="{link}">Verify your email address</a></p>'
        "<p>This link expires in 24 hours. If you did not request it, ignore this email.</p>"
    )
    return subject, _page(subject, "Verify your email", body)


def render_reset_password(
    settings: Settings, *, email: str, display_name: str, token: str
) -> tuple[str, str]:
    """Returns ``(subject, html_body)`` for the password-reset message."""
    link = reset_password_link(settings, token)
    subject = "Reset your OpenOctopus password"
    body = (
        f"<p>Hi {html.escape(display_name or email)},</p>"
        f'<p><a href="{link}">Choose a new password</a></p>'
        "<p>This link expires in 30 minutes and can be used once. Resetting also "
        "signs out every other session and revokes active API tokens.</p>"
    )
    return subject, _page(subject, "Reset your password", body)


def render_oauth_link_email(
    settings: Settings, *, email: str, display_name: str, token: str
) -> tuple[str, str]:
    """Returns ``(subject, html_body)`` for the OAuth email-linking message."""
    link = oauth_complete_link(settings, token)
    subject = "Confirm your email to link your account"
    body = (
        f"<p>Hi {html.escape(display_name or email)},</p>"
        f'<p><a href="{link}">Confirm {html.escape(email)} and finish linking</a></p>'
        "<p>This link expires in 30 minutes and can be used once.</p>"
    )
    return subject, _page(subject, "Confirm your email", body)
