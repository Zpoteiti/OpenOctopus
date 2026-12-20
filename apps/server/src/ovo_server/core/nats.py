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
_JOBS_STREAM_SUBJECTS = ["ovo.jobs.>"]
_DLQ_STREAM_SUBJECTS = ["ovo.dlq.>"]
_MAX_AGE_JOBS_SECONDS = 7 * 24 * 3600
_MAX_AGE_DLQ_SECONDS = 30 * 24 * 3600

# Message callback signature for event subscriptions.
EventHandler = Callable[[Msg], Any]


def device_rpc_subject(tenant_id: str, device_id: str) -> str:
    """Request/reply subject for calling an online device from any replica."""
    return f"ovo.device.{tenant_id}.{device_id}.rpc"


def device_presence_subject(tenant_id: str, device_id: str) -> str:
    """Ephemeral presence announcements (online/offline/heartbeat) for a device."""
    return f"ovo.device.{tenant_id}.{device_id}.presence"


def session_events_subject(session_id: str) -> str:
    """Real-time event stream subject for a session (legacy flat form)."""
    return f"ovo.session.{session_id}.events"


def team_session_events_subject(team_id: str, session_id: str) -> str:
    """Phase 1 event contract: team-scoped session event stream.

    Including ``team_id`` makes cross-tenant leakage structurally impossible
    (a subscription for team A can never receive team B's events) and lets
    operators wildcard per team with ``ovo.session.{team_id}.>``.
    """
    return f"ovo.session.{team_id}.{session_id}.events"


def jobs_subject(kind: str) -> str:
    """Durable work-queue subject, e.g. ``jobs_subject("cron")``."""
    return f"ovo.jobs.{kind}"


def dlq_subject(kind: str) -> str:
    """Dead-letter subject for a job kind, e.g. ``dlq_subject("cron")``."""
    return f"ovo.dlq.{kind}"


class NatsBus:
    """Async NATS client + JetStream context with idempotent stream bootstrap."""

    def __init__(self, client: NATSClient, jetstream: JetStreamContext) -> None:
        self._client = client
        self._js = jetstream

    # -- lifecycle -----------------------------------------------------------

    @classmethod
    async def connect(cls, settings: Settings) -> NatsBus:
        """Connect to NATS, auto-reconnect on, then ensure JetStream streams."""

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
        bus = cls(client, client.jetstream())
        await bus.ensure_streams()
        logger.info("NATS bus connected (%s), streams ensured", settings.nats_url)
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
                name="OVO_JOBS",
                subjects=list(_JOBS_STREAM_SUBJECTS),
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
                name="OVO_DLQ",
                subjects=list(_DLQ_STREAM_SUBJECTS),
                retention=RetentionPolicy.LIMITS,
                max_msgs=100_000,
                max_age=_MAX_AGE_DLQ_SECONDS,
                discard=DiscardPolicy.OLD,
                storage=StorageType.FILE,
                num_replicas=1,
            )
        )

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

    async def publish_event(self, subject: str, payload: dict[str, Any]) -> None:
        """Publish a JSON event (ephemeral fan-out, e.g. session events)."""
        await self._client.publish(subject, json.dumps(payload).encode("utf-8"))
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
