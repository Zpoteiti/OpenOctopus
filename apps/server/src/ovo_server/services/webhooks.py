"""Inbound webhook ingress: HMAC-SHA256 verification (Phase 2).

Design:

- The signing secret is AES-256-GCM encrypted at rest (``core.security``);
  ingress decrypts it in memory only, right before verification. Plaintext
  never appears in responses, logs or audit details.
- ``X-OvO-Signature`` carries ``sha256=<hex>`` or bare hex of
  ``HMAC-SHA256(secret, raw_body)``; comparison is constant-time.
- Valid signature -> 202 with a durable ``automation_runs`` row already queued
  and a JetStream job published (the agent wakes asynchronously); invalid or
  missing signature -> 401, nothing queued.
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.core.config import Settings
from ovo_server.core.security import decrypt_secret
from ovo_server.models import InboundWebhook

SIGNATURE_HEADER = "x-ovo-signature"
_SHA256_PREFIX = "sha256="


@dataclass(frozen=True)
class SignatureResult:
    """Verification outcome with the reason for failures (audit-friendly)."""

    valid: bool
    reason: str = ""


def compute_signature(secret: str, body: bytes) -> str:
    """The hex HMAC-SHA256 of ``body`` under ``secret`` (what clients send)."""
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def verify_signature(secret: str, body: bytes, signature_header: str | None) -> SignatureResult:
    """Constant-time verification of the ``X-OvO-Signature`` header."""
    if not signature_header:
        return SignatureResult(valid=False, reason="missing signature header")
    provided = signature_header.strip()
    if provided.lower().startswith(_SHA256_PREFIX):
        provided = provided[len(_SHA256_PREFIX):]
    provided = provided.strip().lower()
    if not provided:
        return SignatureResult(valid=False, reason="empty signature")
    expected = compute_signature(secret, body)
    if not hmac.compare_digest(expected, provided):
        return SignatureResult(valid=False, reason="signature mismatch")
    return SignatureResult(valid=True)


def hook_secret(webhook: InboundWebhook, settings: Settings) -> str:
    """Decrypt the stored signing secret (in memory only)."""
    return decrypt_secret(webhook.secret, settings)


async def load_enabled_hook(session: AsyncSession, hook_id: uuid.UUID) -> InboundWebhook | None:
    """Load an enabled hook; None when unknown or disabled."""
    hook = await session.get(InboundWebhook, hook_id)
    if hook is None or not hook.enabled:
        return None
    return hook
