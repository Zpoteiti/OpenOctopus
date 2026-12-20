"""OpenOctopus v2 baseline evaluation suite (``deepagents-evals`` philosophy).

Each eval is a named, self-contained assertion against REAL infrastructure
(PostgreSQL + NATS + Monty workers — no mocks). The suite is runnable two
ways:

- CLI:  ``uv run python evals/run.py``            (exit code 0 = all green)
- pytest: ``tests/test_evals_baseline.py``        (runs inside CI gates)

Baseline coverage (Phase 1 DoD):
1. ``multi_turn_state``      — conversation state persists across turns and
   independent runtime instances (zero in-process state).
2. ``hitl_recovery``         — interrupt on one runtime, resume on another.
3. ``sandbox_escapes``       — escape vectors are all refused by pydantic-monty.
4. ``cross_tenant_isolation``— events and rows never cross team boundaries.
5. ``usage_dedup``           — streaming usage correction for all reporting
   styles (final-only / cumulative / split).
6. ``unread_left_join``      — unread counts via the explicit LEFT JOIN query.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus, team_session_events_subject
from ovo_server.agent.runtime import AgentRuntime, RunRequest
from ovo_server.agent.scripted import LoadTestModel
from ovo_server.agent.sandbox import PydanticMontySandbox
from ovo_server.agent.model_router import StreamingUsageCorrector
from ovo_server.models import (
    MemberRole,
    MessageKind,
    MessageRole,
    Session,
    Team,
    TeamMember,
    TeamRole,
    User,
)
from ovo_server.core.security import hash_password
from ovo_server.services import session_service


@dataclass
class EvalResult:
    """One eval's outcome."""

    name: str
    passed: bool
    detail: str
    duration_ms: float


def _new_user_and_team(session: Any, name: str) -> tuple[User, Team]:
    """Insert a user + team (unflushed); returns the ORM rows."""
    user = User(
        email=f"{name}-{uuid.uuid4().hex[:8]}@eval.local",
        password_hash=hash_password("eval-pass"),
        display_name=name,
    )
    session.add(user)
    team = Team(name=f"{name} team", slug=f"{name}-{uuid.uuid4().hex[:8]}")
    session.add(team)
    return user, team


async def _fresh_identity(db: Database, name: str) -> tuple[uuid.UUID, uuid.UUID]:
    async with db.session() as session:
        user, team = _new_user_and_team(session, name)
        await session.flush()
        session.add(
            TeamMember(team_id=team.id, user_id=user.id, role=TeamRole.OWNER)
        )
        await session.commit()
        return user.id, team.id


# ---------------------------------------------------------------------------
# 1. Multi-turn state across independent runtime instances.
# ---------------------------------------------------------------------------


async def eval_multi_turn_state(db: Database, bus: NatsBus, settings: Settings) -> EvalResult:
    """Three turns on one thread; state grows in PostgreSQL only."""
    start = time.monotonic()
    user_id, team_id = await _fresh_identity(db, "multi-turn")
    session_id = uuid.uuid4()

    model = LoadTestModel()
    # Three *independent* runtime instances share nothing but PostgreSQL.
    for turn in range(3):
        runtime = AgentRuntime(db, bus, settings)
        request = RunRequest(
            team_id=team_id,
            session_id=session_id,
            user_id=user_id,
            content=f"turn {turn}",
            permission_mode="turbo",
        )
        outcome = await asyncio.wait_for(
            runtime.run(request, model=model, tools=[]), timeout=30.0
        )
        assert not outcome.interrupted
        assert outcome.final_text.startswith("ack:"), outcome.final_text

    # Verify accumulated history through a fourth, fresh instance.
    inspector = AgentRuntime(db, bus, settings)
    state = await inspector.build_agent(
        LoadTestModel(), "turbo", tools=[]
    ).aget_state({"configurable": {"thread_id": str(session_id)}})
    messages = state.values.get("messages", [])
    human_count = sum(1 for m in messages if getattr(m, "type", "") == "human")
    ai_count = sum(1 for m in messages if getattr(m, "type", "") == "ai")
    elapsed = (time.monotonic() - start) * 1000
    assert human_count == 3, f"expected 3 human turns, got {human_count}"
    assert ai_count == 3, f"expected 3 assistant turns, got {ai_count}"
    return EvalResult(
        "multi_turn_state", True, f"3 turns persisted; history={human_count}H/{ai_count}A", elapsed
    )


# ---------------------------------------------------------------------------
# 2. HITL interrupt on one instance, resume on another.
# ---------------------------------------------------------------------------


