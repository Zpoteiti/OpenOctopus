"""Authentication and secrets primitives.

Design rules (Phase 1 iron laws):

- Passwords: Argon2id via ``argon2-cffi`` (memory-hard, salt per hash).
- JWT: HS256 via ``PyJWT``; secret shared across replicas via ``OVO_JWT_SECRET``.
- PATs: opaque ``ovo_pat_<48 hex>`` strings; only the SHA-256 hash is stored,
  so a database leak never exposes usable tokens.
- Model API keys: AES-256-GCM (``cryptography``) at rest. The plaintext key is
  decrypted in memory only, right before model construction, and never appears
  in API responses, logs or audit details.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import UTC, datetime
from typing import Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ovo_server.core.config import Settings

# Argon2id parameters (OWASP-recommended baseline).
_PASSWORD_HASHER = PasswordHasher(time_cost=2, memory_cost=19 * 1024, parallelism=1)

# AES-GCM constants.
_AES_KEY_BYTES = 32
_AES_NONCE_BYTES = 12
# Version prefix so the stored format can evolve without ambiguity.
_CIPHERTEXT_VERSION = "v1"


# -- passwords ---------------------------------------------------------------


def hash_password(plaintext: str) -> str:
    """Hash a password with Argon2id (salt embedded in the hash)."""
    return _PASSWORD_HASHER.hash(plaintext)


def verify_password(password_hash: str, plaintext: str) -> bool:
    """Constant-time password verification; never raises on mismatch."""
    try:
        return _PASSWORD_HASHER.verify(password_hash, plaintext)
    except VerifyMismatchError:
        return False


# -- JWT ----------------------------------------------------------------------


def create_access_token(
    user_id: uuid.UUID, email: str, settings: Settings, *, token_version: int = 0
) -> str:
    """Issue an HS256 access token bound to a user id + email.

    ``tv`` carries the user's ``token_version``: a password reset bumps it, so
    every previously issued JWT fails the mismatch check in ``deps.resolve_identity``.
    """
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "sub": str(user_id),
        "email": email,
        "iat": int(now.timestamp()),
        "exp": int(now.timestamp()) + settings.jwt_ttl_seconds,
        "type": "access",
        "tv": token_version,
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm="HS256")


def decode_access_token(token: str, settings: Settings) -> dict[str, Any]:
    """Decode + verify an access token; raises ``jwt.PyJWTError`` on failure."""
    return jwt.decode(token, settings.jwt_secret, algorithms=["HS256"])


def create_signed_token(payload: dict[str, Any], settings: Settings, ttl_seconds: int) -> str:
    """Mint a generic HS256 JWT (e.g. short-lived OAuth ``type="oauth_state"``)."""
    now = datetime.now(UTC)
    claims: dict[str, Any] = dict(payload)
    claims.setdefault("iat", int(now.timestamp()))
    claims["exp"] = int(now.timestamp()) + ttl_seconds
    return jwt.encode(claims, settings.jwt_secret, algorithm="HS256")


def decode_signed_token(token: str, settings: Settings) -> dict[str, Any]:
    """Decode + verify a generic HS256 JWT; raises ``jwt.PyJWTError`` on failure."""
    return jwt.decode(token, settings.jwt_secret, algorithms=["HS256"])


# -- personal access tokens -----------------------------------------------------


def generate_pat(prefix: str) -> tuple[str, str]:
    """Create a PAT; returns ``(plaintext_token, sha256_hash_to_store)``.

    The plaintext is shown exactly once (at creation) and is never persisted.
    """
    plaintext = prefix + secrets.token_hex(24)
    return plaintext, hash_token(plaintext)


def hash_token(plaintext: str) -> str:
    """SHA-256 hex digest of a token (the only form stored in ``api_tokens``)."""
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


# -- AES-256-GCM static encryption for model API keys ---------------------------


def _aes_key(settings: Settings) -> bytes:
    """Resolve the 32-byte AES key from ``OVO_MODEL_SECRET_KEY``.

    When unset, a deterministic local-dev key is derived so tests and single
    machine deployments work with zero configuration. Production should always
    provide an explicit secret (>= 32 characters recommended).
    """
    raw = settings.model_secret_key or "ovo-v2-local-dev-model-secret-key"
    return hashlib.sha256(raw.encode("utf-8")).digest()


def encrypt_secret(plaintext: str, settings: Settings) -> str:
    """Encrypt a secret; returns ``v1:<base64(nonce || ciphertext || tag)>``."""
    if not plaintext:
        return plaintext
    nonce = secrets.token_bytes(_AES_NONCE_BYTES)
    ciphertext = AESGCM(_aes_key(settings)).encrypt(nonce, plaintext.encode("utf-8"), None)
    return _CIPHERTEXT_VERSION + ":" + _b64encode(nonce + ciphertext)


def decrypt_secret(stored: str, settings: Settings) -> str:
    """Decrypt ``encrypt_secret`` output; passthrough for empty/unversioned."""
    if not stored:
        return stored
    if not stored.startswith(_CIPHERTEXT_VERSION + ":"):
        # Legacy/unencrypted value: return as-is (defensive migration path).
        return stored
    blob = _b64decode(stored[len(_CIPHERTEXT_VERSION) + 1 :])
    nonce, ciphertext = blob[:_AES_NONCE_BYTES], blob[_AES_NONCE_BYTES:]
    return AESGCM(_aes_key(settings)).decrypt(nonce, ciphertext, None).decode("utf-8")


def mask_secret(plaintext: str) -> str:
    """Display form for API responses: ``sk-…last4`` (never the plaintext)."""
    if not plaintext:
        return ""
    tail = plaintext[-4:]
    return f"••••{tail}"


# -- internal helpers -----------------------------------------------------------


def _b64encode(data: bytes) -> str:
    import base64

    return base64.b64encode(data).decode("ascii")


def _b64decode(data: str) -> bytes:
    import base64

    return base64.b64decode(data)
