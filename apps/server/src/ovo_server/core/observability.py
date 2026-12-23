"""Observability — Langfuse is the single tracing channel (no LangSmith, ever).

Design rules (blueprint §2.1.3):

- Only the official Langfuse SDK is wired in; one client per process, registered
  in the SDK singleton registry keyed by the project public key.
- When project keys are not configured, everything degrades gracefully to a
  no-op (``None``) so local/dev runs need zero external services.
- Shutdown flushes safely and never raises.

The LangChain ``CallbackHandler`` is resolved from the SDK registry by public
key (``CallbackHandler(public_key=...)``), the langfuse >= 3 contract; the
locked SDK (langfuse 5.x) exposes it at ``langfuse.langchain``.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from ovo_server.core.config import Settings

if TYPE_CHECKING:
    from langfuse import Langfuse
    from langfuse.langchain import CallbackHandler

logger = logging.getLogger(__name__)

#: Process-wide Langfuse client (infrastructure, like the DB pool). ``None``
#: in graceful no-op mode (no project keys configured).
_client: Langfuse | None = None


def get_langfuse_client() -> Langfuse | None:
    """The process-wide Langfuse client, or ``None`` in no-op mode."""
    return _client


def init_observability(settings: Settings) -> Langfuse | None:
    """Create the Langfuse client, or ``None`` when keys are absent (no-op mode).

    Construction is offline-safe (no blocking network call); spans are exported
    by background threads. ``flush()`` / ``shutdown()`` are idempotent.
    """
    global _client
    if not settings.langfuse_enabled:
        logger.info(
            "Langfuse keys not configured — observability disabled (graceful no-op)"
        )
        return None

    from langfuse import Langfuse

    lf_env = settings.langfuse_environment.strip() or settings.environment
    client = Langfuse(
        public_key=settings.langfuse_public_key,
        secret_key=settings.langfuse_secret_key,
        host=settings.langfuse_host,
        environment=lf_env,
    )
    _client = client
    logger.info("Langfuse tracing enabled (%s, env=%s)", settings.langfuse_host, lf_env)
    return client


def langfuse_callback(settings: Settings, **kwargs: Any) -> CallbackHandler | None:
    """Build a LangChain ``CallbackHandler`` bound to the configured project.

    Returns ``None`` in no-op mode so callers can pass it through unchanged.
    """
    if not settings.langfuse_enabled:
        return None

    from langfuse.langchain import CallbackHandler

    return CallbackHandler(public_key=settings.langfuse_public_key, **kwargs)


@contextmanager
def trace_root(
    settings: Settings,
    *,
    name: str,
    input_payload: dict[str, Any],
    metadata: dict[str, Any] | None = None,
) -> Iterator[Any]:
    """Wrap one agent turn with a Langfuse ROOT observation (QA P2-8).

    The root observation carries the trace-level ``name`` / ``input`` (and the
    caller updates ``output`` when the turn finishes), so Langfuse dashboards
    show usable traces instead of empty bodies. Yields ``None`` in no-op mode;
    the yielded wrapper is an ``Any``-typed observation surface (``.update()``).
    """
    client = get_langfuse_client()
    if client is None or not settings.langfuse_enabled:
        yield None
        return

    with client.start_as_current_observation(
        name=name,
        as_type="agent",
        input=input_payload,
        metadata=metadata or {},
    ) as root:
        yield root


def close_observability(client: Langfuse | None) -> None:
    """Flush pending spans and shut the client down; never raises."""
    global _client
    if client is not None and _client is client:
        _client = None
    if client is None:
        return
    try:
        client.flush()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Langfuse flush failed: %s", exc)
    try:
        client.shutdown()
    except Exception as exc:  # noqa: BLE001
        logger.debug("Langfuse shutdown error: %s", exc)