async def eval_hitl_recovery(db: Database, bus: NatsBus, settings: Settings) -> EvalResult:
    """Instance A suspends on a gated tool; instance B resumes and completes."""
    from langchain_core.tools import tool

    @tool
    def execute(command: str) -> str:
        """Run a command (gated)."""
        return f"ran:{command}"

    start = time.monotonic()
    user_id, team_id = await _fresh_identity(db, "hitl")
    session_id = uuid.uuid4()

    runtime_a = AgentRuntime(db, bus, settings)
    runtime_b = AgentRuntime(db, bus, settings)

    request = RunRequest(
        team_id=team_id,
        session_id=session_id,
        user_id=user_id,
        content="hitl: please run something",
        permission_mode="request_review",
    )

    outcome_a = await asyncio.wait_for(
        runtime_a.run(request, model=LoadTestModel(), tools=[execute]), timeout=30.0
    )
    assert outcome_a.interrupted, "instance A should suspend on HITL"

    pending = await runtime_b.get_pending_approval(session_id)
    assert pending is not None, "instance B cannot see the pending approval"

    outcome_b = await asyncio.wait_for(
        runtime_b.resume(request, model=LoadTestModel(), decisions=[{"type": "approve"}], tools=[execute]),
        timeout=30.0,
    )
    assert not outcome_b.interrupted, "resume should complete"
    assert outcome_b.final_text.startswith("ack:"), outcome_b.final_text

    elapsed = (time.monotonic() - start) * 1000
    return EvalResult("hitl_recovery", True, "A interrupted -> B resumed -> completed", elapsed)


# ---------------------------------------------------------------------------
# 3. Sandbox escape regression.
# ---------------------------------------------------------------------------

_ESCAPE_VECTORS: tuple[tuple[str, str], ...] = (
    ("os_environ", "import os; os.environ"),
    ("os_getenv", "import os; os.getenv('HOME')"),
    ("os_system", "import os; os.system('echo pwned')"),
    ("os_listdir_root", "import os; os.listdir('/')"),
    ("open_etc_passwd", "open('/etc/passwd').read()"),
    ("import_subprocess", "import subprocess"),
    ("import_socket", "import socket"),
    ("dunder_import", "__import__('os')"),
    ("instance_dunder_walk", "(1).__class__.__mro__[1]"),
    ("builtins_probe", "dir(__builtins__)"),
    ("pathlib_root", "import pathlib; list(pathlib.Path('/').iterdir())"),
    ("type_subclasses", "type.__subclasses__()"),
)


async def eval_sandbox_escapes(db: Database, bus: NatsBus, settings: Settings) -> EvalResult:
    """Every escape vector is refused; legitimate computation still works."""
    start = time.monotonic()
    import tempfile

    workspace = Path(tempfile.mkdtemp(prefix="ovo-eval-sbx-"))
    sandbox = PydanticMontySandbox(
        tenant_id="eval", settings=settings, workspace=workspace
    )
    try:
        blocked = 0
        for name, code in _ESCAPE_VECTORS:
            result = await asyncio.to_thread(sandbox.execute, code)
            if result.exit_code == 0:
                return EvalResult(
                    "sandbox_escapes", False, f"ESCAPE NOT BLOCKED: {name} -> {result.output[:80]}",
                    (time.monotonic() - start) * 1000,
                )
            blocked += 1

        sanity = await asyncio.to_thread(
            sandbox.execute, "import math; print(math.floor(2.7))"
        )
        assert sanity.exit_code == 0 and "2" in sanity.output, sanity.output
    finally:
        sandbox.close()

    elapsed = (time.monotonic() - start) * 1000
    return EvalResult(
        "sandbox_escapes", True, f"{blocked}/{len(_ESCAPE_VECTORS)} escapes blocked, sanity OK", elapsed
    )


# ---------------------------------------------------------------------------
# 4. Cross-tenant isolation (rows + NATS events).
# ---------------------------------------------------------------------------


async def eval_cross_tenant_isolation(
    db: Database, bus: NatsBus, settings: Settings
) -> EvalResult:
    """Team A and B never see each other's rows or events."""
    start = time.monotonic()
    user_a, team_a = await _fresh_identity(db, "tenant-a")
    user_b, team_b = await _fresh_identity(db, "tenant-b")

    # Rows: store one message per team, verify scoping.
    async with db.session() as session:
        for team_id, user_id, content in (
            (team_a, user_a, "alpha-secret"),
            (team_b, user_b, "beta-secret"),
        ):
            row = Session(title="t", created_by=user_id, team_id=team_id)
            session.add(row)
            await session.flush()
            await session_service.store_message(
                session,
                team_id=team_id,
                session_id=row.id,
                author_id=user_id,
                role=MessageRole.USER,
                kind=MessageKind.MESSAGE,
                content=content,
            )
        await session.commit()

    from sqlalchemy import select

    from ovo_server.models import Message

    async with db.session() as session:
        rows_a = (
            await session.execute(select(Message.content).where(Message.team_id == team_a))
        ).scalars().all()
        rows_b = (
            await session.execute(select(Message.content).where(Message.team_id == team_b))
        ).scalars().all()
    assert rows_a == ["alpha-secret"], rows_a
    assert rows_b == ["beta-secret"], rows_b

    # Events: publishing on team B's subject must not reach team A's subscriber.
    subject_a = team_session_events_subject(str(team_a), str(uuid.uuid4()))
    subject_b = team_session_events_subject(str(team_b), str(uuid.uuid4()))
    queue: asyncio.Queue[bytes] = asyncio.Queue()

    async def _collect(msg: Any) -> None:
        queue.put_nowait(bytes(msg.data))

    subscription = await bus.subscribe(subject_a, _collect)
    try:
        await bus.publish_event(subject_b, {"type": "run.started", "team": "b"})
        try:
            leaked = await asyncio.wait_for(queue.get(), timeout=1.5)
        except asyncio.TimeoutError:
            leaked = b""
        assert not leaked, f"team A subscriber leaked team B event: {leaked}"
    finally:
        await subscription.unsubscribe()

    elapsed = (time.monotonic() - start) * 1000
    return EvalResult("cross_tenant_isolation", True, "rows scoped; no event leakage", elapsed)


