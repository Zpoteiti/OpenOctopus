"""NATS JetStream integration tests against the real broker.

Covers: subject contract builders, idempotent stream bootstrap (OVO_JOBS /
OVO_DLQ), event publish/subscribe, and cross-client request/reply RPC — the
exact primitives every future replica relies on.
"""

from __future__ import annotations

import asyncio
import json

from nats.aio.msg import Msg

from ovo_server.core.config import Settings
from ovo_server.core.nats import (
    NatsBus,
    device_rpc_subject,
    dlq_subject,
    jobs_subject,
    team_session_events_subject,
)


def test_subject_builders() -> None:
    assert device_rpc_subject("t1", "d1", prefix="ovo") == "ovo.device.t1.d1.rpc"
    assert team_session_events_subject("t1", "s1", prefix="ovo") == "ovo.session.t1.s1.events"
    assert jobs_subject("cron", prefix="ovo") == "ovo.jobs.cron"
    assert jobs_subject("dream", prefix="ovo") == "ovo.jobs.dream"
    assert dlq_subject("cron", prefix="ovo") == "ovo.dlq.cron"


async def test_streams_created_and_bootstrap_idempotent(
    bus: NatsBus, settings: Settings
) -> None:
    """Streams exist, and a second replica can ensure them again without error."""
    info = await bus.jetstream.stream_info(bus.jobs_stream)
    assert info is not None and info.config.name == bus.jobs_stream
    assert f"{bus.prefix}.jobs.>" in info.config.subjects

    dlq = await bus.jetstream.stream_info(bus.dlq_stream)
    assert dlq is not None and dlq.config.name == bus.dlq_stream
    assert f"{bus.prefix}.dlq.>" in dlq.config.subjects

    # A brand-new connection (simulating another replica starting up) must not fail.
    bus2 = await NatsBus.connect(settings)
    try:
        assert bus2.is_connected
        info2 = await bus2.jetstream.stream_info(bus.jobs_stream)
        assert info2 is not None
    finally:
        await bus2.close()


async def test_event_publish_subscribe(bus: NatsBus) -> None:
    """Cross-connection delivery with a settle window + retry budget.

    Core NATS registers subscriptions asynchronously server-side; a publish
    racing the SUB registration can be dropped under load, so the test lets
    the subscription settle and republishes until one delivery lands.
    """
    subject = team_session_events_subject("itest-team", "itest-events")
    queue: asyncio.Queue[bytes] = asyncio.Queue()

    async def _collect(msg: Msg) -> None:
        await queue.put(msg.data)

    subscription = await bus.subscribe(subject, _collect)
    try:
        payload = {"type": "token_delta", "session_id": "itest-events", "n": 42}
        await asyncio.sleep(0.25)
        delivered = False
        for _attempt in range(3):
            await bus.publish_event(subject, payload)
            try:
                data = await asyncio.wait_for(queue.get(), timeout=2.0)
            except TimeoutError:
                continue
            assert json.loads(data) == payload
            delivered = True
            break
        assert delivered, "no delivery within the retry budget"
    finally:
        await subscription.unsubscribe()


async def test_request_reply_rpc_across_clients(settings: Settings) -> None:
    """Two independent clients: caller performs RPC, responder answers."""
    caller = await NatsBus.connect(settings)
    responder = await NatsBus.connect(settings)
    subject = device_rpc_subject("tenant-1", "device-1")
    try:
        async def _echo(msg: Msg) -> None:
            request = json.loads(msg.data.decode("utf-8"))
            await msg.respond(
                json.dumps({"echo": request, "handled_by": "responder"}).encode("utf-8")
            )

        subscription = await responder.subscribe(subject, _echo)
        # Ensure NATS has processed SUB on the responder connection before request_rpc.
        await responder.client.flush(timeout=2.0)
        try:
            result = await caller.request_rpc(subject, {"op": "ping"}, timeout=5.0)
            assert result["echo"] == {"op": "ping"}
            assert result["handled_by"] == "responder"
        finally:
            await subscription.unsubscribe()
    finally:
        await caller.close()
        await responder.close()
