"""NATS event-stream tests: cross-client push, SSE endpoint, tenant isolation.

Roadmap gates:
- Workers publish structured events to ``ovo.session.{team_id}.{session_id}.events``.
- SSE subscribers receive them live (zero polling) — including across replicas.
- A subscription for team A never receives team B's events (structural isolation).
"""

from __future__ import annotations

import asyncio
import json
import uuid

import httpx

from ovo_server.core.config import Settings
from ovo_server.core.nats import NatsBus, team_session_events_subject
from tests.conftest import auth_header, register_user, unique_name


async def test_team_scoped_subject_contract() -> None:
    subject = team_session_events_subject("team-1", "sess-1", prefix="ovo")
    assert subject == "ovo.session.team-1.sess-1.events"


async def test_cross_client_event_push(bus: NatsBus, settings: Settings) -> None:
    """Replica A publishes; an independent replica B connection receives.

    Core NATS registers subscriptions asynchronously on the server, so a
    publish that races the SUB registration can be dropped under load. The
    test therefore lets the subscription settle and republishes until one
    delivery lands — the guarantee under test is *eventual* cross-client
    delivery, not single-shot timing.
    """
    team_id, session_id = uuid.uuid4(), uuid.uuid4()
    subject = team_session_events_subject(str(team_id), str(session_id))

    replica_b = await NatsBus.connect(settings)
    try:
        queue: asyncio.Queue[bytes] = asyncio.Queue()

        async def _collect(msg: object) -> None:
            await queue.put(bytes(msg.data))  # type: ignore[union-attr]

        subscription = await replica_b.subscribe(subject, _collect)
        try:
            payload = {
                "type": "run.started",
                "team_id": str(team_id),
                "session_id": str(session_id),
            }
            # Let the server finish registering the subscription.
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
            assert delivered, "no cross-client delivery within the retry budget"
        finally:
            await subscription.unsubscribe()
    finally:
        await replica_b.close()


async def test_sse_endpoint_streams_events_live(
    api_client: httpx.AsyncClient, bus: NatsBus
) -> None:
    """SSE on the API server receives NATS events published by another client."""
    token, _ = await register_user(api_client, display_name="Streamer")
    team_response = await api_client.post(
        "/api/v2/teams", headers=auth_header(token), json={"name": unique_name("SSE Corp")}
    )
    assert team_response.status_code == 201
    team_id = team_response.json()["id"]

    session_response = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=auth_header(token),
        json={"title": "sse session"},
    )
    assert session_response.status_code == 201
    session_id = session_response.json()["id"]

    subject = team_session_events_subject(team_id, session_id)

    async with api_client.stream(
        "GET",
        f"/api/v2/teams/{team_id}/sessions/{session_id}/events",
        headers=auth_header(token),
    ) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")

        # Publish from an independent NATS connection (simulates another replica).
        publisher = await NatsBus.connect(_settings_of(api_client))
        try:
            await publisher.publish_event(
                subject, {"type": "token_delta", "text": "live token", "n": 1}
            )
            event = await _first_data_event(response, timeout=8.0)
            assert event["type"] == "token_delta"
            assert event["text"] == "live token"
        finally:
            await publisher.close()


async def test_sse_isolation_between_tenants(
    api_client: httpx.AsyncClient, bus: NatsBus
) -> None:
    """Team A's SSE stream never receives team B's events."""
    token, _ = await register_user(api_client, display_name="Tenant")

    team_a = (
        await api_client.post(
            "/api/v2/teams", headers=auth_header(token), json={"name": unique_name("Tenant A")}
        )
    ).json()
    team_b = (
        await api_client.post(
            "/api/v2/teams", headers=auth_header(token), json={"name": unique_name("Tenant B")}
        )
    ).json()

    session_a = (
        await api_client.post(
            f"/api/v2/teams/{team_a['id']}/sessions",
            headers=auth_header(token),
            json={"title": "a"},
        )
    ).json()
    session_b = (
        await api_client.post(
            f"/api/v2/teams/{team_b['id']}/sessions",
            headers=auth_header(token),
            json={"title": "b"},
        )
    ).json()

    subject_b = team_session_events_subject(team_b["id"], session_b["id"])

    async with api_client.stream(
        "GET",
        f"/api/v2/teams/{team_a['id']}/sessions/{session_a['id']}/events",
        headers=auth_header(token),
    ) as response:
        assert response.status_code == 200

        publisher = await NatsBus.connect(_settings_of(api_client))
        try:
            # Team B event: must NOT reach team A's stream.
            await publisher.publish_event(subject_b, {"type": "run.started", "tenant": "b"})
            try:
                leaked = await _first_data_event(response, timeout=0.5)
            except TimeoutError:
                leaked = None  # expected: nothing crosses the tenant boundary
            assert leaked is None, f"team A stream leaked an event: {leaked}"
        finally:
            await publisher.close()


async def _first_data_event(response: httpx.Response, timeout: float) -> dict:
    """Read the first ``data:`` line from an open SSE stream."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    lines = response.aiter_lines()
    buffer = ""
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise TimeoutError("no SSE event within timeout")
        try:
            line = await asyncio.wait_for(anext(lines), timeout=remaining)
        except StopAsyncIteration:
            break
        if line.startswith("data: "):
            buffer = line[6:]
            break
        # keepalive comments are ignored
    if not buffer:
        raise TimeoutError("stream closed without data")
    return json.loads(buffer)


def _settings_of(client: httpx.AsyncClient) -> Settings:
    """Settings for auxiliary NATS connections (same defaults as the server)."""
    return Settings()
