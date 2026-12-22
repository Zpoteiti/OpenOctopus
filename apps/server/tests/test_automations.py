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
import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from sqlalchemy import select

from ovo_server.agent.runtime import AgentRuntime
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus, jobs_subject, team_session_events_subject
from ovo_server.models import AutomationJob, AutomationRun, User
from ovo_server.services import cloud_workspace, session_service
from ovo_server.services.automations import AutomationsWorker
from tests.conftest import auth_header, register_user, unique_name
from tests.fake_model import ScriptedModel, final_message, tool_call_message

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

    # List (2 seeded defaults: onboarding heartbeat + Daily Dream + 3 created jobs).
    response = await api_client.get(f"/api/v2/teams/{team_id}/automations", headers=headers)
    assert response.status_code == 200, response.text
    jobs = response.json()
    assert len(jobs) == 5
    names = {item["name"] for item in jobs}
    assert {"Integration Check-in", "Daily Dream"}.issubset(names)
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
    assert {item["name"] for item in outsider_jobs} == {"Integration Check-in", "Daily Dream"}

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
    from ovo_server.services.auth_service import (
        DEFAULT_DAILY_DREAM_CRON,
        DEFAULT_DAILY_DREAM_NAME,
        DEFAULT_ONBOARDING_HEARTBEAT_NAME,
    )

    token, _ = await register_user(api_client, display_name="Seeded User")
    team_id = await _personal_space_id(api_client, token)
    response = await api_client.get(
        f"/api/v2/teams/{team_id}/automations", headers=auth_header(token)
    )
    assert response.status_code == 200, response.text
    jobs = response.json()
    assert len(jobs) == 2
    by_kind = {item["kind"]: item for item in jobs}
    seeded = by_kind["heartbeat"]
    assert seeded["name"] == DEFAULT_ONBOARDING_HEARTBEAT_NAME
    assert seeded["enabled"] is True
    assert datetime.fromisoformat(seeded["scheduled_at"]) > datetime.now(UTC)

    dream = by_kind["dream"]
    assert dream["name"] == DEFAULT_DAILY_DREAM_NAME
    assert dream["cron_expression"] == DEFAULT_DAILY_DREAM_CRON
    assert dream["enabled"] is True
    assert datetime.fromisoformat(dream["scheduled_at"]) > datetime.now(UTC)


async def test_list_automations_lazily_backfills_daily_dream(
    api_client: httpx.AsyncClient,
    database: Database,
) -> None:
    from ovo_server.services.auth_service import (
        DEFAULT_DAILY_DREAM_CRON,
        DEFAULT_DAILY_DREAM_NAME,
    )

    token, _ = await register_user(api_client, display_name="Legacy User")
    team_id = await _personal_space_id(api_client, token)
    async with database.session() as db:
        dream_rows = (
            await db.execute(
                select(AutomationJob).where(
                    AutomationJob.team_id == uuid.UUID(team_id),
                    AutomationJob.kind == "dream",
                )
            )
        ).scalars().all()
        for row in dream_rows:
            await db.delete(row)
        await db.commit()

    resp = await api_client.get(
        f"/api/v2/teams/{team_id}/automations", headers=auth_header(token)
    )
    assert resp.status_code == 200, resp.text
    dreams = [j for j in resp.json() if j["kind"] == "dream"]
    assert len(dreams) == 1
    assert dreams[0]["name"] == DEFAULT_DAILY_DREAM_NAME
    assert dreams[0]["cron_expression"] == DEFAULT_DAILY_DREAM_CRON
    assert dreams[0]["enabled"] is True


async def test_list_automations_lazily_backfills_disabled_heartbeat(
    api_client: httpx.AsyncClient,
    database: Database,
) -> None:
    token, _ = await register_user(api_client, display_name="NoHeartbeat User")
    team_id = await _personal_space_id(api_client, token)
    async with database.session() as db:
        hb_rows = (
            await db.execute(
                select(AutomationJob).where(
                    AutomationJob.team_id == uuid.UUID(team_id),
                    AutomationJob.kind == "heartbeat",
                )
            )
        ).scalars().all()
        for row in hb_rows:
            await db.delete(row)
        await db.commit()

    resp = await api_client.get(
        f"/api/v2/teams/{team_id}/automations", headers=auth_header(token)
    )
    assert resp.status_code == 200, resp.text
    hbs = [j for j in resp.json() if j["kind"] == "heartbeat"]
    assert len(hbs) == 1
    assert hbs[0]["enabled"] is False
    assert hbs[0]["cron_expression"] == "0 */2 * * *"
    assert (hbs[0].get("prompt") or "") == ""


