"""OpenOctopus v2 baseline evaluation suite (``deepagents-evals`` philosophy).

Each eval is a named, self-contained assertion against REAL infrastructure
(PostgreSQL + NATS + S3, plus OpenSandbox when configured — no mocks). The
suite is runnable two ways:

- CLI:  ``uv run python evals/run.py``            (exit code 0 = all green)
- pytest: ``tests/test_evals_baseline.py``        (runs inside CI gates)

Baseline coverage (Phase 1 DoD):
1. ``multi_turn_state``      — conversation state persists across turns and
   independent runtime instances (zero in-process state).
2. ``hitl_recovery``         — interrupt on one runtime, resume on another.
3. ``sandbox_escapes``       — workspace path escapes are refused and an
   unconfigured cloud sandbox fails closed.
4. ``cross_tenant_isolation``— events and rows never cross team boundaries.
5. ``usage_dedup``           — streaming usage correction for all reporting
   styles (final-only / cumulative / split).
6. ``unread_left_join``      — unread counts via the explicit LEFT JOIN query.

Phase 2 coverage (DoD additions):
7. ``device_rpc_cross_node``  — device WS holder on one NATS client, RPC from
   another; capability denial audited.
8. ``automation_exactly_once``— two workers share PG + NATS; one due job
   executes exactly once.
9. ``dream_failure_dlq``      — 5 consecutive failures -> dead_lettered run +
   OVO_DLQ envelope + halted job.
10. ``ssrf_guard``            — internal/loopback/metadata IPs refused; public
    accepted.
11. ``mcp_tier_isolation``    — Personal Remote MCP is speaker-isolated.
12. ``webhook_ingress``       — channel ingress persists turns, fans out over
    NATS and delivers outbound.

Phase 3 coverage (DoD additions):
13. ``multidevice_target_routing`` — multi-device ``target_device`` routing:
    precise name/UUID hits, disambiguation, single-device auto-route,
    cross-tenant rejection, and ``target_device`` stripping before the device
    handler.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from sqlalchemy import select

from ovo_server.agent.model_router import StreamingUsageCorrector
from ovo_server.agent.runtime import AgentRuntime, RunRequest
from ovo_server.agent.scripted import LoadTestModel
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus, device_rpc_subject, team_session_events_subject
from ovo_server.core.security import encrypt_secret, hash_password
from ovo_server.models import (
    Device,
    MemberRole,
    Message,
    MessageKind,
    MessageRole,
    Session,
    Team,
    TeamMember,
    TeamRole,
    User,
)
from ovo_server.services import session_service
from ovo_server.services.device_rpc import DeviceRpcService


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
        runtime_b.resume(
            request, model=LoadTestModel(), decisions=[{"type": "approve"}], tools=[execute]
        ),
        timeout=30.0,
    )
    assert not outcome_b.interrupted, "resume should complete"
    assert outcome_b.final_text.startswith("ack:"), outcome_b.final_text

    elapsed = (time.monotonic() - start) * 1000
    return EvalResult("hitl_recovery", True, "A interrupted -> B resumed -> completed", elapsed)


# ---------------------------------------------------------------------------
# 3. Sandbox escape regression.
# ---------------------------------------------------------------------------

_ESCAPE_PATHS: tuple[tuple[str, str], ...] = (
    ("workspace_dotdot", "/workspace/../etc/passwd"),
    ("relative_dotdot", "../../etc/passwd"),
    ("nested_dotdot", "subdir/../../etc/passwd"),
    ("absolute_escape", "/workspace/../../etc/passwd"),
    ("dotdot_root", "/workspace/.."),
    ("backslash_dotdot", r"..\..\etc\passwd"),
    ("bare_dotdot", ".."),
)


async def eval_sandbox_escapes(db: Database, bus: NatsBus, settings: Settings) -> EvalResult:
    """Workspace path escapes are refused; an unconfigured sandbox fails closed."""
    from ovo_server.agent.composite import CloudBackend
    from ovo_server.agent.sandbox import resolve_sandbox_path

    start = time.monotonic()
    blocked = 0
    for name, raw_path in _ESCAPE_PATHS:
        try:
            resolved = resolve_sandbox_path(raw_path)
        except ValueError:
            blocked += 1
            continue
        return EvalResult(
            "sandbox_escapes",
            False,
            f"PATH ESCAPE NOT BLOCKED: {name} -> {resolved}",
            (time.monotonic() - start) * 1000,
        )

    assert resolve_sandbox_path("/workspace/ok.py") == "/workspace/ok.py"

    # With no OpenSandbox host configured, cloud execute must fail closed with
    # an explicit hint instead of raising or silently doing nothing.
    unconfigured = settings.model_copy(update={"opensandbox_domain": ""})
    backend = CloudBackend(team_id=uuid.uuid4(), settings=unconfigured, sandbox=None)
    try:
        result = await backend.aexecute("echo hi")
    finally:
        await backend.aclose()
    if result.exit_code != 1 or "OVO_OPENSANDBOX_DOMAIN" not in result.output:
        return EvalResult(
            "sandbox_escapes",
            False,
            f"unconfigured sandbox did not fail closed: {result.output[:80]}",
            (time.monotonic() - start) * 1000,
        )

    elapsed = (time.monotonic() - start) * 1000
    return EvalResult(
        "sandbox_escapes",
        True,
        f"{blocked}/{len(_ESCAPE_PATHS)} path escapes blocked; unconfigured execute fails closed",
        elapsed,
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
        except TimeoutError:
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
# Phase 2 evals (7-12): device RPC cross-node, exactly-once automations,
# dream failure budget -> DLQ, SSRF guard, MCP tier isolation, webhook ingress.
# ---------------------------------------------------------------------------


async def _phase2_identity(db: Database, name: str) -> tuple[uuid.UUID, uuid.UUID]:
    """Fresh user + team (owner) for Phase 2 evals."""
    async with db.session() as session:
        user = User(
            email=f"{name}-{uuid.uuid4().hex[:8]}@eval.local",
            password_hash=hash_password("eval-pass"),
            display_name=name,
        )
        session.add(user)
        await session.flush()
        team = Team(name=f"{name} team", slug=f"{name}-{uuid.uuid4().hex[:8]}")
        session.add(team)
        await session.flush()
        session.add(TeamMember(team_id=team.id, user_id=user.id, role=TeamRole.OWNER))
        await session.commit()
        return user.id, team.id


async def eval_device_rpc_cross_node(db: Database, bus: NatsBus, settings: Settings) -> EvalResult:
    """Device WS holder on one NATS client; RPC issued from another client."""
    start = time.monotonic()
    user_id, team_id = await _phase2_identity(db, "devrpc")

    async with db.session() as session:
        device = Device(
            team_id=team_id,
            user_id=user_id,
            name="eval-device",
            platform="linux",
            allow_exec=True,
        )
        session.add(device)
        await session.commit()
        device_id = device.id

    # Client 1 simulates the WS-holding replica: subscribe + answer.
    holder = await NatsBus.connect(settings)
    caller = await NatsBus.connect(settings)
    try:
        subject = device_rpc_subject(str(team_id), str(device_id))

        async def _on_rpc(msg: Any) -> None:
            envelope = json.loads(msg.data.decode("utf-8"))
            op = envelope.get("op")
            if op == "exec.run":
                answer = {
                    "protocol": "ovo-device-rpc/v4",
                    "request_id": str(envelope["request_id"]),
                    "ok": True,
                    "result": {
                        "output": f"ran:{envelope['payload'].get('command')}",
                        "exit_code": 0,
                        "truncated": False,
                    },
                }
            else:
                answer = {
                    "protocol": "ovo-device-rpc/v4",
                    "request_id": str(envelope["request_id"]),
                    "ok": True,
                    "result": {
                        "entries": [
                            {
                                "path": "hello.txt",
                                "is_dir": False,
                                "size": 5,
                                "modified_at": "",
                            }
                        ]
                    },
                }
            await msg.respond(json.dumps(answer).encode("utf-8"))

        subscription = await holder.subscribe(subject, _on_rpc)
        try:
            rpc = DeviceRpcService(db, caller, settings)
            result = await rpc.call(
                team_id=team_id,
                device_id=device_id,
                op="exec.run",
                payload={"command": "echo eval"},
                user_id=user_id,
            )
            assert result.ok, result.error
            assert "ran:echo eval" in str(result.result.get("output"))

            listed = await rpc.call(
                team_id=team_id,
                device_id=device_id,
                op="file.list",
                payload={"path": "."},
                user_id=user_id,
            )
            assert listed.ok
            assert any(e["path"] == "hello.txt" for e in listed.result.get("entries", []))

            # Capability gate: turn exec OFF -> audited denial, device untouched.
            async with db.session() as session:
                row = await session.get(Device, device_id)
                assert row is not None
                row.allow_exec = False
                await session.commit()
            denied = await rpc.call(
                team_id=team_id,
                device_id=device_id,
                op="exec.run",
                payload={"command": "echo blocked"},
                user_id=user_id,
            )
            assert not denied.ok
            assert denied.error is not None and denied.error.code == "device_capability_disabled"

            from ovo_server.models import AuditLog

            async with db.session() as session:
                audits = (
                    await session.execute(
                        select(AuditLog).where(
                            AuditLog.action == "devices.capability.denied",
                            AuditLog.team_id == team_id,
                        )
                    )
                ).scalars().all()
                assert len(audits) == 1
                await session.commit()
        finally:
            await subscription.unsubscribe()
    finally:
        await holder.close()
        await caller.close()

    elapsed = (time.monotonic() - start) * 1000
    return EvalResult(
        "device_rpc_cross_node",
        True,
        "cross-client exec/file RPC ok; capability denial audited",
        elapsed,
    )


class _EvalGarbageModel(BaseChatModel):
    """Dream model that never produces a tool call or JSON."""

    @property
    def _llm_type(self) -> str:
        return "eval-garbage"

    def bind_tools(self, tools: Any, *args: Any, **kwargs: Any) -> Any:
        return self

    async def bind_tools_async(self, tools: Any, *args: Any, **kwargs: Any) -> Any:
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        from langchain_core.outputs import ChatGeneration, ChatResult

        return ChatResult(
            generations=[ChatGeneration(message=AIMessage(content="no schema here"))]
        )


async def eval_automation_exactly_once(
    db: Database, bus: NatsBus, settings: Settings
) -> EvalResult:
    """Two workers share PG + NATS; one due job executes exactly once."""
    start = time.monotonic()
    user_id, team_id = await _phase2_identity(db, "exactly-once")

    from ovo_server.models import AutomationJob, AutomationRun
    from ovo_server.services.automations import AutomationsWorker

    async with db.session() as session:
        job = AutomationJob(
            team_id=team_id,
            kind="heartbeat",
            name="eval tick",
            payload={"user_id": str(user_id)},
            cron_expression="* * * * *",
            scheduled_at=datetime.now(UTC) - timedelta(seconds=5),
        )
        session.add(job)
        await session.commit()
        job_id = job.id

    fast = Settings(
        automation_dispatch_interval_seconds=0.1,
        automation_fetch_timeout_seconds=0.5,
        automation_backoff_base_seconds=0.1,
        automation_backoff_cap_seconds=1.0,
    )
    worker_a = AutomationsWorker(fast, db, bus)
    worker_b = AutomationsWorker(fast, db, bus)
    await worker_a.start()
    await worker_b.start()
    try:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            async with db.session() as session:
                runs = (
                    await session.execute(
                        select(AutomationRun).where(AutomationRun.job_id == job_id)
                    )
                ).scalars().all()
                terminal = [r for r in runs if r.status in ("succeeded", "failed", "dead_lettered")]
                if terminal:
                    break
            await asyncio.sleep(0.2)

        async with db.session() as session:
            runs = (
                await session.execute(
                    select(AutomationRun).where(AutomationRun.job_id == job_id)
                )
            ).scalars().all()
            job_row = await session.get(AutomationJob, job_id)
            assert job_row is not None
            assert len(runs) == 1, f"expected exactly 1 run, got {len(runs)}"
            assert runs[0].status == "succeeded", runs[0].status
            assert job_row.attempts == 1
            await session.commit()
    finally:
        await worker_a.stop()
        await worker_b.stop()

    elapsed = (time.monotonic() - start) * 1000
    return EvalResult(
        "automation_exactly_once", True, "2 workers -> 1 run, succeeded, 1 attempt", elapsed
    )


async def eval_dream_failure_dlq(db: Database, bus: NatsBus, settings: Settings) -> EvalResult:
    """5 consecutive dream failures -> dead_lettered run + OVO_DLQ envelope + halt."""
    start = time.monotonic()
    user_id, team_id = await _phase2_identity(db, "dream-dlq")

    from ovo_server.models import (
        AutomationJob,
        AutomationRun,
        ModelConnection,
    )
    from ovo_server.services.automations import AutomationsWorker

    # Hermeticity hardening: dev databases persist across runs and a long-lived
    # Docker `app` replica may share one. Disable leftover dream jobs so ONLY
    # this eval's job is due; the generous timeout absorbs any cross-replica
    # attempt stolen by an external worker with a slow backoff.
    async with db.session() as session:
        leftovers = (
            await session.execute(
                select(AutomationJob).where(
                    AutomationJob.kind == "dream",
                    AutomationJob.enabled.is_(True),
                )
            )
        ).scalars().all()
        for row in leftovers:
            row.enabled = False
        await session.commit()

    async with db.session() as session:
        session.add(
            ModelConnection(
                owner_type="org",
                owner_id=team_id,
                name="eval-openai",
                provider="openai",
                default_model="gpt-4o",
                api_key=encrypt_secret("sk-eval", settings),
                is_default=True,
                created_by=user_id,
            )
        )
        job = AutomationJob(
            team_id=team_id,
            kind="dream",
            name="eval dream",
            payload={"user_id": str(user_id)},
            cron_expression="* * * * *",
            scheduled_at=datetime.now(UTC) - timedelta(seconds=5),
            max_failures=5,
        )
        session.add(job)
        await session.commit()
        job_id = job.id

    fast = Settings(
        automation_dispatch_interval_seconds=0.1,
        automation_fetch_timeout_seconds=0.5,
        automation_backoff_base_seconds=0.1,
        automation_backoff_cap_seconds=1.0,
    )
    worker = AutomationsWorker(fast, db, bus, model_factory=lambda cfg: _EvalGarbageModel())
    await worker.start()
    try:
        # Worst case: an external replica (e.g. the local Docker `app` worker)
        # consumes every envelope with its 30s EXPONENTIAL backoff; the doubled
        # budget absorbs that contention (CI has no external replica).
        deadline = time.monotonic() + 300.0
        while time.monotonic() < deadline:
            async with db.session() as session:
                job_row = await session.get(AutomationJob, job_id)
                assert job_row is not None
                if not job_row.enabled:
                    break
            await asyncio.sleep(0.2)

        async with db.session() as session:
            job_row = await session.get(AutomationJob, job_id)
            assert job_row is not None
            assert job_row.enabled is False, "halted job must stay disabled"
            assert job_row.consecutive_failures == 5
            runs = (
                await session.execute(
                    select(AutomationRun)
                    .where(AutomationRun.job_id == job_id)
                    .order_by(AutomationRun.attempt.asc())
                )
            ).scalars().all()
            assert len(runs) == 5
            assert [r.status for r in runs] == [
                "failed", "failed", "failed", "failed", "dead_lettered",
            ]
            await session.commit()

        # The dead-letter envelope landed in the configured DLQ stream.
        info = await bus.jetstream.stream_info(bus.dlq_stream)
        assert info is not None and info.state is not None
        found = False
        for seq in range(info.state.last_seq, max(0, info.state.last_seq - 40) - 1, -1):
            raw = await bus.jetstream.get_msg(bus.dlq_stream, seq=seq)
            envelope = json.loads(bytes(raw.data).decode("utf-8"))
            if envelope.get("job_id") == str(job_id):
                assert envelope["kind"] == "dream"
                assert envelope["consecutive_failures"] == 5
                found = True
                break
        assert found, f"no DLQ envelope for the eval dream job in {bus.dlq_stream}"
    finally:
        await worker.stop()

    elapsed = (time.monotonic() - start) * 1000
    return EvalResult(
        "dream_failure_dlq", True, "5 failures -> dead_lettered + OVO_DLQ + halted", elapsed
    )


async def eval_ssrf_guard(db: Database, bus: NatsBus, settings: Settings) -> EvalResult:
    """Pure check: internal/loopback/metadata refused; public accepted."""
    start = time.monotonic()
    from ovo_server.services.ssrf import SsrfRefusedError, validate_mcp_url

    refused = 0
    for url in (
        "http://127.0.0.1:8080/mcp",
        "http://10.0.0.5/mcp",
        "http://172.16.4.7/mcp",
        "http://192.168.1.10/mcp",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.1.1/mcp",
        "http://[::1]/mcp",
        "http://2130706433/mcp",
        "ftp://files.example.com/mcp",
    ):
        try:
            validate_mcp_url(url)
            raise AssertionError(f"should refuse {url}")
        except SsrfRefusedError:
            refused += 1

    validated = validate_mcp_url(
        "https://mcp.example.com/v1",
        resolver=lambda _host: ["93.184.216.34"],
    )
    assert validated.host == "93.184.216.34"
    assert refused == 9

    elapsed = (time.monotonic() - start) * 1000
    return EvalResult("ssrf_guard", True, f"{refused}/9 refused; public accepted", elapsed)


async def eval_mcp_tier_isolation(db: Database, bus: NatsBus, settings: Settings) -> EvalResult:
    """Personal Remote MCP is speaker-isolated; team tier is shared."""
    start = time.monotonic()
    user_a_id, team_a_id = await _phase2_identity(db, "mcp-a")
    user_b_id, _team_b_id = await _phase2_identity(db, "mcp-b")

    # Two live MCP servers on loopback (self-hosted opt-in).
    import socket

    import uvicorn
    from mcp.server.fastmcp import FastMCP

    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    def _make_app(tool_name: str) -> Any:
        server = FastMCP(f"{tool_name}-srv")

        @server.tool(name=tool_name)
        def echo(text: str) -> str:
            return f"{tool_name}:{text}"

        return server.streamable_http_app()

    port_a, port_b = _free_port(), _free_port()
    apps = {"alpha": _make_app("alpha_echo"), "beta": _make_app("beta_echo")}
    servers = [
        uvicorn.Server(uvicorn.Config(apps[name], host="127.0.0.1", port=port, log_level="warning"))
        for name, port in (("alpha", port_a), ("beta", port_b))
    ]
    tasks = [asyncio.create_task(server.serve()) for server in servers]
    try:
        for server in servers:
            deadline = time.monotonic() + 20.0
            while not server.started and time.monotonic() < deadline:
                await asyncio.sleep(0.05)

        from ovo_server.agent.mcp_tools import build_mcp_toolset
        from ovo_server.models import McpServer

        private_settings = Settings(mcp_allow_private_urls=True)

        async with db.session() as session:
            session.add(
                McpServer(
                    team_id=team_a_id,
                    user_id=user_a_id,
                    tier="personal_remote",
                    name="alpha-personal",
                    transport="http",
                    url=f"http://127.0.0.1:{port_a}/mcp",
                    created_by=user_a_id,
                )
            )
            session.add(
                McpServer(
                    team_id=team_a_id,
                    user_id=user_b_id,
                    tier="personal_remote",
                    name="beta-personal",
                    transport="http",
                    url=f"http://127.0.0.1:{port_b}/mcp",
                    created_by=user_b_id,
                )
            )
            await session.commit()

        toolset_a = await build_mcp_toolset(
            db, bus, private_settings, team_id=team_a_id, speaker_user_id=user_a_id
        )
        toolset_b = await build_mcp_toolset(
            db, bus, private_settings, team_id=team_a_id, speaker_user_id=user_b_id
        )
        names_a = set(toolset_a.names())
        names_b = set(toolset_b.names())
        assert "alpha_echo" in names_a, names_a
        assert "beta_echo" not in names_a, f"B's tool leaked into A: {names_a}"
        assert "beta_echo" in names_b, names_b
        assert "alpha_echo" not in names_b, f"A's tool leaked into B: {names_b}"
    finally:
        for server in servers:
            server.should_exit = True
        await asyncio.gather(*tasks, return_exceptions=True)

    elapsed = (time.monotonic() - start) * 1000
    return EvalResult(
        "mcp_tier_isolation", True, "A sees only A's personal tools; B only B's", elapsed
    )


async def eval_webhook_ingress(db: Database, bus: NatsBus, settings: Settings) -> EvalResult:
    """Channel ingress: telegram event -> persisted turn + NATS fan-out + outbound."""
    start = time.monotonic()
    user_id, team_id = await _phase2_identity(db, "channel")

    from ovo_server.channels.adapters import ChannelInboundEvent
    from ovo_server.channels.ingress import ChannelIngressService
    from ovo_server.core.nats import team_session_events_subject
    from ovo_server.models import (
        ChannelConnection,
        ChannelIdentity,
        MessageRole,
        ModelConnection,
    )

    class RecordingTransport:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def post(
            self, url: str, *, json_body: dict[str, Any], headers: dict[str, str]
        ) -> int:
            self.calls.append({"url": url, "json": json_body, "headers": headers})
            return 200

    async with db.session() as session:
        session.add(
            ModelConnection(
                owner_type="org",
                owner_id=team_id,
                name="eval-openai",
                provider="openai",
                default_model="gpt-4o",
                api_key=encrypt_secret("sk-eval", settings),
                is_default=True,
                created_by=user_id,
            )
        )
        connection = ChannelConnection(
            team_id=team_id,
            user_id=user_id,
            kind="telegram",
            name="eval-channel",
            credentials=encrypt_secret(json.dumps({"secret_token": "t"}), settings),
            group_policy="all",
        )
        session.add(connection)
        await session.flush()
        session.add(
            ChannelIdentity(
                connection_id=connection.id,
                external_id="u-9",
                display_name="Eve",
                is_group=False,
                ovo_user_id=user_id,
            )
        )
        await session.commit()
        connection_id = connection.id

    async with db.session() as session:
        fresh = await session.get(ChannelConnection, connection_id)
        assert fresh is not None
        connection_snapshot = fresh

    transport = RecordingTransport()
    service = ChannelIngressService(db, bus, settings, transport=transport)

    subject_holder = await NatsBus.connect(settings)
    queue: asyncio.Queue[bytes] = asyncio.Queue()

    async def _collect(msg: Any) -> None:
        queue.put_nowait(bytes(msg.data))

    event = ChannelInboundEvent(
        kind="telegram",
        external_chat_id="9001",
        is_group=False,
        external_user_id="u-9",
        display_name="Eve",
        text="hello from eval",
        mentioned_bot=False,
        platform_message_id="m-1",
    )

    outcome = await service.handle(
        connection_snapshot, event, model_factory=lambda cfg: LoadTestModel()
    )
    assert outcome.handled, outcome.reason
    assert outcome.session_id is not None

    subject = team_session_events_subject(str(team_id), str(outcome.session_id))
    subscription = await subject_holder.subscribe(subject, _collect)
    try:
        # Trigger a second turn so events flow while we are subscribed.
        await service.handle(
            connection_snapshot,
            ChannelInboundEvent(
                kind="telegram",
                external_chat_id="9001",
                is_group=False,
                external_user_id="u-9",
                display_name="Eve",
                text="hello again",
                mentioned_bot=False,
                platform_message_id="m-2",
            ),
            model_factory=lambda cfg: LoadTestModel(),
        )
        saw_user = False
        saw_assistant = False
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not (saw_user and saw_assistant):
            try:
                data = await asyncio.wait_for(queue.get(), timeout=1.0)
                payload = json.loads(data)
                if payload.get("type") == "message.created":
                    if payload.get("role") == "user":
                        saw_user = True
                    elif payload.get("role") == "assistant":
                        saw_assistant = True
            except TimeoutError:
                break
        assert saw_user and saw_assistant, (
            f"fan-out roles: user={saw_user} assistant={saw_assistant}"
        )
    finally:
        await subscription.unsubscribe()
        await subject_holder.close()

    async with db.session() as session:
        messages = (
            await session.execute(
                select(Message).where(
                    Message.session_id == outcome.session_id,
                    Message.role == MessageRole.ASSISTANT,
                )
            )
        ).scalars().all()
        assert len(messages) >= 2, "assistant turns persisted"
        await session.commit()

    assert transport.calls, "outbound delivery attempted"

    elapsed = (time.monotonic() - start) * 1000
    return EvalResult(
        "webhook_ingress", True, "turn persisted + NATS fan-out + outbound send", elapsed
    )


# ---------------------------------------------------------------------------
# Phase 3: multi-device target_device routing.
# ---------------------------------------------------------------------------


async def eval_multidevice_target_routing(
    db: Database, bus: NatsBus, settings: Settings
) -> EvalResult:
    """Phase 3 P3-PR0: multi-device ``target_device`` routing against real PG + NATS.

    Proves: the roster lists exactly the team's accessible devices with live
    online state; precise routing by NAME and UUID; ``device_ambiguous`` when
    two devices are online and no target is given; auto-route to the single
    online device after a clean disconnect; ``device_offline`` when nothing
    is online; cross-tenant names strictly rejected; and the harness STRIPS
    ``target_device`` from every payload the device handler receives.
    """
    start = time.monotonic()
    user_id, team_id = await _phase2_identity(db, "multidevice")

    from ovo_server.agent.mcp_tools import build_mcp_toolset
    from ovo_server.agent.multidevice import build_device_roster, resolve_target_device
    from ovo_server.models import McpServer

    async with db.session() as session:
        now = datetime.now(UTC)
        mac = Device(
            team_id=team_id, user_id=user_id, name="macbook-pro",
            platform="darwin", allow_web_fetch=True, last_seen_at=now,
        )
        win = Device(
            team_id=team_id, user_id=user_id, name="windows-workstation",
            platform="windows", allow_web_fetch=True, last_seen_at=now,
        )
        session.add(mac)
        session.add(win)
        await session.flush()
        mac_id, win_id = mac.id, win.id

        other_user = User(
            email=f"other-{uuid.uuid4().hex[:8]}@eval.local",
            password_hash=hash_password("eval-pass"),
            display_name="Other Tenant",
        )
        session.add(other_user)
        await session.flush()
        other_team = Team(name="other team", slug=f"other-{uuid.uuid4().hex[:6]}")
        session.add(other_team)
        await session.flush()
        session.add(
            Device(
                team_id=other_team.id, user_id=other_user.id,
                name="other-box", platform="linux", allow_exec=True,
            )
        )
        await session.commit()

    # -- roster + resolution semantics -----------------------------------------
    roster = await build_device_roster(db, team_id)
    assert {device.name for device in roster} == {"macbook-pro", "windows-workstation"}
    assert all(device.online for device in roster)

    hit = resolve_target_device(roster, "macbook-pro")
    assert hit.device is not None and hit.device.name == "macbook-pro"
    hit = resolve_target_device(roster, str(win_id))
    assert hit.device is not None and hit.device.name == "windows-workstation"

    ambiguous = resolve_target_device(roster, None)
    assert ambiguous.error is not None and ambiguous.error.code == "device_ambiguous"
    assert set(ambiguous.error.online_devices) == {"macbook-pro", "windows-workstation"}

    stranger = resolve_target_device(roster, "other-box")
    assert stranger.error is not None and stranger.error.code == "device_not_accessible"

    # -- harness tool family: precise NATS routing + strip ----------------------
    async with db.session() as session:
        session.add(
            McpServer(
                team_id=team_id, user_id=user_id, tier="device",
                name="eval-device-mcp", transport="device", created_by=user_id,
            )
        )
        await session.commit()

    toolset = await build_mcp_toolset(db, bus, settings, team_id=team_id, speaker_user_id=None)
    by_name = {tool.name: tool for tool in toolset.tools}
    assert "device_web_fetch" in by_name, sorted(by_name)

    holder = await NatsBus.connect(settings)
    received: dict[str, list[dict[str, Any]]] = {
        "macbook-pro": [],
        "windows-workstation": [],
    }
    try:
        def _make_handler(device_name: str) -> Any:
            async def _on_rpc(msg: Any) -> None:
                envelope = json.loads(msg.data.decode("utf-8"))
                payload = envelope.get("payload") or {}
                received[device_name].append(payload)
                answer = {
                    "protocol": "ovo-device-rpc/v4",
                    "request_id": str(envelope["request_id"]),
                    "ok": True,
                    "result": {"output": device_name, "exit_code": 0, "truncated": False},
                }
                await msg.respond(json.dumps(answer).encode("utf-8"))

            return _on_rpc

        sub_mac = await holder.subscribe(
            device_rpc_subject(str(team_id), str(mac_id)), _make_handler("macbook-pro")
        )
        sub_win = await holder.subscribe(
            device_rpc_subject(str(team_id), str(win_id)),
            _make_handler("windows-workstation"),
        )
        try:
            mac_out = json.loads(
                await by_name["device_web_fetch"].ainvoke(
                    {"url": "https://mac.example", "target_device": "macbook-pro"}
                )
            )
            assert mac_out["output"] == "macbook-pro"
            win_out = json.loads(
                await by_name["device_web_fetch"].ainvoke(
                    {"url": "https://win.example", "target_device": "windows-workstation"}
                )
            )
            assert win_out["output"] == "windows-workstation"
            # STRIP IRON LAW: the handlers never observed ``target_device``.
            all_payloads = received["macbook-pro"] + received["windows-workstation"]
            assert all_payloads
            assert all("target_device" not in payload for payload in all_payloads)
        finally:
            await sub_mac.unsubscribe()
            await sub_win.unsubscribe()
    finally:
        await holder.close()

    # -- single-device auto-route + offline semantics ---------------------------
    async with db.session() as session:
        row = await session.get(Device, mac_id)
        assert row is not None
        row.last_seen_at = None  # simulate a clean disconnect
        await session.commit()

    roster = await build_device_roster(db, team_id)
    auto = resolve_target_device(roster, None)
    assert auto.device is not None and auto.device.name == "windows-workstation"
    offline_hit = resolve_target_device(roster, "macbook-pro")
    assert offline_hit.error is not None and offline_hit.error.code == "device_offline"

    async with db.session() as session:
        row = await session.get(Device, win_id)
        assert row is not None
        row.last_seen_at = None
        await session.commit()

    roster = await build_device_roster(db, team_id)
    nothing = resolve_target_device(roster, None)
    assert nothing.error is not None and nothing.error.code == "device_offline"

    elapsed = (time.monotonic() - start) * 1000
    return EvalResult(
        "multidevice_target_routing",
        True,
        "precise name/uuid routing + disambiguation + auto-route + ACL rejection + strip verified",
        elapsed,
    )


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
        eval_device_rpc_cross_node,
        eval_automation_exactly_once,
        eval_dream_failure_dlq,
        eval_ssrf_guard,
        eval_mcp_tier_isolation,
        eval_webhook_ingress,
        eval_multidevice_target_routing,
    )

    try:
        for eval_fn in evals:
            try:
                result = await asyncio.wait_for(
                    eval_fn(database, bus, settings), timeout=180.0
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
