"""Server identity — Ed25519 challenge/response signing (M4 security baseline).

Remote-control clients (desktop, headless CLI) must prove they are talking to
THEIR server before the device WebSocket sends a token or pairing code. This
module gives every replica the same signing key:

- **Derived (default)**: an HKDF-SHA256 derivation from the replica-shared root
  secret (``settings.secret_key``), domain-separated with a fixed salt/info.
  Stateless and replica-consistent — no key material is stored anywhere and
  every replica derives the identical keypair from the same configuration.
- **Pinned (override)**: ``OVO_SERVER_IDENTITY_KEY_B64`` — a raw 32-byte
  Ed25519 seed in standard base64. Use it when the identity key must survive a
  rotation of the root secret (rotating the root secret rotates a derived key,
  and every pinned client will then refuse to connect — by design).

The private key never leaves this process; only the raw public key, its
fingerprint and signatures are exposed.
"""

from __future__ import annotations

import base64
import hashlib
import re
import time
from functools import lru_cache
from typing import Any, ClassVar

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from ovo_server.core.config import Settings

#: Signature algorithm advertised to clients (never negotiated).
ALGORITHM = "ed25519"

#: Protocol version bound into the signed message AND used as the HKDF salt, so
#: a key derived for one purpose can never be confused with another derivation.
IDENTITY_CONTEXT = "ovo-server-identity-v1"

_KEY_BYTES = 32
_HKDF_INFO = b"ed25519-keypair"
#: Standard (not url-safe) base64, optional padding — the only accepted encoding
#: for the ``OVO_SERVER_IDENTITY_KEY_B64`` seed override.
_B64_RE = re.compile(r"[A-Za-z0-9+/]+={0,2}\Z")


class ServerIdentityKeyError(ValueError):
    """The configured identity seed override is malformed (clear, actionable)."""


def compute_fingerprint(public_key_bytes: bytes) -> str:
    """Human-readable ``OVO-XXXX-XXXX-XXXX-XXXX`` fingerprint of a public key.

    First 8 bytes of SHA-256 over the raw 32-byte key, uppercase hex, grouped
    4-4-4-4. Mirrored byte-for-byte by ``packages/device-agent/src/server-trust.ts``.
    """
    digest = hashlib.sha256(public_key_bytes).hexdigest().upper()[:16]
    return "OVO-" + "-".join(digest[index : index + 4] for index in range(0, 16, 4))


def challenge_message(nonce: str, timestamp: int, host: str) -> bytes:
    """The exact bytes signed by the server and verified by the client."""
    return f"{IDENTITY_CONTEXT}\n{nonce}\n{timestamp}\n{host}".encode()


def decode_seed_b64(value: str) -> bytes:
    """Decode a raw Ed25519 seed given in standard base64.

    Raises :class:`ServerIdentityKeyError` (a ``ValueError``) with a clear
    message unless ``value`` is standard base64 decoding to exactly 32 bytes.
    """
    cleaned = value.strip()
    if not _B64_RE.fullmatch(cleaned):
        raise ServerIdentityKeyError(
            "OVO_SERVER_IDENTITY_KEY_B64 must be standard base64 "
            "(letters, digits, '+', '/', optional padding)"
        )
    seed = base64.b64decode(cleaned, validate=True)
    if len(seed) != _KEY_BYTES:
        raise ServerIdentityKeyError(
            "OVO_SERVER_IDENTITY_KEY_B64 must decode to exactly "
            f"{_KEY_BYTES} bytes (Ed25519 seed); got {len(seed)}"
        )
    return seed


@lru_cache(maxsize=8)
def _identity_for(secret: str, override_b64: str | None) -> ServerIdentity:
    if override_b64:
        seed = decode_seed_b64(override_b64)
    else:
        seed = HKDF(
            algorithm=hashes.SHA256(),
            length=_KEY_BYTES,
            salt=IDENTITY_CONTEXT.encode("utf-8"),
            info=_HKDF_INFO,
        ).derive(secret.encode("utf-8"))
    return ServerIdentity(Ed25519PrivateKey.from_private_bytes(seed))


class ServerIdentity:
    """Replica-consistent Ed25519 signer for device identity challenges."""

    #: Advertised algorithm tag (``"ed25519"``).
    algorithm: ClassVar[str] = ALGORITHM

    #: Raw 32-byte Ed25519 public key (what clients pin).
    public_key_bytes: bytes
    #: Standard base64 of :attr:`public_key_bytes`.
    public_key_b64: str
    #: ``OVO-XXXX-XXXX-XXXX-XXXX`` fingerprint shown to humans.
    fingerprint: str

    def __init__(self, private_key: Ed25519PrivateKey) -> None:
        self._private_key = private_key
        self.public_key_bytes = private_key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        self.public_key_b64 = base64.b64encode(self.public_key_bytes).decode("ascii")
        self.fingerprint = compute_fingerprint(self.public_key_bytes)

    @classmethod
    def from_settings(cls, settings: Settings) -> ServerIdentity:
        """Derive the identity from settings (cached per secret/override pair)."""
        override = (settings.server_identity_key_b64 or "").strip() or None
        return _identity_for(settings.secret_key, override)

    def sign_challenge(
        self, nonce: str, host: str, timestamp: int | None = None
    ) -> dict[str, Any]:
        """Sign ``"ovo-server-identity-v1\\n{nonce}\\n{timestamp}\\n{host}"``.

        ``timestamp`` is Unix seconds (now when omitted); clients reject any
        response older/newer than 300s, which blocks replay of a captured
        response against a fresh nonce-less request.
        """
        ts = int(time.time()) if timestamp is None else int(timestamp)
        signature = self._private_key.sign(challenge_message(nonce, ts, host))
        return {
            "algorithm": ALGORITHM,
            "public_key_b64": self.public_key_b64,
            "fingerprint": self.fingerprint,
            "nonce": nonce,
            "timestamp": ts,
            "host": host,
            "signature_b64": base64.b64encode(signature).decode("ascii"),
        }

    def public_info(self) -> dict[str, Any]:
        """Public descriptor (no signature): algorithm, key, fingerprint, time."""
        return {
            "algorithm": ALGORITHM,
            "public_key_b64": self.public_key_b64,
            "fingerprint": self.fingerprint,
            "server_time": int(time.time()),
        }


def get_server_identity(settings: Settings) -> ServerIdentity:
    """Convenience accessor used by the API layer."""
    return ServerIdentity.from_settings(settings)