async def test_dream_skips_cleanly_when_no_model_configured(
    database: Database,
    bus: NatsBus,
    settings: Settings,
) -> None:
    from ovo_server.core.security import hash_password
    from ovo_server.models import Team, TeamMember, TeamRole, User

    async with database.session() as db:
        user = User(
            email=f"dream-nomodel-{uuid.uuid4().hex[:8]}@test.local",
            password_hash=hash_password("x"),
            display_name="DreamNoModel",
        )
        db.add(user)
        await db.flush()
        team = Team(
            name=f"dream {uuid.uuid4().hex[:6]}",
            slug=f"dream-{uuid.uuid4().hex[:6]}",
            is_personal=True,
        )
        db.add(team)
        await db.flush()
        db.add(TeamMember(team_id=team.id, user_id=user.id, role=TeamRole.OWNER))
        await db.commit()
        team_id, user_id = team.id, user.id

    worker = AutomationsWorker(settings, database, bus)
    await worker._run_dream(
        {"team_id": str(team_id), "user_id": str(user_id)},
        job_data={"id": str(uuid.uuid4()), "kind": "dream", "name": "Daily Dream"},
    )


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


async def _register_with_model(
    api_client: httpx.AsyncClient,
) -> tuple[str, str, str, dict[str, str]]:
    token, user = await register_user(api_client, display_name="Automation Model User")
    headers = auth_header(token)
    space_resp = await api_client.get("/api/v2/teams/me/space", headers=headers)
    assert space_resp.status_code == 200, space_resp.text
    team_id = str(space_resp.json()["id"])
    conn_resp = await api_client.post(
        "/api/v2/me/model-connections",
        headers=headers,
        json={
            "name": unique_name("AutoModel"),
            "provider": "openai",
            "api_key": "sk-test-dummy-key",
            "default_model": "gpt-4o-mini",
            "is_default": True,
        },
    )
    assert conn_resp.status_code == 201, conn_resp.text
    return token, str(user["id"]), team_id, headers