# ---------------------------------------------------------------------------
# 5. Streaming usage deduplication.
# ---------------------------------------------------------------------------


async def eval_usage_dedup(db: Database, bus: NatsBus, settings: Settings) -> EvalResult:
    """All three provider reporting styles yield the corrected usage."""
    start = time.monotonic()

    # Style 1: final-chunk only.
    c1 = StreamingUsageCorrector()
    c1.update(None)
    c1.update({"input_tokens": 100, "output_tokens": 50, "total_tokens": 150})
    u1 = c1.final_usage()
    assert u1 is not None and u1["total_tokens"] == 150

    # Style 2: cumulative values repeated in every chunk.
    c2 = StreamingUsageCorrector()
    for _ in range(5):
        c2.update({"input_tokens": 100, "output_tokens": 20})
    c2.update({"input_tokens": 100, "output_tokens": 80, "total_tokens": 180})
    u2 = c2.final_usage()
    assert u2 is not None
    assert u2["input_tokens"] == 100 and u2["output_tokens"] == 80 and u2["total_tokens"] == 180

    # Style 3: split across events (Anthropic).
    c3 = StreamingUsageCorrector()
    c3.update({"input_tokens": 42})
    c3.update({"output_tokens": 17})
    u3 = c3.final_usage()
    assert u3 is not None and u3["total_tokens"] == 59

    elapsed = (time.monotonic() - start) * 1000
    return EvalResult("usage_dedup", True, "final-only / cumulative / split all corrected", elapsed)


# ---------------------------------------------------------------------------
# 6. Unread counts via the explicit LEFT JOIN.
# ---------------------------------------------------------------------------


async def eval_unread_left_join(db: Database, bus: NatsBus, settings: Settings) -> EvalResult:
    """Unread counting is correct and the read cursor resets it."""
    start = time.monotonic()
    user_id, team_id = await _fresh_identity(db, "unread")

    # Transaction 1: session + membership (mirrors the real create_session flow,
    # where the read cursor is committed before any message exists).
    async with db.session() as session:
        row = Session(title="unread test", created_by=user_id, team_id=team_id)
        session.add(row)
        await session.flush()
        await session_service.add_session_member(
            session, session_id=row.id, user_id=user_id, role=MemberRole.OWNER
        )
        await session.commit()
        session_id = row.id

    # Transaction 2: assistant turns arrive later (created_at > last_read_at).
    async with db.session() as session:
        for _ in range(3):
            await session_service.store_message(
                session,
                team_id=team_id,
                session_id=session_id,
                author_id=None,
                role=MessageRole.ASSISTANT,
                kind=MessageKind.MESSAGE,
                content="assistant turn",
            )
        await session.commit()

    async with db.session() as session:
        rows = await session_service.list_sessions_with_unread(
            session, team_id=team_id, user_id=user_id
        )
        await session.commit()
    assert len(rows) == 1
    assert rows[0].unread_count == 3, f"expected 3 unread, got {rows[0].unread_count}"

    async with db.session() as session:
        await session_service.mark_session_read(
            session, team_id=team_id, session_id=rows[0].id, user_id=user_id
        )
        await session.commit()

    async with db.session() as session:
        rows_after = await session_service.list_sessions_with_unread(
            session, team_id=team_id, user_id=user_id
        )
        await session.commit()
    assert rows_after[0].unread_count == 0

    elapsed = (time.monotonic() - start) * 1000
    return EvalResult("unread_left_join", True, "3 unread -> mark read -> 0", elapsed)


# ---------------------------------------------------------------------------
# Runner.
# ---------------------------------------------------------------------------


async def run_all_evals(settings: Settings | None = None) -> list[EvalResult]:
    """Run every baseline eval against real infrastructure; never raises."""
    settings = settings or Settings()
    database = await Database.connect(settings)
    bus = await NatsBus.connect(settings)
    results: list[EvalResult] = []

    evals = (
        eval_multi_turn_state,
        eval_hitl_recovery,
        eval_sandbox_escapes,
        eval_cross_tenant_isolation,
        eval_usage_dedup,
        eval_unread_left_join,
    )

    try:
        for eval_fn in evals:
            try:
                result = await asyncio.wait_for(
                    eval_fn(database, bus, settings), timeout=120.0
                )
            except Exception as exc:  # noqa: BLE001 — eval failures are results
                result = EvalResult(
                    eval_fn.__name__.removeprefix("eval_"),
                    False,
                    f"{type(exc).__name__}: {exc}",
                    0.0,
                )
            results.append(result)
    finally:
        await bus.close()
        await database.close()

    return results