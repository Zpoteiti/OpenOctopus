"""Optional Cloudflare Turnstile verification for public email/signup endpoints.

Disabled (no-op) unless BOTH ``OVO_TURNSTILE_SITE_KEY`` and
``OVO_TURNSTILE_SECRET_KEY`` are non-empty. When enabled it fails closed on
any missing/invalid token, hostname/action mismatch, or upstream failure.

Test seam: ``set_turnstile_verifier(hook)`` installs a process-wide async
callable ``(settings, token, remote_ip) -> result_dict`` so tests never hit
the network (mirrors ``email_service.set_email_sender``).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import HTTPException, Request, status

from ovo_server.core.config import Settings

logger = logging.getLogger(__name__)

SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
MAX_TOKEN_LENGTH = 2048
SITEVERIFY_TIMEOUT_SECONDS = 10.0

VerifierHook = Callable[[Settings, str, str | None], Awaitable[dict[str, Any]]]

# Process-wide test seam (None in production).
_VERIFIER: VerifierHook | None = None


def set_turnstile_verifier(verifier: VerifierHook | None) -> None:
    """Install/clear the test verifier hook (None restores real siteverify)."""
    global _VERIFIER
    _VERIFIER = verifier


def turnstile_enabled(settings: Settings) -> bool:
    """True only when both the site key and secret key are configured."""
    return bool(settings.turnstile_site_key.strip() and settings.turnstile_secret_key.strip())


def _expected_hostnames(settings: Settings) -> set[str]:
    return {
        item.strip().lower()
        for item in settings.turnstile_hostnames.split(",")
        if item.strip()
    }


def _client_ip(request: Request) -> str | None:
    """Best-effort client IP from Cloudflare/proxy headers, then the socket."""
    for header in ("cf-connecting-ip", "x-forwarded-for"):
        raw = request.headers.get(header)
        if raw:
            candidate = raw.split(",", 1)[0].strip()
            if candidate:
                return candidate
    if request.client is not None and request.client.host:
        return request.client.host
    return None


def _fail(reason: str) -> HTTPException:
    # Never include the secret or token in logs or client responses.
    logger.warning("turnstile verification failed: %s", reason)
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "error": "turnstile_failed",
            "message": "Human verification failed. Please try again.",
        },
    )


async def _siteverify(settings: Settings, token: str, remote_ip: str | None) -> dict[str, Any]:
    if _VERIFIER is not None:
        return await _VERIFIER(settings, token, remote_ip)
    form = {
        "secret": settings.turnstile_secret_key.strip(),
        "response": token,
    }
    if remote_ip:
        form["remoteip"] = remote_ip
    from ovo_server.core.http import get_http_client

    client = get_http_client()
    response = await client.post(SITEVERIFY_URL, data=form, timeout=SITEVERIFY_TIMEOUT_SECONDS)
    if not response.is_success:
        raise RuntimeError(f"siteverify returned HTTP {response.status_code}")
    payload: Any = response.json()
    if not isinstance(payload, dict):
        raise ValueError("siteverify returned a non-object JSON payload")
    return payload


async def verify_turnstile_token(
    request: Request,
    settings: Settings,
    token: str,
    *,
    expected_action: str,
) -> None:
    """Verify a Turnstile token or raise HTTP 403 ``turnstile_failed``.

    No-op when Turnstile is disabled (keys empty). Fails closed when enabled.
    """
    if not turnstile_enabled(settings):
        return

    if not isinstance(token, str) or not token.strip() or len(token) > MAX_TOKEN_LENGTH:
        raise _fail("missing or invalid token")

    expected_hostnames = _expected_hostnames(settings)
    if not expected_hostnames:
        raise _fail("empty hostname allowlist")

    remote_ip = _client_ip(request)
    try:
        result = await _siteverify(settings, token, remote_ip)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — fail closed on any transport error
        logger.warning("turnstile siteverify error: %s", exc.__class__.__name__)
        raise _fail("upstream error") from None

    if result.get("success") is not True:
        raise _fail("verification rejected")
    if result.get("action") != expected_action:
        raise _fail("action mismatch")
    hostname = result.get("hostname")
    if not isinstance(hostname, str) or hostname.strip().lower() not in expected_hostnames:
        raise _fail("hostname mismatch")