async def test_automation_permission_mode_crud(
    api_client: httpx.AsyncClient, database: Database
) -> None:
    """permission_mode persists in payload JSONB and null clears the key."""
    token, _ = await register_user(api_client, display_name="Perm Mode User")
    team_id = await _personal_space_id(api_client, token)
    headers = auth_header(token)

    created = await api_client.post(
        f"/api/v2/teams/{team_id}/automations",
        headers=headers,
        json={
            "kind": "cron",
            "name": "permission job",
            "cron_expression": "0 8 * * *",
            "prompt": "Check status",
            "permission_mode": "read_only",
        },
    )
    assert created.status_code == 201, created.text
    job = created.json()
    assert job["permission_mode"] == "read_only"
    job_id = job["id"]

    async with database.session() as db:
        row = await db.get(AutomationJob, uuid.UUID(job_id))
        assert row is not None
        assert row.payload["permission_mode"] == "read_only"

    patched = await api_client.patch(
        f"/api/v2/teams/{team_id}/automations/{job_id}",
        headers=headers,
        json={"permission_mode": "turbo"},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["permission_mode"] == "turbo"

    cleared = await api_client.patch(
        f"/api/v2/teams/{team_id}/automations/{job_id}",
        headers=headers,
        json={"permission_mode": None},
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["permission_mode"] is None

    async with database.session() as db:
        row = await db.get(AutomationJob, uuid.UUID(job_id))
        assert row is not None
        assert "permission_mode" not in row.payload

    invalid = await api_client.post(
        f"/api/v2/teams/{team_id}/automations",
        headers=headers,
        json={
            "kind": "heartbeat",
            "name": "bad perm",
            "cron_expression": "0 8 * * *",
            "prompt": "x",
            "permission_mode": "yolo",
        },
    )
    assert invalid.status_code == 422


async def test_cron_option_b_detail_unread_and_mark_read(
    api_client: httpx.AsyncClient,
    database: Database,
    bus: NatsBus,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token, user_id, team_id, headers = await _register_with_model(api_client)
    conv_resp = await api_client.get("/api/v2/conversations", headers=headers)
    assert conv_resp.status_code == 200, conv_resp.text
    main_id = str(conv_resp.json()[0]["id"])

    job_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/automations",
        headers=headers,
        json={
            "kind": "cron",
            "name": "Morning brief",
            "cron_expression": "0 9 * * *",
            "prompt": "Summarize the morning",
            "permission_mode": "turbo",
        },
    )
    assert job_resp.status_code == 201, job_resp.text
    job_id = job_resp.json()["id"]
    payload = {
        "user_id": user_id,
        "prompt": "Summarize the morning",
        "permission_mode": "turbo",
    }

    captured_modes: list[str] = []
    original_run = AgentRuntime.run

    async def _spy_run(self: AgentRuntime, request: Any, **kwargs: Any) -> Any:
        captured_modes.append(request.permission_mode)
        return await original_run(self, request, **kwargs)

    monkeypatch.setattr(AgentRuntime, "run", _spy_run)

    async with database.session() as db:
        run = AutomationRun(
            team_id=uuid.UUID(team_id),
            job_id=uuid.UUID(job_id),
            kind="cron",
            status="succeeded",
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
        )
        db.add(run)
        await db.commit()
        run_id = run.id

    worker = AutomationsWorker(
        settings,
        database,
        bus,
        model_factory=lambda cfg: ScriptedModel(responses=[final_message("Morning brief ready")]),
    )
    await worker._run_cron(
        {"team_id": team_id, "name": "Morning brief", "payload": payload},
        {"id": job_id, "kind": "cron", "name": "Morning brief", "payload": payload},
        run_id,
    )
    assert captured_modes == ["turbo"]

    async with database.session() as db:
        msgs = await session_service.list_messages(
            db, team_id=uuid.UUID(team_id), session_id=uuid.UUID(main_id)
        )
        assert msgs == []
        run_row = await db.get(AutomationRun, run_id)
        assert run_row is not None and run_row.detail is not None
        assert run_row.detail["final_text"] == "Morning brief ready"
        assert run_row.detail["read_at"] is None
        assert run_row.detail["no_action"] is False

    unread = await api_client.get(
        f"/api/v2/teams/{team_id}/automations/unread-count", headers=headers
    )
    assert unread.status_code == 200, unread.text
    assert unread.json()["count"] == 1

    runs = await api_client.get(
        f"/api/v2/teams/{team_id}/automations/{job_id}/runs", headers=headers
    )
    assert runs.status_code == 200, runs.text
    assert runs.json()[0]["detail"]["final_text"] == "Morning brief ready"

    # Fallback to the owner's default_permission_mode when job has no override.
    async with database.session() as db:
        owner = await db.get(User, uuid.UUID(user_id))
        assert owner is not None
        owner.default_permission_mode = "read_only"
        run2 = AutomationRun(
            team_id=uuid.UUID(team_id),
            job_id=uuid.UUID(job_id),
            kind="cron",
            status="succeeded",
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
        )
        db.add(run2)
        await db.commit()
        run2_id = run2.id

    fallback_payload = {"user_id": user_id, "prompt": "Default mode run"}
    worker_fallback = AutomationsWorker(
        settings,
        database,
        bus,
        model_factory=lambda cfg: ScriptedModel(responses=[final_message("Default mode note")]),
    )
    await worker_fallback._run_cron(
        {"team_id": team_id, "name": "Default mode", "payload": fallback_payload},
        {"id": job_id, "kind": "cron", "name": "Default mode", "payload": fallback_payload},
        run2_id,
    )
    assert captured_modes[-1] == "read_only"

    unread = await api_client.get(
        f"/api/v2/teams/{team_id}/automations/unread-count", headers=headers
    )
    assert unread.json()["count"] == 2

    marked_one = await api_client.post(
        f"/api/v2/teams/{team_id}/automations/mark-read",
        headers=headers,
        json={"run_id": str(run_id)},
    )
    assert marked_one.status_code == 200, marked_one.text
    assert marked_one.json()["count"] == 1
    unread = await api_client.get(
        f"/api/v2/teams/{team_id}/automations/unread-count", headers=headers
    )
    assert unread.json()["count"] == 1

    marked_all = await api_client.post(
        f"/api/v2/teams/{team_id}/automations/mark-read",
        headers=headers,
        json={},
    )
    assert marked_all.status_code == 200, marked_all.text
    assert marked_all.json()["count"] == 0

    # Silent NO_REPLY final text still saves history but never increments unread.
    async with database.session() as db:
        silent_run = AutomationRun(
            team_id=uuid.UUID(team_id),
            job_id=uuid.UUID(job_id),
            kind="cron",
            status="succeeded",
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
        )
        db.add(silent_run)
        await db.commit()
        silent_run_id = silent_run.id
    silent_worker = AutomationsWorker(
        settings,
        database,
        bus,
        model_factory=lambda cfg: ScriptedModel(responses=[final_message("NO_REPLY")]),
    )
    await silent_worker._run_cron(
        {"team_id": team_id, "name": "Silent", "payload": fallback_payload},
        {"id": job_id, "kind": "cron", "name": "Silent", "payload": fallback_payload},
        silent_run_id,
    )
    async with database.session() as db:
        silent_row = await db.get(AutomationRun, silent_run_id)
        assert silent_row is not None and silent_row.detail is not None
        assert silent_row.detail["no_action"] is True
    unread = await api_client.get(
        f"/api/v2/teams/{team_id}/automations/unread-count", headers=headers
    )
    assert unread.json()["count"] == 0


async def test_automation_approve_resumes_interrupted_ephemeral_run(
    api_client: httpx.AsyncClient,
    database: Database,
    bus: NatsBus,
    settings: Settings,
    scripted_factory: Any,
) -> None:
    token, user_id, team_id, headers = await _register_with_model(api_client)
    conv_resp = await api_client.get("/api/v2/conversations", headers=headers)
    assert conv_resp.status_code == 200, conv_resp.text
    main_id = str(conv_resp.json()[0]["id"])

    job_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/automations",
        headers=headers,
        json={
            "kind": "cron",
            "name": "Draft skill",
            "cron_expression": "0 10 * * *",
            "prompt": "Create a skill draft",
            "permission_mode": "request_review",
        },
    )
    assert job_resp.status_code == 201, job_resp.text
    job_id = job_resp.json()["id"]
    payload = {
        "user_id": user_id,
        "prompt": "Create a skill draft",
        "permission_mode": "request_review",
    }

    async with database.session() as db:
        run = AutomationRun(
            team_id=uuid.UUID(team_id),
            job_id=uuid.UUID(job_id),
            kind="cron",
            status="succeeded",
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
        )
        db.add(run)
        await db.commit()
        run_id = run.id

    worker = AutomationsWorker(
        settings,
        database,
        bus,
        model_factory=lambda cfg: ScriptedModel(
            responses=[
                tool_call_message(
                    "ovo_create_skill_draft",
                    {
                        "name": "demo-skill",
                        "description": "demo description",
                        "instructions": "do the thing",
                    },
                ),
                final_message("unused"),
            ]
        ),
    )
    await worker._run_cron(
        {"team_id": team_id, "name": "Draft skill", "payload": payload},
        {"id": job_id, "kind": "cron", "name": "Draft skill", "payload": payload},
        run_id,
    )

    async with database.session() as db:
        run_row = await db.get(AutomationRun, run_id)
        assert run_row is not None and run_row.detail is not None
        detail = run_row.detail
        assert detail["interrupted"] is True
        assert detail["pending_actions"]
        assert detail["thread_id"] != str(run_id)
        ephemeral_thread = str(detail["thread_id"])
        pending_name = detail["pending_actions"][0]["name"]
        assert pending_name == "ovo_create_skill_draft"

    # Approve from the Automations Hub resumes on the ephemeral thread.
    scripted_factory(
        lambda cfg: ScriptedModel(
            responses=[
                tool_call_message("ovo_create_skill_draft", {}),
                final_message("Skill draft approved and saved"),
            ]
        )
    )
    received_events: list[dict[str, Any]] = []

    async def _on_event(msg: Any) -> None:
        received_events.append(json.loads(msg.data.decode("utf-8")))

    sub = await bus.subscribe(team_session_events_subject(team_id, main_id), _on_event)
    try:
        approved = await api_client.post(
            f"/api/v2/teams/{team_id}/automations/runs/{run_id}/approve",
            headers=headers,
            json={"decision": "approve"},
        )
        assert approved.status_code == 200, approved.text
        body = approved.json()
        new_detail = body["detail"]
        assert new_detail["final_text"] == "Skill draft approved and saved"
        assert new_detail["interrupted"] is False
        assert new_detail["pending_actions"] == []
        assert new_detail["no_action"] is False
        assert new_detail["read_at"] is None
        assert new_detail["thread_id"] == ephemeral_thread
        await asyncio.sleep(0.1)
        assert any(
            e.get("type") == "automation.run.completed" and e.get("run_id") == str(run_id)
            for e in received_events
        ), received_events
    finally:
        await sub.unsubscribe()

    got, err = await cloud_workspace.read_bytes(
        settings, team_id, "skills/demo-skill/SKILL.md"
    )
    assert err is None and got is not None and b"do the thing" in got

    unread = await api_client.get(
        f"/api/v2/teams/{team_id}/automations/unread-count", headers=headers
    )
    assert unread.status_code == 200
    assert unread.json()["count"] == 1
