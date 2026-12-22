"""Server identity (M4): deterministic key derivation, override validation and the
public identity/challenge endpoints (Ed25519 signatures verified independently).
"""

from __future__ import annotations

import base64
import hashlib
import re
import time

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from ovo_server.core.config import Settings
from ovo_server.services.server_identity import (
    IDENTITY_CONTEXT,
    ServerIdentity,
    ServerIdentityKeyError,
    challenge_message,
    compute_fingerprint,
    get_server_identity,
)

NONCE = "0123456789abcdef0123456789abcdef"
FINGERPRINT_RE = re.compile(r"OVO-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}\Z")


def _raw_public_key(private_key: Ed25519PrivateKey) -> bytes:
    return private_key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )


def _verify(public_key_b64: str, message: bytes, signature_b64: str) -> None:
    """Independent verification with the raw cryptography primitives."""
    key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key_b64))
    key.verify(base64.b64decode(signature_b64), message)


# -- key derivation ---------------------------------------------------------------


def test_derivation_is_deterministic_and_replica_consistent() -> None:
    first = ServerIdentity.from_settings(Settings(jwt_secret="shared-root-secret-x" * 2))
    second = ServerIdentity.from_settings(Settings(jwt_secret="shared-root-secret-x" * 2))
    assert first.public_key_bytes == second.public_key_bytes
    assert first.public_key_b64 == second.public_key_b64
    assert first.fingerprint == second.fingerprint

    other = ServerIdentity.from_settings(Settings(jwt_secret="a-different-secret" * 3))
    assert other.public_key_bytes != first.public_key_bytes


def test_derivation_matches_the_specified_hkdf_exactly() -> None:
    secret = "hkdf-spec-secret"
    identity = ServerIdentity.from_settings(Settings(jwt_secret=secret))
    seed = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"ovo-server-identity-v1",
        info=b"ed25519-keypair",
    ).derive(secret.encode("utf-8"))
    assert len(seed) == 32
    expected = _raw_public_key(Ed25519PrivateKey.from_private_bytes(seed))
    assert identity.public_key_bytes == expected
    # The seed itself is never exposed: only the public half leaves the object.
    assert identity.public_key_bytes != seed


def test_env_override_replaces_the_derived_key() -> None:
    seed = bytes(range(32))
    override = base64.b64encode(seed).decode("ascii")
    settings = Settings(jwt_secret="whatever-root-secret", server_identity_key_b64=override)
    identity = ServerIdentity.from_settings(settings)
    assert identity.public_key_bytes == _raw_public_key(
        Ed25519PrivateKey.from_private_bytes(seed)
    )
    derived = ServerIdentity.from_settings(Settings(jwt_secret="whatever-root-secret"))
    assert identity.public_key_bytes != derived.public_key_bytes
    # An empty override means "not set" (e.g. an empty env var).
    blank = Settings(jwt_secret="whatever-root-secret", server_identity_key_b64="")
    assert ServerIdentity.from_settings(blank).public_key_bytes == derived.public_key_bytes


@pytest.mark.parametrize(
    "override",
    [
        base64.b64encode(b"too-short").decode("ascii"),  # 9 bytes
        base64.b64encode(bytes(31)).decode("ascii"),  # 31 bytes
        base64.b64encode(bytes(33)).decode("ascii"),  # 33 bytes
        "not base64 !!",  # non-alphabet characters
        # url-safe alphabet ('-'/'_' instead of '+'/'/') is not accepted
        base64.urlsafe_b64encode(bytes([0xFB, 0xFF]) * 16).decode("ascii"),
    ],
)
def test_invalid_override_raises_a_clear_value_error(override: str) -> None:
    settings = Settings(jwt_secret="whatever-root-secret")
    settings.server_identity_key_b64 = override
    with pytest.raises(ValueError, match="OVO_SERVER_IDENTITY_KEY_B64"):
        ServerIdentity.from_settings(settings)
    with pytest.raises(ServerIdentityKeyError):
        ServerIdentity.from_settings(settings)


