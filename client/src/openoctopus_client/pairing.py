"""Redeem short-lived one-time pairing codes for persistent device tokens.

This module intentionally avoids importing PySide6, keyring, or ``gui`` so the
headless client bundle stays completely free of Qt dependencies.
"""

from __future__ import annotations

import getpass
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

import httpx

from openoctopus_client.config import ConfigurationError, validate_server_url

PAIRING_CODE_PREFIX = "openoctopus_pair_"


class PairingError(RuntimeError):
    """Exchanging a one-time pairing code failed."""


@dataclass(frozen=True)
class PairingResult:
    device_id: str
    device_name: str
    server_url: str
    token: str
    token_hint: str

    def __repr__(self) -> str:
        return (
            f"PairingResult(device_id={self.device_id!r}, "
            f"device_name={self.device_name!r}, "
            f"server_url={self.server_url!r}, "
            f"token_hint={self.token_hint!r})"
        )


def resolve_pairing_inputs(
    *,
    server_url_arg: str | None,
    code_stdin: bool,
    code_file: Path | None,
    stdin_stream: TextIO | None = None,
) -> tuple[str, str]:
    """Resolve the Server URL and one-time pairing code without leaving it in env."""

    env = os.environ
    stream = sys.stdin if stdin_stream is None else stdin_stream
    try:
        env_code = env.pop("OPENOCTOPUS_PAIR_CODE", None)
        if code_stdin and code_file is not None:
            raise ConfigurationError("cannot combine --code-stdin and --code-file")

        raw_server: str | None = None
        if server_url_arg is not None and server_url_arg.strip():
            raw_server = server_url_arg.strip()
        elif (env_url := env.get("OPENOCTOPUS_SERVER_URL")) is not None and env_url.strip():
            raw_server = env_url.strip()
        elif stream.isatty():
            raw_server = input("Server URL: ").strip()
        if not raw_server:
            raise ConfigurationError("server URL is required")
        canonical_server = validate_server_url(raw_server)

        raw_code: str | None = None
        if code_stdin:
            raw_code = stream.readline().strip()
            if not raw_code:
                raise ConfigurationError("pairing code on stdin is empty")
        elif code_file is not None:
            try:
                raw_code = code_file.read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise ConfigurationError(
                    f"pairing code file could not be read: {code_file}"
                ) from exc
            if not raw_code:
                raise ConfigurationError(f"pairing code file is empty: {code_file}")
        elif env_code is not None and env_code.strip():
            raw_code = env_code.strip()
        elif stream.isatty():
            raw_code = getpass.getpass("Pairing code: ").strip()

        if not raw_code:
            raise ConfigurationError(
                "pairing code is required (use --code-stdin or --code-file)"
            )
        return canonical_server, raw_code
    finally:
        env.pop("OPENOCTOPUS_PAIR_CODE", None)


def exchange_pairing_code(
    server_url: str,
    code: str,
    *,
    client: httpx.Client | None = None,
) -> PairingResult:
    """Exchange a one-time pairing code via ``POST /api/devices/pair``."""

    canonical_server = validate_server_url(server_url)
    cleaned_code = code.strip()
    if not cleaned_code:
        raise PairingError("pairing code must not be empty")

    own_client = client is None
    active_client = client if client is not None else httpx.Client(timeout=15.0)
    try:
        response = active_client.post(
            f"{canonical_server}/api/devices/pair",
            json={"code": cleaned_code},
        )
    except httpx.HTTPError as exc:
        raise PairingError(f"could not reach server at {canonical_server}: {exc}") from exc
    finally:
        if own_client:
            active_client.close()

    if response.status_code != 200:
        detail = f"HTTP {response.status_code}"
        try:
            err_body = response.json()
            if isinstance(err_body, dict) and isinstance(err_body.get("message"), str):
                detail = err_body["message"]
        except ValueError:
            pass
        raise PairingError(f"pairing rejected by server: {detail}")

    try:
        payload = response.json()
    except ValueError as exc:
        raise PairingError("server returned invalid JSON from /api/devices/pair") from exc
    if not isinstance(payload, dict):
        raise PairingError("server returned unexpected pairing payload")

    device_id = payload.get("device_id")
    device_name = payload.get("device_name")
    token = payload.get("token")
    token_hint = payload.get("token_hint")
    if (
        not isinstance(device_id, str)
        or not isinstance(device_name, str)
        or not isinstance(token, str)
        or not token.startswith("openoctopus_dev_")
        or not isinstance(token_hint, str)
    ):
        raise PairingError("server pairing response is missing expected fields")

    return PairingResult(
        device_id=device_id,
        device_name=device_name,
        server_url=canonical_server,
        token=token,
        token_hint=token_hint,
    )
