"""NATS JetStream bus wrapper (distributed backbone).

Subject contract (single source of truth, see blueprint §2.1):

- ``ovo.device.{tenant_id}.{device_id}.rpc``      — request/reply device RPC
- ``ovo.device.{tenant_id}.{device_id}.presence`` — device online/heartbeat (ephemeral)
- ``ovo.session.{team_id}.{session_id}.events``   — real-time event fan-out (ephemeral,
  team-scoped since Phase 1; the flat ``ovo.session.{session_id}.events`` form
  remains available for non-team contexts)
- ``ovo.jobs.{cron|dream|webhook}``               — durable queues (stream ``OVO_JOBS``)
- ``ovo.dlq.*``                                   — dead-letter stream ``OVO_DLQ``

Job consumers must be created with ``max_deliver=5`` (Phase 1 automations) so a
poison message lands in the DLQ instead of looping forever.
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Callable
from typing import Any

import nats
from nats.aio.client import Client as NATSClient
from nats.aio.msg import Msg
from nats.aio.subscription import Subscription
from nats.js import JetStreamContext
from nats.js.api import DiscardPolicy, RetentionPolicy, StorageType, StreamConfig

from ovo_server.core.config import Settings

logger = logging.getLogger(__name__)

# Stream configuration — idempotently ensured on every replica start.
_MAX_AGE_JOBS_SECONDS = 7 * 24 * 3600
_MAX_AGE_DLQ_SECONDS = 30 * 24 * 3600

# Process-wide default prefix set by NatsBus.connect so free-function subject
# builders stay isolated in test runs without changing every call site.
_DEFAULT_PREFIX = "ovo"

# Message callback signature for event subscriptions.
EventHandler = Callable[[Msg], Any]


def _resolve_prefix(prefix: str | None) -> str:
    return prefix if prefix is not None else _DEFAULT_PREFIX


def device_rpc_subject(tenant_id: str, device_id: str, prefix: str | None = None) -> str:
    """Request/reply subject for calling an online device from any replica."""
    return f"{_resolve_prefix(prefix)}.device.{tenant_id}.{device_id}.rpc"


def device_presence_subject(tenant_id: str, device_id: str, prefix: str | None = None) -> str:
    """Ephemeral presence announcements (online/offline/heartbeat) for a device."""
    return f"{_resolve_prefix(prefix)}.device.{tenant_id}.{device_id}.presence"


def session_events_subject(session_id: str, prefix: str | None = None) -> str:
    """Real-time event stream subject for a session (legacy flat form)."""
    return f"{_resolve_prefix(prefix)}.session.{session_id}.events"


def team_session_events_subject(
    team_id: str, session_id: str, prefix: str | None = None
) -> str:
    """Phase 1 event contract: team-scoped session event stream.

    Including ``team_id`` makes cross-tenant leakage structurally impossible
    (a subscription for team A can never receive team B's events) and lets
    operators wildcard per team with ``ovo.session.{team_id}.>``.
    """
    return f"{_resolve_prefix(prefix)}.session.{team_id}.{session_id}.events"


def jobs_subject(kind: str, prefix: str | None = None) -> str:
    """Durable work-queue subject, e.g. ``jobs_subject("cron")``."""
    return f"{_resolve_prefix(prefix)}.jobs.{kind}"


def dlq_subject(kind: str, prefix: str | None = None) -> str:
    """Dead-letter subject for a job kind, e.g. ``dlq_subject("cron")``."""
    return f"{_resolve_prefix(prefix)}.dlq.{kind}"


class NatsBus:
    """Async NATS client + JetStream context with idempotent stream bootstrap."""

    def __init__(
        self,
        client: NATSClient,
        jetstream: JetStreamContext,
        *,
        prefix: str = "ovo",
        jobs_stream: str = "OVO_JOBS",
        dlq_stream: str = "OVO_DLQ",
    ) -> None:
        self._client = client
        self._js = jetstream
        self._prefix = prefix
        self._jobs_stream = jobs_stream
        self._dlq_stream = dlq_stream

    @property
    def prefix(self) -> str:
        return self._prefix

    @property
    def jobs_stream(self) -> str:
        return self._jobs_stream

    @property
    def dlq_stream(self) -> str:
        return self._dlq_stream

    # -- lifecycle -----------------------------------------------------------

    @classmethod
    async def connect(cls, settings: Settings) -> NatsBus:
        """Connect to NATS, auto-reconnect on, then ensure JetStream streams."""
        global _DEFAULT_PREFIX
        prefix = settings.nats_prefix.strip() or "ovo"
        _DEFAULT_PREFIX = prefix

        async def _on_error(exc: Exception) -> None:
            logger.warning("NATS client error: %s", exc)

        async def _on_closed() -> None:
            logger.warning("NATS connection closed")

        client = await nats.connect(
            settings.nats_url,
            allow_reconnect=True,
            reconnect_time_wait=1.0,
            max_reconnect_attempts=-1,
            connect_timeout=settings.nats_connect_timeout_seconds,
            drain_timeout=5.0,
            error_cb=_on_error,
            closed_cb=_on_closed,
        )
        bus = cls(
            client,
            client.jetstream(),
            prefix=prefix,
            jobs_stream=settings.effective_jobs_stream,
            dlq_stream=settings.effective_dlq_stream,
        )
        await bus.ensure_streams()
        logger.info(
            "NATS bus connected (%s), prefix=%s streams=%s/%s",
            settings.nats_url,
            prefix,
            bus.jobs_stream,
            bus.dlq_stream,
        )
        return bus

    async def close(self) -> None:
        try:
            await self._client.drain()
        except Exception as exc:  # noqa: BLE001 — best-effort graceful shutdown
            logger.debug("NATS drain failed: %s", exc)
            with contextlib.suppress(Exception):
                await self._client.close()

    # -- JetStream ------------------------------------------------------------

    async def ensure_streams(self) -> None:
        """Idempotently create the job + dead-letter streams (safe on every replica)."""
        await self._ensure_stream(
            StreamConfig(
                name=self._jobs_stream,
                subjects=[f"{self._prefix}.jobs.>"],
                retention=RetentionPolicy.LIMITS,
                max_msgs=1_000_000,
                max_age=_MAX_AGE_JOBS_SECONDS,
                discard=DiscardPolicy.OLD,
                storage=StorageType.FILE,
                num_replicas=1,
            )
        )
        await self._ensure_stream(
            StreamConfig(
                name=self._dlq_stream,
                subjects=[f"{self._prefix}.dlq.>"],
                retention=RetentionPolicy.LIMITS,
                max_msgs=100_000,
                max_age=_MAX_AGE_DLQ_SECONDS,
                discard=DiscardPolicy.OLD,
                storage=StorageType.FILE,
                num_replicas=1,
            )
        )

    async def delete_streams(self) -> None:
        """Best-effort teardown of this bus's streams (used by isolated test runs)."""
        for stream_name in (self._jobs_stream, self._dlq_stream):
            with contextlib.suppress(Exception):
                await self._js.delete_stream(stream_name)

    async def _ensure_stream(self, config: StreamConfig) -> None:
        name = config.name
        if name is None:  # pragma: no cover — configs we build always carry a name
            raise ValueError("stream config requires a name")
        try:
            info = await self._js.stream_info(name)
            if info is not None:
                logger.debug("JetStream stream %s already exists", name)
                return
        except Exception:  # noqa: BLE001 — stream missing: fall through to create
            pass
        try:
            await self._js.add_stream(config)
            logger.info("Created JetStream stream %s", name)
        except Exception as exc:  # noqa: BLE001
            # Concurrent replicas may race; "already in use" means success.
            if "already in use" in str(exc).lower():
                logger.debug("JetStream stream %s created concurrently", name)
                return
            raise

    async def jetstream_ready(self) -> bool:
        """True when the server accepts JetStream API calls."""
        try:
            await self._js.account_info()
            return True
        except Exception:  # noqa: BLE001
            return False

    # -- pub/sub & rpc ---------------------------------------------------------

    @property
    def client(self) -> NATSClient:
        """Raw client (for subscriptions and advanced JetStream usage)."""
        return self._client

    @property
    def jetstream(self) -> JetStreamContext:
        return self._js

    @property
    def is_connected(self) -> bool:
        return self._client.is_connected

    async def publish_event(
        self, subject: str, payload: dict[str, Any], *, flush: bool = True
    ) -> None:
        """Publish a JSON event (ephemeral fan-out, e.g. session events).

        Pass ``flush=False`` on high-frequency ``token_delta`` chunks so each
        token does not stall on a NATS PING/PONG round-trip.
        """
        await self._client.publish(subject, json.dumps(payload).encode("utf-8"))
        if flush:
            await self._client.flush()

    async def publish_job(self, subject: str, payload: dict[str, Any]) -> str:
        """Publish a durable job into JetStream; returns the stream sequence."""
        ack = await self._js.publish(
            subject, json.dumps(payload).encode("utf-8")
        )
        return str(ack.seq)

    async def request_rpc(
        self, subject: str, payload: dict[str, Any], timeout: float = 5.0
    ) -> dict[str, Any]:
        """Request/reply RPC to an online device (auto-routed by NATS)."""
        msg = await self._client.request(
            subject, json.dumps(payload).encode("utf-8"), timeout=timeout
        )
        if not msg.data:
            return {}
        result: dict[str, Any] = json.loads(msg.data.decode("utf-8"))
        return result

    async def subscribe(
        self, subject: str, handler: EventHandler
    ) -> Subscription:
        """Subscribe to a subject with an async handler (RPC responders, events)."""
        return await self._client.subscribe(subject, cb=handler)
