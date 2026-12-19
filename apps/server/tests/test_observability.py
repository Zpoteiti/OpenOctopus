"""Langfuse observability helper tests: graceful no-op vs enabled mode."""

from __future__ import annotations

from ovo_server.core.config import Settings
from ovo_server.core.observability import (
    close_observability,
    init_observability,
    langfuse_callback,
)


def test_noop_mode_without_keys() -> None:
    """No keys configured -> None client, None callback, safe close."""
    settings = Settings(
        langfuse_public_key="",
        langfuse_secret_key="",
        langfuse_host="http://127.0.0.1:3005",
    )
    assert settings.langfuse_enabled is False

    client = init_observability(settings)
    assert client is None

    handler = langfuse_callback(settings)
    assert handler is None

    close_observability(client)  # must not raise


def test_enabled_mode_with_keys() -> None:
    """Keys configured -> real Langfuse client + LangChain callback handler."""
    settings = Settings(
        langfuse_public_key="pk-ov2-test",
        langfuse_secret_key="sk-ov2-test",
        langfuse_host="http://127.0.0.1:3005",
    )
    assert settings.langfuse_enabled is True

    client = init_observability(settings)
    assert client is not None

    handler = langfuse_callback(settings)
    assert handler is not None

    # Shutdown must be safe even though no Langfuse server may be reachable.
    close_observability(client)
    close_observability(client)  # idempotent
