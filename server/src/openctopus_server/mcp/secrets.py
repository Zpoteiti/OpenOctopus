"""Authenticated encryption bound to the credential's owning record."""

from __future__ import annotations

import base64
import json
import os
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from openctopus_server.config import get_settings
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import ConfigError


def _cipher() -> AESGCM:
    configured = get_settings().mcp_secret_key
    try:
        key = base64.b64decode(configured.get_secret_value(), validate=True) if configured else b""
        if len(key) != 32:
            raise ValueError
        return AESGCM(key)
    except ValueError:
        raise ConfigError(
            ErrorCode.CONFIG_VALIDATION_FAILED,
            "MCP credential storage requires a configured 32-byte base64 encryption key",
        ) from None


def encrypt(value: dict[str, Any], *, owner: str) -> bytes:
    nonce = os.urandom(12)
    data = json.dumps(value, separators=(",", ":"), allow_nan=False).encode()
    return nonce + _cipher().encrypt(nonce, data, owner.encode())


def decrypt(value: bytes, *, owner: str) -> dict[str, Any]:
    # A different connection, subject or revision cannot decrypt this record.
    result: dict[str, Any] = json.loads(
        _cipher().decrypt(value[:12], value[12:], owner.encode())
    )
    return result