def test_fingerprint_format() -> None:
    key = bytes(range(32))
    fingerprint = compute_fingerprint(key)
    assert FINGERPRINT_RE.fullmatch(fingerprint)
    assert fingerprint == "OVO-" + "-".join(
        hashlib.sha256(key).hexdigest().upper()[:16][i : i + 4] for i in range(0, 16, 4)
    )
    assert compute_fingerprint(bytes(32)) != fingerprint


def test_challenge_message_is_exact_and_stable() -> None:
    assert challenge_message(NONCE, 1700000000, "cloud.example.com") == (
        b"ovo-server-identity-v1\n0123456789abcdef0123456789abcdef\n1700000000\ncloud.example.com"
    )
    assert IDENTITY_CONTEXT == "ovo-server-identity-v1"


def test_sign_challenge_returns_the_full_envelope() -> None:
    identity = ServerIdentity.from_settings(Settings(jwt_secret="envelope-secret"))
    signed = identity.sign_challenge(NONCE, "cloud.example.com", timestamp=1700000000)
    assert set(signed) == {
        "algorithm",
        "public_key_b64",
        "fingerprint",
        "nonce",
        "timestamp",
        "host",
        "signature_b64",
    }
    assert signed["algorithm"] == "ed25519"
    assert identity.algorithm == "ed25519"
    assert signed["public_key_b64"] == identity.public_key_b64
    assert signed["fingerprint"] == identity.fingerprint
    assert signed["nonce"] == NONCE
    assert signed["timestamp"] == 1700000000
    assert signed["host"] == "cloud.example.com"
    _verify(
        signed["public_key_b64"],
        b"ovo-server-identity-v1\n0123456789abcdef0123456789abcdef\n1700000000\ncloud.example.com",
        signed["signature_b64"],
    )
    # Default timestamp = now (Unix seconds).
    assert abs(identity.sign_challenge(NONCE, "h")["timestamp"] - time.time()) < 5


# -- HTTP endpoints (real uvicorn server, session-scoped) ----------------------------


async def test_get_identity(api_client: httpx.AsyncClient, settings: Settings) -> None:
    response = await api_client.get("/api/v2/server/identity")
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"algorithm", "public_key_b64", "fingerprint", "server_time"}
    assert body["algorithm"] == "ed25519"
    assert FINGERPRINT_RE.fullmatch(body["fingerprint"])
    assert len(base64.b64decode(body["public_key_b64"])) == 32
    assert abs(body["server_time"] - time.time()) < 5
    assert response.headers["cache-control"] == "no-store"

    expected = get_server_identity(settings)
    assert body["public_key_b64"] == expected.public_key_b64
    assert body["fingerprint"] == expected.fingerprint
    # No authentication required and nothing secret leaks.
    assert "signature" not in body
    assert "private" not in response.text.lower()


