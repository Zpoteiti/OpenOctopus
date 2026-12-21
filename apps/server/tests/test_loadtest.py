"""Dual-replica 200-concurrency load test (Phase 1 hard gate).

Two **real** uvicorn processes (subprocesses, not in-process servers) share
the local Docker PostgreSQL 17 + NATS JetStream. 200 concurrent multi-tenant
sessions are dispatched randomly across the two replicas, including:

- cross-replica SSE (subscribe on one replica, produce on the other),
- cross-replica HITL (interrupt produced on replica A, resolved on replica B).

Hard metrics asserted:
- 0 responses with status >= 500
- 0 database deadlocks (``pg_stat_database.deadlocks`` delta)
- 0 cross-tenant stream crossover (every SSE event matches its session)
- 100% completion (assistant turn persisted for every session)
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import socket
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.security import create_access_token, encrypt_secret, hash_password
from ovo_server.models import (
    MemberRole,
    ModelConnection,
    Session,
    SessionMember,
    Team,
    TeamMember,
    TeamRole,
    User,
)
from ovo_server.services.audit import record_audit

SERVER_DIR = Path(__file__).resolve().parents[1]

TOTAL_SESSIONS = 200
HITL_SESSION_COUNT = 20
SSE_SESSION_COUNT = 30
USERS_PER_REPLICA_SETUP = 40  # 40 users/teams; 200 sessions -> 5 per team

POLL_INTERVAL = 0.2
POLL_TIMEOUT = 45.0


@dataclass
class LoadMetrics:
    """Aggregated outcome of the whole load run."""

    total: int = 0
    completed: int = 0
    five_xx: int = 0
    status_codes: dict[int, int] = field(default_factory=dict)
    crossover_events: int = 0
    sse_sessions_observed: int = 0
    hitl_completed: int = 0
    deadlock_delta: int = 0
    duration_seconds: float = 0.0
    errors: list[str] = field(default_factory=list)


@dataclass
class Replica:
    """One uvicorn subprocess."""

    name: str
    process: subprocess.Popen[bytes]
    base_url: str


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _wait_ready(client: httpx.AsyncClient, timeout: float = 40.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        try:
            response = await client.get("/health")
            if response.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        await asyncio.sleep(0.25)
    raise RuntimeError("replica did not become ready in time")


def _launch_replica(name: str) -> Replica:
    port = _free_port()
    env = dict(os.environ)
    env["OVO_TEST_MODE"] = "1"
    env["OVO_LOG_LEVEL"] = "warning"
    # Bound each replica's pools so the whole session stays under PG's
    # default max_connections=100 (test process + 2 replicas).
    env["OVO_DB_POOL_SIZE"] = "6"
    env["OVO_DB_MAX_OVERFLOW"] = "6"
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "ovo_server.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--loop",
            "uvloop",
            "--log-level",
            "warning",
        ],
        cwd=SERVER_DIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return Replica(name=name, process=process, base_url=f"http://127.0.0.1:{port}")


@pytest.fixture(scope="module")
async def replicas() -> Any:
    """Two independent uvicorn processes sharing PG + NATS."""
    replica_a = _launch_replica("replica-a")
    replica_b = _launch_replica("replica-b")
    try:
        async with httpx.AsyncClient(timeout=30.0) as client_a, httpx.AsyncClient(
            timeout=30.0
        ) as client_b:
            client_a.base_url = replica_a.base_url
            client_b.base_url = replica_b.base_url
            await _wait_ready(client_a)
            await _wait_ready(client_b)
            yield (replica_a, replica_b), (client_a, client_b)
    finally:
        for replica in (replica_a, replica_b):
            replica.process.terminate()
            try:
                replica.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                replica.process.kill()


async def _deadlocks(database: Database) -> int:
    async with database.engine.connect() as conn:
        value = await conn.exec_driver_sql(
            "SELECT deadlocks FROM pg_stat_database WHERE datname = current_database()"
        )
        row = value.fetchone()
        return int(row[0]) if row else 0


async def _assistant_messages(database: Database, session_ids: list[uuid.UUID]) -> int:
    """Count sessions that have at least one persisted assistant turn."""
    from sqlalchemy import func, select

    from ovo_server.models import Message, MessageKind, MessageRole

    async with database.session() as db:
        result = await db.execute(
            select(func.count(func.distinct(Message.session_id)))
            .where(
                Message.session_id.in_(session_ids),
                Message.role == MessageRole.ASSISTANT,
                Message.kind == MessageKind.MESSAGE,
            )
        )
        return int(result.scalar_one())


async def _poll_until(predicate: Any, timeout: float = POLL_TIMEOUT) -> bool:
    """Poll an async/sync predicate until truthy or timeout."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        result = predicate()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return True
        await asyncio.sleep(POLL_INTERVAL)
    return False


