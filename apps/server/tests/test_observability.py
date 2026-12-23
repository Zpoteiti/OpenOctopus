"""Langfuse observability helper tests: graceful no-op vs enabled mode."""

from __future__ import annotations

import sys
import types

import pytest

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


def test_langfuse_environment_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """langfuse_environment overrides settings.environment passed to Langfuse."""
    captured: dict[str, object] = {}

    class _FakeLangfuse:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

        def flush(self) -> None:
            pass

        def shutdown(self) -> None:
            pass

    fake_mod = types.ModuleType("langfuse")
    fake_mod.Langfuse = _FakeLangfuse  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "langfuse", fake_mod)

    settings = Settings(
        environment="production",
        langfuse_public_key="pk-ov2-env-test",
        langfuse_secret_key="sk-ov2-env-test",
        langfuse_host="http://127.0.0.1:3005",
        langfuse_environment="dev",
    )
    client = init_observability(settings)
    assert client is not None
    assert captured["environment"] == "dev"
    close_observability(client)