async def test_challenge_returns_a_verifiable_signature(api_client: httpx.AsyncClient) -> None:
    response = await api_client.post(
        "/api/v2/server/identity/challenge", json={"nonce": NONCE}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["algorithm"] == "ed25519"
    assert body["nonce"] == NONCE
    assert body["host"] == api_client.base_url.netloc.decode()  # no proxy header -> own host
    assert abs(body["timestamp"] - time.time()) <= 5

    message = f"{IDENTITY_CONTEXT}\n{NONCE}\n{body['timestamp']}\n{body['host']}"
    _verify(body["public_key_b64"], message.encode("utf-8"), body["signature_b64"])
    assert body["fingerprint"] == compute_fingerprint(base64.b64decode(body["public_key_b64"]))

    # The identity endpoint advertises the SAME key that signed the challenge.
    advertised = (await api_client.get("/api/v2/server/identity")).json()
    assert advertised["public_key_b64"] == body["public_key_b64"]


@pytest.mark.parametrize(
    "payload",
    [
        {},  # missing
        {"nonce": "short"},  # < 16 chars
        {"nonce": "x" * 129},  # > 128 chars
        {"nonce": "has space in it and is long enough"},  # whitespace
        {"nonce": "valid-nonce-but\r\ninjected"},  # CR/LF
        {"nonce": "unicode-✓-is-not-ascii-here"},  # non-ASCII
        {"nonce": 12345678901234567890123456789012},  # not a string
        {"nonce": NONCE, "host": "evil"},  # unknown field
    ],
)
async def test_challenge_rejects_invalid_nonces(
    api_client: httpx.AsyncClient, payload: dict[str, object]
) -> None:
    response = await api_client.post("/api/v2/server/identity/challenge", json=payload)
    assert response.status_code == 422, response.text
    assert "signature_b64" not in response.text


async def test_challenge_accepts_boundary_nonces(api_client: httpx.AsyncClient) -> None:
    for nonce in ("a" * 16, "b" * 128, "0123456789abcdef!#$%&()*+,-./:;<=>?@[]^_`{|}~"):
        response = await api_client.post(
            "/api/v2/server/identity/challenge", json={"nonce": nonce}
        )
        assert response.status_code == 200, response.text
        assert response.json()["nonce"] == nonce


async def test_forwarded_host_is_bound_into_the_signature(
    api_client: httpx.AsyncClient,
) -> None:
    # A strictly valid forwarded host (behind a reverse proxy) is what gets signed.
    response = await api_client.post(
        "/api/v2/server/identity/challenge",
        json={"nonce": NONCE},
        headers={"X-Forwarded-Host": "cloud.example.com:443"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["host"] == "cloud.example.com:443"
    message = f"{IDENTITY_CONTEXT}\n{NONCE}\n{body['timestamp']}\ncloud.example.com:443"
    _verify(body["public_key_b64"], message.encode("utf-8"), body["signature_b64"])


@pytest.mark.parametrize(
    "forwarded",
    [
        "evil host",  # whitespace
        "user@cloud.example.com",  # userinfo
        "cloud.example.com/path?x=1",  # path / query
        "cloud.example.com:99999x",  # malformed port
        "x" * 300,  # oversized
        "",  # empty
    ],
)
async def test_malformed_forwarded_host_is_never_signed(
    api_client: httpx.AsyncClient, forwarded: str
) -> None:
    response = await api_client.post(
        "/api/v2/server/identity/challenge",
        json={"nonce": NONCE},
        headers={"X-Forwarded-Host": forwarded},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    # Falls back to the request's own host; the attacker-shaped value is unused.
    assert body["host"] == api_client.base_url.netloc.decode()
    if forwarded.strip():
        assert forwarded.strip() not in body["host"]
    message = f"{IDENTITY_CONTEXT}\n{NONCE}\n{body['timestamp']}\n{body['host']}"
    _verify(body["public_key_b64"], message.encode("utf-8"), body["signature_b64"])


def test_canonical_host_rejects_header_injection_in_a_raw_scope() -> None:
    """CR/LF cannot even be sent through httpx, so forge the ASGI scope."""
    from starlette.requests import Request

    from ovo_server.api.v2.server_identity import canonical_host

    def request(headers: list[tuple[bytes, bytes]]) -> Request:
        return Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/",
                "headers": headers,
                "client": ("127.0.0.1", 1),
                "scheme": "http",
                "server": ("internal.example", 8090),
            }
        )

    # The injected value is ignored in favour of the request's own host.
    injected = canonical_host(request([(b"x-forwarded-host", b"cloud.example.com\r\nX-Evil: 1")]))
    assert injected == "internal.example:8090"
    # Bracketed IPv6 literals are legitimate hosts.
    assert canonical_host(request([(b"x-forwarded-host", b"[::1]:8090")])) == "[::1]:8090"


async def test_identity_endpoints_require_no_auth_and_ignore_tokens(
    api_client: httpx.AsyncClient,
) -> None:
    weird = await api_client.get(
        "/api/v2/server/identity", headers={"Authorization": "Bearer not-a-real-token"}
    )
    assert weird.status_code == 200