@pytest.mark.slow
async def test_dual_replica_200_concurrent(
    database: Database, settings: Settings, replicas: Any
) -> None:
    """The full Phase 1 hard gate in one test."""
    (replica_a, replica_b), (client_a, client_b) = replicas
    rng = random.Random(20261220)

    # -- Setup: 40 users/teams (direct DB), 200 sessions, team model configs. --
    tokens: dict[uuid.UUID, str] = {}
    session_ids: list[uuid.UUID] = []
    session_team: dict[uuid.UUID, uuid.UUID] = {}
    session_owner: dict[uuid.UUID, uuid.UUID] = {}

    async with database.session() as db:
        owner_ids: list[uuid.UUID] = []
        owner_team_ids: list[uuid.UUID] = []

        for index in range(USERS_PER_REPLICA_SETUP):
            user = User(
                email=f"load-{index}-{uuid.uuid4().hex[:6]}@load.test",
                password_hash=hash_password("load-pass"),
                display_name=f"Load User {index}",
            )
            db.add(user)
            await db.flush()

            team = Team(
                name=f"Load Team {index}",
                slug=f"load-team-{index}-{uuid.uuid4().hex[:6]}",
                is_personal=False,
            )
            db.add(team)
            await db.flush()
            db.add(TeamMember(team_id=team.id, user_id=user.id, role=TeamRole.OWNER))

            db.add(
                ModelConnection(
                    owner_type="org",
                    owner_id=team.id,
                    name="load-openai",
                    provider="openai",
                    default_model="gpt-4o",
                    api_key=encrypt_secret("sk-load-test", settings),
                    is_default=True,
                    created_by=user.id,
                )
            )
            tokens[user.id] = create_access_token(user.id, user.email, settings)
            owner_ids.append(user.id)
            owner_team_ids.append(team.id)

        for index in range(TOTAL_SESSIONS):
            slot = index % USERS_PER_REPLICA_SETUP
            owner_id = owner_ids[slot]
            team_id = owner_team_ids[slot]

            session_row = Session(title=f"load session {index}", created_by=owner_id)
            session_row.team_id = team_id
            db.add(session_row)
            await db.flush()
            db.add(
                SessionMember(
                    session_id=session_row.id,
                    user_id=owner_id,
                    role=MemberRole.OWNER,
                )
            )
            await record_audit(
                db,
                action="loadtest.session",
                resource=f"sessions/{session_row.id}",
                user_id=owner_id,
                team_id=team_id,
                session_id=session_row.id,
                detail={"index": index},
            )
            session_ids.append(session_row.id)
            session_team[session_row.id] = team_id
            session_owner[session_row.id] = owner_id

        await db.commit()

    user_token_by_session: dict[uuid.UUID, str] = {
        session_id: tokens[owner_id] for session_id, owner_id in session_owner.items()
    }

    # -- Load phase: 200 concurrent multi-tenant sessions. -----------------------
    metrics = LoadMetrics(total=TOTAL_SESSIONS)
    deadlock_before = await _deadlocks(database)
    started = time.monotonic()

    async def run_normal(client: httpx.AsyncClient, session_id: uuid.UUID, index: int) -> None:
        headers = {"Authorization": f"Bearer {user_token_by_session[session_id]}"}
        team_id = str(session_team[session_id])
        response = await client.post(
            f"/api/v2/teams/{team_id}/sessions/{session_id}/messages",
            headers=headers,
            json={"content": f"load-{index}"},
        )
        _record_status(metrics, response.status_code)
        if response.status_code >= 500:
            metrics.errors.append(f"normal {session_id}: {response.status_code}")
            return

        completed = await _poll_until(
            lambda: _has_assistant_message(database, session_id)
        )
        if completed:
            metrics.completed += 1
        else:
            metrics.errors.append(f"normal {session_id}: timeout")

    async def run_sse(
        client: httpx.AsyncClient,
        other: httpx.AsyncClient,
        session_id: uuid.UUID,
        index: int,
    ) -> None:
        """Subscribe on one replica, produce on the other; verify no crossover."""
        headers = {"Authorization": f"Bearer {user_token_by_session[session_id]}"}
        team_id = str(session_team[session_id])
        expected_team = str(session_team[session_id])
        expected_session = str(session_id)

        async with client.stream(
            "GET",
            f"/api/v2/teams/{team_id}/sessions/{session_id}/events",
            headers=headers,
        ) as stream_response:
            if stream_response.status_code != 200:
                _record_status(metrics, stream_response.status_code)
                metrics.errors.append(f"sse-open {session_id}: {stream_response.status_code}")
                return

            post_response = await other.post(
                f"/api/v2/teams/{team_id}/sessions/{session_id}/messages",
                headers=headers,
                json={"content": f"load-sse-{index}"},
            )
            _record_status(metrics, post_response.status_code)

            saw_completed = False
            deadline = asyncio.get_running_loop().time() + POLL_TIMEOUT
            async for line in stream_response.aiter_lines():
                if asyncio.get_running_loop().time() > deadline:
                    break
                if not line.startswith("data: "):
                    continue
                try:
                    event = json.loads(line[6:])
                except json.JSONDecodeError:
                    continue
                # Cross-tenant crossover check: every event must match this session.
                if event.get("team_id") not in (None, expected_team) or event.get(
                    "session_id"
                ) not in (None, expected_session):
                    metrics.crossover_events += 1
                    metrics.errors.append(
                        f"crossover {session_id}: {event.get('team_id')}/{event.get('session_id')}"
                    )
                if event.get("type") == "run.completed":
                    saw_completed = True
                    break
            if saw_completed:
                metrics.sse_sessions_observed += 1
                metrics.completed += 1
            else:
                metrics.errors.append(f"sse {session_id}: no run.completed")

    async def run_hitl(
        interrupt_client: httpx.AsyncClient,
        resume_client: httpx.AsyncClient,
        session_id: uuid.UUID,
        index: int,
    ) -> None:
        """Interrupt produced on replica A, resolved on replica B."""
        headers = {"Authorization": f"Bearer {user_token_by_session[session_id]}"}
        team_id = str(session_team[session_id])

        post_response = await interrupt_client.post(
            f"/api/v2/teams/{team_id}/sessions/{session_id}/messages",
            headers=headers,
            json={"content": f"hitl: load-{index}"},
        )
        _record_status(metrics, post_response.status_code)
        if post_response.status_code >= 500:
            metrics.errors.append(f"hitl-post {session_id}: {post_response.status_code}")
            return

        pending_seen = await _poll_until(
            lambda: _pending_approval(resume_client, headers, team_id, session_id)
        )
        if not pending_seen:
            metrics.errors.append(f"hitl {session_id}: no pending approval")
            return

        resolve_response = await resume_client.post(
            f"/api/v2/teams/{team_id}/sessions/{session_id}/approvals/resolve",
            headers=headers,
            json={"decision": "approve"},
        )
        _record_status(metrics, resolve_response.status_code)

        completed = await _poll_until(
            lambda: _has_assistant_message(database, session_id)
        )
        if completed:
            metrics.hitl_completed += 1
            metrics.completed += 1
        else:
            metrics.errors.append(f"hitl {session_id}: resume timeout")

    tasks: list[asyncio.Task[None]] = []
    for index, session_id in enumerate(session_ids):
        use_sse = index < SSE_SESSION_COUNT
        use_hitl = SSE_SESSION_COUNT <= index < SSE_SESSION_COUNT + HITL_SESSION_COUNT

        if use_sse:
            sse_on_a = rng.choice([True, False])
            subscribe_client, produce_client = (
                (client_a, client_b) if sse_on_a else (client_b, client_a)
            )
            tasks.append(
                asyncio.create_task(run_sse(subscribe_client, produce_client, session_id, index))
            )
        elif use_hitl:
            # Deterministic cross-replica HITL: interrupt via A, resolve via B.
            tasks.append(asyncio.create_task(run_hitl(client_a, client_b, session_id, index)))
        else:
            client = client_a if rng.random() < 0.5 else client_b
            tasks.append(asyncio.create_task(run_normal(client, session_id, index)))

        # Throttle the spawn rate slightly so the DB is not hammered at t=0.
        if index % 25 == 24:
            await asyncio.sleep(0.05)

    await asyncio.gather(*tasks)
    metrics.duration_seconds = time.monotonic() - started
    metrics.deadlock_delta = (await _deadlocks(database)) - deadlock_before

    # -- Final completion sweep (authoritative, DB-side). ------------------------
    completed_in_db = await _assistant_messages(database, session_ids)
    metrics.completed = max(metrics.completed, completed_in_db)

    # -- Hard metric assertions. --------------------------------------------------
    assert metrics.five_xx == 0, f"5xx responses: {metrics.five_xx} ({metrics.errors[:5]})"
    assert metrics.deadlock_delta == 0, f"DB deadlocks: {metrics.deadlock_delta}"
    assert metrics.crossover_events == 0, f"cross-tenant crossover: {metrics.crossover_events}"
    assert metrics.completed == TOTAL_SESSIONS, (
        f"completion {metrics.completed}/{TOTAL_SESSIONS}; errors: {metrics.errors[:5]}"
    )
    assert metrics.sse_sessions_observed >= SSE_SESSION_COUNT - 2, (
        f"SSE observation shortfall: {metrics.sse_sessions_observed}/{SSE_SESSION_COUNT}"
    )
    assert metrics.hitl_completed == HITL_SESSION_COUNT, (
        f"HITL completion {metrics.hitl_completed}/{HITL_SESSION_COUNT}"
    )

    print(
        f"\n[LOADTEST] {metrics.completed}/{metrics.total} completed in "
        f"{metrics.duration_seconds:.1f}s | 5xx={metrics.five_xx} | "
        f"deadlocks={metrics.deadlock_delta} | crossover={metrics.crossover_events} | "
        f"sse={metrics.sse_sessions_observed} | hitl={metrics.hitl_completed}"
    )


def _record_status(metrics: LoadMetrics, status: int) -> None:
    metrics.status_codes[status] = metrics.status_codes.get(status, 0) + 1
    if status >= 500:
        metrics.five_xx += 1


async def _has_assistant_message(database: Database, session_id: uuid.UUID) -> bool:
    from sqlalchemy import select

    from ovo_server.models import Message, MessageKind, MessageRole

    async with database.session() as db:
        result = await db.execute(
            select(Message.id)
            .where(
                Message.session_id == session_id,
                Message.role == MessageRole.ASSISTANT,
                Message.kind == MessageKind.MESSAGE,
            )
            .limit(1)
        )
        return result.first() is not None


async def _pending_approval(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    team_id: str,
    session_id: uuid.UUID,
) -> bool:
    response = await client.get(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/approvals", headers=headers
    )
    return response.status_code == 200 and response.json().get("pending") is True
