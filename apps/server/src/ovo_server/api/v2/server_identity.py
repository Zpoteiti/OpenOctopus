"""Public server-identity endpoints (no auth): key discovery + challenge signing.

Remote-control clients call these BEFORE opening the device WebSocket, so they
never send a token or pairing code to an impostor:

- ``GET  /api/v2/server/identity``           — public key + fingerprint + time.
- ``POST /api/v2/server/identity/challenge`` — sign a client-chosen nonce.

The signed message binds the nonce (fresh per request, stops replay), the
server time (clients reject ±300s) and the canonical host the client reached
us through (stops a proxy/host swap). Behind a reverse proxy the proxy MUST set
``X-Forwarded-Host`` to the public host; it is honoured only when strictly
valid, otherwise the request's own ``Host`` is signed.
"""

from __future__ import annotations

import re

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ovo_server.core.config import Settings, get_settings
from ovo_server.services.server_identity import get_server_identity

router = APIRouter(prefix="/server", tags=["server-identity"])

_NONCE_MIN = 16
_NONCE_MAX = 128
# Printable ASCII minus whitespace/control characters (0x21-0x7E).
_NONCE_RE = re.compile(r"[\x21-\x7e]+\Z")
# `host[:port]` — DNS names, IPv4 literals, or a bracketed IPv6 literal.
_HOST_RE = re.compile(
    r"(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?\Z"
)
_MAX_HOST_LENGTH = 253


class ChallengeRequest(BaseModel):
    """Client-chosen nonce. Strict: 16–128 printable ASCII chars, no whitespace."""

    model_config = ConfigDict(extra="forbid")

    nonce: str = Field(description="Random 16-128 printable ASCII characters")

    @field_validator("nonce")
    @classmethod
    def _validate_nonce(cls, value: str) -> str:
        if not (_NONCE_MIN <= len(value) <= _NONCE_MAX) or not _NONCE_RE.fullmatch(value):
            raise ValueError(
                "nonce must be 16-128 printable ASCII characters without whitespace"
            )
        return value


def canonical_host(request: Request) -> str:
    """The host bound into the signature.

    ``X-Forwarded-Host`` wins when present and strictly valid (a proxy in front
    of the app rewrites the ``Host`` header to its upstream address, so without
    it the client could never match). Anything malformed is ignored in favour of
    the request's own netloc — the server never signs attacker-shaped text.
    """
    forwarded = request.headers.get("x-forwarded-host")
    if forwarded is not None:
        candidate = forwarded.strip()
        if (
            candidate
            and len(candidate) <= _MAX_HOST_LENGTH
            and _HOST_RE.fullmatch(candidate) is not None
        ):
            return candidate
    return request.url.netloc.strip()


def _resolve_settings(request: Request) -> Settings:
    """Lifespan-installed settings, or the process-wide instance (bare test apps)."""
    settings = getattr(request.app.state, "settings", None)
    return settings if isinstance(settings, Settings) else get_settings()


@router.get("/identity")
async def get_identity(request: Request) -> JSONResponse:
    """Public key + fingerprint of this deployment (identical on every replica)."""
    return JSONResponse(
        get_server_identity(_resolve_settings(request)).public_info(),
        headers={"Cache-Control": "no-store"},
    )


@router.post("/identity/challenge")
async def create_challenge(payload: ChallengeRequest, request: Request) -> JSONResponse:
    """Sign ``ovo-server-identity-v1\\n{nonce}\\n{timestamp}\\n{host}``.

    Invalid nonces are rejected by the request model with HTTP 422; the nonce
    is echoed verbatim so the client can bind the signature to its request.
    """
    identity = get_server_identity(_resolve_settings(request))
    return JSONResponse(
        identity.sign_challenge(payload.nonce, canonical_host(request)),
        headers={"Cache-Control": "no-store"},
    )


__all__ = [
    "ChallengeRequest",
    "canonical_host",
    "get_identity",
    "create_challenge",
    "router",
]
