"""Automations integration tests (Phase 2 P2-PR2).

- REST CRUD for cron/dream/heartbeat jobs (validated cron syntax, 422s).
- **Dual-worker exactly-once hard gate**: two in-process ``AutomationsWorker``
  instances share the real PG + NATS; a due job is claimed by exactly one
  dispatcher (``FOR UPDATE SKIP LOCKED``) and executed exactly once (run
  ``queued -> running`` arbitration on top of JetStream competition).
- **Failure budget -> DLQ**: a dream job with an injected consecutive-failure
  model retries with exponential backoff; the 5th consecutive failure
  dead-letters the job into ``ovo.dlq.dream`` (OVO_DLQ stream), marks the run
  ``dead_lettered`` and disables the job — it never spins burning tokens.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from sqlalchemy import select

from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus, jobs_subject
from ovo_server.models import AutomationJob, AutomationRun
from ovo_server.services.automations import AutomationsWorker
from tests.conftest import auth_header, register_user, unique_name

# -- helpers ---------------------------------------------------------------------


async def _make_team(api_client: httpx.AsyncClient, token: str) -> str:
    response = await api_client.post(
        "/api/v2/teams", headers=auth_header(token), json={"name": unique_name("Auto Corp")}
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _wait_for(predicate: Any, timeout: float = 20.0, interval: float = 0.2) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        result = predicate()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return True
        await asyncio.sleep(interval)
    return False


class _GarbageDreamModel(BaseChatModel):
    """Dream model that never produces a tool call or JSON (always fails)."""

    @property
    def _llm_type(self) -> str:
        return "garbage-dream"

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
            generations=[
                ChatGeneration(message=AIMessage(content="I forgot to use the tool."))
            ]
        )


# -- REST CRUD ----------------------------------------------------------------------


async def _personal_space_id(api_client: httpx.AsyncClient, token: str) -> str:
    response = await api_client.get("/api/v2/teams/me/space", headers=auth_header(token))
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


async def test_automation_crud(api_client: httpx.AsyncClient) -> None:
    """Create/list/patch/delete personal jobs; invalid cron and missing prompt -> 422."""
    token, _ = await register_user(api_client, display_name="Automation Owner")
    team_id = await _personal_space_id(api_client, token)
    headers = auth_header(token)

    # Invalid cron -> 422.
    response = await api_client.post(
        f"/api/v2/teams/{team_id}/automations",
        headers=headers,
        json={"kind": "cron", "name": "bad", "cron_expression": "not a cron"},
    )
    assert response.status_code == 422, response.text

    # Cron without prompt -> 422.
    response = await api_client.post(
        f"/api/v2/teams/{team_id}/automations",
        headers=headers,
        json={"kind": "cron", "name": "no-prompt", "cron_expression": "* * * * *"},
    )
    assert response.status_code == 422, response.text

    # Valid cron job.
    response = await api_client.post(
        f"/api/v2/teams/{team_id}/automations",
        headers=headers,
        json={
            "kind": "cron",
            "name": "nightly summary",
            "cron_expression": "0 3 * * *",
            "prompt": "Summarize today.",
        },
    )
    assert response.status_code == 201, response.text
    job = response.json()
    assert job["kind"] == "cron"
    assert job["enabled"] is True
    scheduled = datetime.fromisoformat(job["scheduled_at"])
    assert scheduled > datetime.now(UTC)

    # Dream + heartbeat jobs.
    for kind in ("dream", "heartbeat"):
        response = await api_client.post(
            f"/api/v2/teams/{team_id}/automations",
            headers=headers,
            json={"kind": kind, "name": f"{kind}-job", "cron_expression": "*/5 * * * *"},
        )
        assert response.status_code == 201, response.text

    # List (1 seeded default onboarding heartbeat + 3 created jobs).
    response = await api_client.get(f"/api/v2/teams/{team_id}/automations", headers=headers)
    assert response.status_code == 200, response.text
    jobs = response.json()
    assert len(jobs) == 4
    names = {item["name"] for item in jobs}
    assert "Integration Check-in" in names
    assert {"nightly summary", "dream-job", "heartbeat-job"}.issubset(names)

    # Patch: disable + reschedule.
    response = await api_client.patch(
        f"/api/v2/teams/{team_id}/automations/{job['id']}",
        headers=headers,
        json={"enabled": False, "cron_expression": "30 4 * * *"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["enabled"] is False

    # Patch with invalid cron -> 422.
    response = await api_client.patch(
        f"/api/v2/teams/{team_id}/automations/{job['id']}",
        headers=headers,
        json={"cron_expression": "99 * * * *"},
    )
    assert response.status_code == 422, response.text

    # Delete.
    response = await api_client.delete(
        f"/api/v2/teams/{team_id}/automations/{job['id']}", headers=headers
    )
    assert response.status_code == 204, response.text
    response = await api_client.get(
        f"/api/v2/teams/{team_id}/automations/{job['id']}", headers=headers
    )
    assert response.status_code == 404, response.text


async def test_automation_cross_team_isolation(api_client: httpx.AsyncClient) -> None:
    """Another user cannot see or touch these jobs, and org teams reject automations."""
    owner_token, _ = await register_user(api_client, display_name="Job Owner")
    owner_team = await _personal_space_id(api_client, owner_token)
    org_team = await _make_team(api_client, owner_token)
    outsider_token, _ = await register_user(api_client, display_name="Job Outsider")
    outsider_team = await _personal_space_id(api_client, outsider_token)

    org_denied = await api_client.post(
        f"/api/v2/teams/{org_team}/automations",
        headers=auth_header(owner_token),
        json={"kind": "heartbeat", "name": "org tick", "cron_expression": "* * * * *"},
    )
    assert org_denied.status_code == 403, org_denied.text

    response = await api_client.post(
        f"/api/v2/teams/{owner_team}/automations",
        headers=auth_header(owner_token),
        json={"kind": "heartbeat", "name": "private tick", "cron_expression": "* * * * *"},
    )
    assert response.status_code == 201, response.text
    job_id = response.json()["id"]

    response = await api_client.get(
        f"/api/v2/teams/{outsider_team}/automations", headers=auth_header(outsider_token)
    )
    assert response.status_code == 200
    outsider_jobs = response.json()
    assert job_id not in {item["id"] for item in outsider_jobs}
    assert [item["name"] for item in outsider_jobs] == ["Integration Check-in"]

    response = await api_client.get(
        f"/api/v2/teams/{outsider_team}/automations/{job_id}",
        headers=auth_header(outsider_token),
    )
    assert response.status_code == 404, response.text


# -- dual-worker exactly-once hard gate ---------------------------------------------


async def test_dual_workers_execute_once(
    database: Database, bus: NatsBus, settings: Settings
) -> None:
    """Two workers share PG + NATS; the due job runs exactly once."""
    # Identity for the job (direct DB).
    from ovo_server.core.security import hash_password
    from ovo_server.models import Team, TeamMember, TeamRole, User

    async with database.session() as db:
        user = User(
            email=f"auto-once-{uuid.uuid4().hex[:8]}@test.local",
            password_hash=hash_password("x"),
            display_name="Once User",
        )
        db.add(user)
        await db.flush()
        team = Team(name=f"once {uuid.uuid4().hex[:6]}", slug=f"once-{uuid.uuid4().hex[:6]}")
        db.add(team)
        await db.flush()
        db.add(TeamMember(team_id=team.id, user_id=user.id, role=TeamRole.OWNER))

        job = AutomationJob(
            team_id=team.id,
            kind="heartbeat",
            name="exactly-once tick",
            payload={"user_id": str(user.id)},
            cron_expression="* * * * *",
            scheduled_at=datetime.now(UTC) - timedelta(seconds=5),  # due NOW
        )
        db.add(job)
        await db.commit()
        job_id = job.id

    fast_settings = Settings(
        automation_dispatch_interval_seconds=0.1,
        automation_fetch_timeout_seconds=0.5,
        automation_backoff_base_seconds=0.1,
        automation_backoff_cap_seconds=1.0,
    )
    worker_a = AutomationsWorker(fast_settings, database, bus)
    worker_b = AutomationsWorker(fast_settings, database, bus)
    await worker_a.start()
    await worker_b.start()

    try:

        async def _terminal() -> bool:
            async with database.session() as db:
                runs = (
                    await db.execute(
                        select(AutomationRun).where(AutomationRun.job_id == job_id)
                    )
                ).scalars().all()
                return any(run.status in ("succeeded", "failed", "dead_lettered") for run in runs)

        completed = await _wait_for(_terminal, timeout=20.0)
        assert completed, "no run reached a terminal state"

        async with database.session() as db:
            runs = (
                await db.execute(
                    select(AutomationRun).where(AutomationRun.job_id == job_id)
                )
            ).scalars().all()
            job_row = await db.get(AutomationJob, job_id)
            assert job_row is not None

            # EXACTLY ONCE: one run, succeeded, one attempt.
            assert len(runs) == 1, f"expected 1 run, got {len(runs)}"
            assert runs[0].status == "succeeded", runs[0].status
            assert job_row.attempts == 1, f"attempts={job_row.attempts}"
            assert job_row.consecutive_failures == 0
            # The schedule advanced past now (no re-dispatch while in flight).
            assert job_row.scheduled_at > datetime.now(UTC)
            await db.commit()
    finally:
        await worker_a.stop()
        await worker_b.stop()


# -- failure budget -> DLQ ------------------------------------------------------------


async def test_dream_failure_budget_dead_letters(
    database: Database,
    bus: NatsBus,
    settings: Settings,
    scripted_factory: Any,
) -> None:
    """5 consecutive dream failures -> dead_lettered run + OVO_DLQ message + halt.

    The deterministic garbage model is installed process-wide (the session
    server's worker shares this process), so EVERY worker that picks up a
    message fails fast and identically — no network, no 600s provider hangs.
    """
    scripted_factory(lambda cfg: _GarbageDreamModel())

    from ovo_server.core.security import hash_password
    from ovo_server.models import Team, TeamMember, TeamRole, User

    # Hermeticity hardening: the local dev database persists across runs and
    # a long-lived Docker `app` replica may share it. Disable leftover dream
    # jobs from previous sessions so ONLY this test's job is due for dispatch
    # (any external replica that steals an attempt simply adds one failed run;
    # the generous timeout below absorbs the slow cross-replica backoff).
    async with database.session() as db:
        leftovers = (
            await db.execute(
                select(AutomationJob).where(
                    AutomationJob.kind == "dream",
                    AutomationJob.enabled.is_(True),
                )
            )
        ).scalars().all()
        for row in leftovers:
            row.enabled = False
        await db.commit()

    async with database.session() as db:
        user = User(
            email=f"dream-dlq-{uuid.uuid4().hex[:8]}@test.local",
            password_hash=hash_password("x"),
            display_name="Dream User",
        )
        db.add(user)
        await db.flush()
        team = Team(name=f"dream {uuid.uuid4().hex[:6]}", slug=f"dream-{uuid.uuid4().hex[:6]}")
        db.add(team)
        await db.flush()
        db.add(TeamMember(team_id=team.id, user_id=user.id, role=TeamRole.OWNER))

        from ovo_server.core.security import encrypt_secret
        from ovo_server.models import ModelConnection

        db.add(
            ModelConnection(
                owner_type="org",
                owner_id=team.id,
                name="test-openai",
                provider="openai",
                default_model="gpt-4o",
                api_key=encrypt_secret("sk-test-dummy", settings),
                is_default=True,
                created_by=user.id,
            )
        )

        job = AutomationJob(
            team_id=team.id,
            kind="dream",
            name="nightly dream",
            payload={"user_id": str(user.id)},
            cron_expression="* * * * *",
            scheduled_at=datetime.now(UTC) - timedelta(seconds=5),
            max_failures=5,
        )
        db.add(job)
        await db.commit()
        job_id = job.id

    fast_settings = Settings(
        automation_dispatch_interval_seconds=0.1,
        automation_fetch_timeout_seconds=0.5,
        automation_backoff_base_seconds=0.1,
        automation_backoff_cap_seconds=1.0,
    )
    worker = AutomationsWorker(
        fast_settings,
        database,
        bus,
        model_factory=lambda cfg: _GarbageDreamModel(),
    )
    await worker.start()

    try:

        async def _dead() -> bool:
            async with database.session() as db:
                job_row = await db.get(AutomationJob, job_id)
                return job_row is not None and not job_row.enabled

        # Worst case: an external replica (e.g. the local Docker `app` worker)
        # consumes every envelope with its 30s EXPONENTIAL backoff -> each
        # stolen attempt can cost 30-120s; 5 failures may exceed 250s. The
        # doubled budget absorbs that contention (CI has no external replica).
        dead = await _wait_for(_dead, timeout=300.0)
        if not dead:
            async with database.session() as db:
                job_row = await db.get(AutomationJob, job_id)
                runs = (
                    await db.execute(
                        select(AutomationRun)
                        .where(AutomationRun.job_id == job_id)
                        .order_by(AutomationRun.attempt.asc())
                    )
                ).scalars().all()
                print(
                    f"\n[DLQ-DEBUG] attempts={job_row.attempts if job_row else None} "
                    f"cf={job_row.consecutive_failures if job_row else None} "
                    f"enabled={job_row.enabled if job_row else None} "
                    f"scheduled={job_row.scheduled_at if job_row else None} "
                    f"runs={[(r.status, r.attempt, (r.error or '')[:60]) for r in runs]}"
                )
                await db.commit()
        assert dead, "job never dead-lettered"

        async with database.session() as db:
            job_row = await db.get(AutomationJob, job_id)
            assert job_row is not None
            assert job_row.enabled is False, "halted job must stay disabled"
            assert job_row.consecutive_failures == 5
            assert job_row.last_error is not None

            runs = (
                await db.execute(
                    select(AutomationRun)
                    .where(AutomationRun.job_id == job_id)
                    .order_by(AutomationRun.attempt.asc())
                )
            ).scalars().all()
            assert len(runs) == 5, f"expected 5 attempts, got {len(runs)}"
            assert [run.status for run in runs] == [
                "failed",
                "failed",
                "failed",
                "failed",
                "dead_lettered",
            ], [run.status for run in runs]
            await db.commit()

        # The dead-letter envelope really landed in the DLQ stream. The worker
        # commits the DB row before publishing to NATS, so poll briefly instead
        # of reading stream_info once — under load the publish can lag the DB
        # commit that the _wait_for above observed. Other jobs may dead-letter
        # concurrently, so scan recent sequences for THIS job's envelope
        # instead of trusting last_seq alone.
        envelope: dict[str, Any] | None = None
        last_seq: int | None = None
        deadline = asyncio.get_running_loop().time() + 15.0
        while envelope is None and asyncio.get_running_loop().time() < deadline:
            info = await bus.jetstream.stream_info(bus.dlq_stream)
            if info is not None and info.state is not None:
                last_seq = info.state.last_seq
            if last_seq is not None and last_seq >= 1:
                for seq in range(last_seq, max(0, last_seq - 40) - 1, -1):
                    raw = await bus.jetstream.get_msg(bus.dlq_stream, seq=seq)
                    candidate = json.loads(bytes(raw.data).decode("utf-8"))
                    if candidate.get("job_id") == str(job_id):
                        envelope = candidate
                        break
            if envelope is None:
                await asyncio.sleep(0.1)
        assert envelope is not None, f"no DLQ envelope for this job in {bus.dlq_stream}"
        assert envelope["kind"] == "dream"
        assert envelope["consecutive_failures"] == 5
        assert envelope["error"]

        print(
            f"\n[DLQ] dream dead-lettered after {envelope['consecutive_failures']} "
            f"consecutive failures -> {bus.prefix}.dlq.dream seq={last_seq}; job halted"
        )
    finally:
        await worker.stop()


async def test_webhook_job_subject_routing(bus: NatsBus) -> None:
    """Sanity: the webhook queue subject is part of the jobs stream contract."""
    assert jobs_subject("webhook", prefix=bus.prefix) == f"{bus.prefix}.jobs.webhook"
    info = await bus.jetstream.stream_info(bus.jobs_stream)
    assert info is not None
    assert f"{bus.prefix}.jobs.>" in info.config.subjects


async def test_register_user_seeds_default_onboarding_heartbeat(
    api_client: httpx.AsyncClient,
) -> None:
    from ovo_server.services.auth_service import DEFAULT_ONBOARDING_HEARTBEAT_NAME

    token, _ = await register_user(api_client, display_name="Seeded User")
    team_id = await _personal_space_id(api_client, token)
    response = await api_client.get(
        f"/api/v2/teams/{team_id}/automations", headers=auth_header(token)
    )
    assert response.status_code == 200, response.text
    jobs = response.json()
    assert len(jobs) == 1
    seeded = jobs[0]
    assert seeded["kind"] == "heartbeat"
    assert seeded["name"] == DEFAULT_ONBOARDING_HEARTBEAT_NAME
    assert seeded["enabled"] is True
    assert datetime.fromisoformat(seeded["scheduled_at"]) > datetime.now(UTC)


async def test_heartbeat_skips_cleanly_when_no_model_configured(
    database: Database,
    bus: NatsBus,
    settings: Settings,
) -> None:
    from ovo_server.core.security import hash_password
    from ovo_server.models import Team, TeamMember, TeamRole, User

    async with database.session() as db:
        user = User(
            email=f"hb-nomodel-{uuid.uuid4().hex[:8]}@test.local",
            password_hash=hash_password("x"),
            display_name="NoModel User",
        )
        db.add(user)
        await db.flush()
        team = Team(
            name=f"hb {uuid.uuid4().hex[:6]}",
            slug=f"hb-{uuid.uuid4().hex[:6]}",
            is_personal=True,
        )
        db.add(team)
        await db.flush()
        db.add(TeamMember(team_id=team.id, user_id=user.id, role=TeamRole.OWNER))

        job = AutomationJob(
            team_id=team.id,
            kind="heartbeat",
            name="onboarding check",
            payload={"user_id": str(user.id), "prompt": "Check integrations."},
            cron_expression="0 10 */2 * *",
            scheduled_at=datetime.now(UTC) - timedelta(seconds=5),
            enabled=True,
        )
        db.add(job)
        await db.commit()
        job_id = job.id

    fast_settings = Settings(
        automation_dispatch_interval_seconds=0.1,
        automation_fetch_timeout_seconds=0.5,
        automation_backoff_base_seconds=0.1,
        automation_backoff_cap_seconds=1.0,
    )
    worker = AutomationsWorker(fast_settings, database, bus)
    await worker.start()
    try:

        async def _done() -> bool:
            async with database.session() as db:
                runs = (
                    await db.execute(
                        select(AutomationRun).where(AutomationRun.job_id == job_id)
                    )
                ).scalars().all()
                return any(run.status in ("succeeded", "failed", "dead_lettered") for run in runs)

        assert await _wait_for(_done, timeout=20.0), "heartbeat run did not finish"

        async with database.session() as db:
            runs = (
                await db.execute(
                    select(AutomationRun).where(AutomationRun.job_id == job_id)
                )
            ).scalars().all()
            job_row = await db.get(AutomationJob, job_id)
            assert job_row is not None
            assert len(runs) == 1
            assert runs[0].status == "succeeded", runs[0].error
            assert job_row.consecutive_failures == 0
            assert job_row.last_error is None
            assert job_row.enabled is True
    finally:
        await worker.stop()
