"""Outbound account email for verification and password reset."""

from __future__ import annotations

import asyncio
import smtplib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from email.message import EmailMessage
from urllib.parse import quote

import httpx

from openctopus_server.config import Settings, get_settings

Sender = Callable[[str, str, str, str], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class EmailPayload:
    subject: str
    text: str
    html: str


# Test seam: tests replace this with a local capture function.
_SENDER: Sender | None = None


def email_enabled() -> bool:
    return get_settings().email_provider != "none"


async def send_email(to: str, payload: EmailPayload) -> None:
    if not email_enabled():
        return
    if _SENDER is not None:
        await _SENDER(to, payload.subject, payload.text, payload.html)
        return
    settings = get_settings()
    if settings.email_provider == "resend":
        await _send_resend(settings, to, payload)
    elif settings.email_provider == "smtp":
        await _send_smtp(settings, to, payload)


def verification_email(public_base_url: str, token: str) -> EmailPayload:
    link = f"{public_base_url.rstrip('/')}/verify-email?token={quote(token)}"
    return EmailPayload(
        subject="Verify your OpenOctopus email",
        text=(
            "Verify your OpenOctopus email\n\n"
            f"{link}\n\n"
            "This link expires in 24 hours. If you did not create an account, ignore this email."
        ),
        html=(
            "<p>Verify your OpenOctopus email</p>"
            f'<p><a href="{link}">Verify email</a></p>'
            "<p>This link expires in 24 hours. If you did not create an account, ignore this email.</p>"
        ),
    )


def password_reset_email(public_base_url: str, token: str) -> EmailPayload:
    link = f"{public_base_url.rstrip('/')}/reset-password?token={quote(token)}"
    return EmailPayload(
        subject="Reset your OpenOctopus password",
        text=(
            "Reset your OpenOctopus password\n\n"
            f"{link}\n\n"
            "This link expires in 30 minutes. If you did not request a reset, ignore this email."
        ),
        html=(
            "<p>Reset your OpenOctopus password</p>"
            f'<p><a href="{link}">Choose a new password</a></p>'
            "<p>This link expires in 30 minutes. If you did not request a reset, ignore this email.</p>"
        ),
    )


async def _send_resend(settings: Settings, to: str, payload: EmailPayload) -> None:
    assert settings.email_from is not None
    assert settings.resend_api_key is not None
    async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
        response = await client.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {settings.resend_api_key.get_secret_value()}",
            },
            json={
                "from": settings.email_from,
                "to": [to],
                "subject": payload.subject,
                "text": payload.text,
                "html": payload.html,
            },
        )
        response.raise_for_status()


async def _send_smtp(settings: Settings, to: str, payload: EmailPayload) -> None:
    await asyncio.to_thread(_smtp_send_blocking, settings, to, payload)


def _smtp_send_blocking(settings: Settings, to: str, payload: EmailPayload) -> None:
    assert settings.email_from is not None
    assert settings.smtp_host is not None
    message = EmailMessage()
    message["From"] = settings.email_from
    message["To"] = to
    message["Subject"] = payload.subject
    message.set_content(payload.text)
    message.add_alternative(payload.html, subtype="html")

    if settings.smtp_port == 465:
        server: smtplib.SMTP = smtplib.SMTP_SSL(
            settings.smtp_host, settings.smtp_port, timeout=10
        )
    else:
        server = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10)
    with server:
        if settings.smtp_port != 465 and settings.smtp_use_tls:
            server.starttls()
        if settings.smtp_username:
            password = (
                settings.smtp_password.get_secret_value()
                if settings.smtp_password is not None
                else ""
            )
            server.login(settings.smtp_username, password)
        server.send_message(message)
