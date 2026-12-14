import uuid
from datetime import UTC, datetime, timedelta

from pydantic_ai.usage import RequestUsage
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.db.models import LlmUsageEvent, User
from openctopus_server.services.usage import record_llm_usage


async def test_my_usage_empty_state(user_client) -> None:
    response = await user_client.get("/api/me/usage")
    assert response.status_code == 200
    payload = response.json()
    assert payload["total_tokens"] == 0
    assert payload["total_requests"] == 0
    assert payload["peak_daily_tokens"] == 0
    assert payload["peak_daily_date"] is None
    assert payload["current_streak_days"] == 0
    assert payload["longest_streak_days"] == 0
    assert payload["longest_task_ms"] == 0
    assert payload["distinct_tools_used"] == 0
    assert payload["total_tool_calls"] == 0
    assert len(payload["daily"]) > 0
    assert len(payload["weekly"]) == 26
    assert len(payload["cumulative"]) == len(payload["daily"])


async def test_my_usage_aggregates_kpis_streaks_and_series(
    user_client, pg_engine
) -> None:
    me = (await user_client.get("/api/me")).json()
    user_id = uuid.UUID(me["id"])
    now = datetime.now(UTC)

    await record_llm_usage(
        pg_engine,
        user_id=user_id,
        workflow_id="wf-today",
        source="chat",
        model="qwen-test",
        reasoning_effort="high",
        usage=RequestUsage(
            input_tokens=1_200,
            output_tokens=300,
            cache_read_tokens=600,
            cache_write_tokens=100,
        ),
        duration_ms=4_500,
        tool_names=["read_file", "grep"],
    )

    async with AsyncSession(pg_engine) as db:
        user_row = await db.get(User, user_id)
        assert user_row is not None
        user_row.timezone = "UTC"
        db.add_all(
            [
                LlmUsageEvent(
                    user_id=user_id,
                    workflow_id="wf-today",
                    source="chat",
                    model="qwen-test",
                    reasoning_effort="high",
                    input_tokens=500,
                    output_tokens=100,
                    cache_read_tokens=200,
                    cache_write_tokens=0,
                    total_tokens=600,
                    duration_ms=2_500,
                    tool_call_count=1,
                    tool_names=["read_file"],
                    created_at=now,
                ),
                LlmUsageEvent(
                    user_id=user_id,
                    workflow_id="wf-yesterday",
                    source="cron",
                    model="qwen-test",
                    reasoning_effort="low",
                    input_tokens=3_000,
                    output_tokens=1_000,
                    cache_read_tokens=0,
                    cache_write_tokens=0,
                    total_tokens=4_000,
                    duration_ms=9_000,
                    tool_call_count=1,
                    tool_names=["web_fetch"],
                    created_at=now - timedelta(days=1),
                ),
                LlmUsageEvent(
                    user_id=user_id,
                    workflow_id="wf-old-1",
                    source="dream",
                    model="qwen-test",
                    reasoning_effort="high",
                    input_tokens=800,
                    output_tokens=200,
                    cache_read_tokens=0,
                    cache_write_tokens=0,
                    total_tokens=1_000,
                    duration_ms=1_200,
                    tool_call_count=0,
                    tool_names=[],
                    created_at=now - timedelta(days=10),
                ),
                LlmUsageEvent(
                    user_id=user_id,
                    workflow_id="wf-old-2",
                    source="heartbeat",
                    model="qwen-test",
                    reasoning_effort="medium",
                    input_tokens=400,
                    output_tokens=100,
                    cache_read_tokens=0,
                    cache_write_tokens=0,
                    total_tokens=500,
                    duration_ms=800,
                    tool_call_count=0,
                    tool_names=[],
                    created_at=now - timedelta(days=11),
                ),
                LlmUsageEvent(
                    user_id=user_id,
                    workflow_id="wf-old-3",
                    source="delegate",
                    model="qwen-test",
                    reasoning_effort="high",
                    input_tokens=400,
                    output_tokens=100,
                    cache_read_tokens=0,
                    cache_write_tokens=0,
                    total_tokens=500,
                    duration_ms=700,
                    tool_call_count=0,
                    tool_names=[],
                    created_at=now - timedelta(days=12),
                ),
            ]
        )
        await db.commit()

    response = await user_client.get("/api/me/usage")
    assert response.status_code == 200
    payload = response.json()

    assert payload["total_tokens"] == 8_100
    assert payload["input_tokens"] == 6_300
    assert payload["output_tokens"] == 1_800
    assert payload["cache_read_tokens"] == 800
    assert payload["cache_write_tokens"] == 100
    assert payload["total_requests"] == 6
    assert payload["peak_daily_tokens"] == 4_000
    assert payload["peak_daily_date"] == (now - timedelta(days=1)).date().isoformat()
    assert payload["current_streak_days"] == 2
    assert payload["longest_streak_days"] == 3
    assert payload["longest_task_ms"] == 9_000
    assert payload["most_used_reasoning_effort"] == "high"
    assert payload["most_used_reasoning_share"] == 0.6667
    assert payload["distinct_tools_used"] == 3
    assert payload["total_tool_calls"] == 4
    assert payload["source_tokens"] == {
        "chat": 2_100,
        "cron": 4_000,
        "dream": 1_000,
        "heartbeat": 500,
        "delegate": 500,
    }
    assert payload["cumulative"][-1]["cumulative_tokens"] == 8_100


async def test_admin_users_7d_totals_and_user_detail_route(
    admin_client,
    register_user_fn,
    login_fn,
    pg_engine,
) -> None:
    member = await register_user_fn(email="heavy@test.com", name="Heavy User")
    member_id = uuid.UUID(member["user"]["id"])
    now = datetime.now(UTC)

    async with AsyncSession(pg_engine) as db:
        db.add_all(
            [
                LlmUsageEvent(
                    user_id=member_id,
                    source="chat",
                    model="qwen-test",
                    input_tokens=2_000,
                    output_tokens=500,
                    total_tokens=2_500,
                    duration_ms=1_500,
                    created_at=now - timedelta(days=2),
                ),
                LlmUsageEvent(
                    user_id=member_id,
                    source="chat",
                    model="qwen-test",
                    input_tokens=9_000,
                    output_tokens=1_000,
                    total_tokens=10_000,
                    duration_ms=2_000,
                    created_at=now - timedelta(days=12),
                ),
            ]
        )
        await db.commit()

    await login_fn("admin@test.com")
    list_resp = await admin_client.get("/api/admin/users")
    assert list_resp.status_code == 200
    heavy_row = next(item for item in list_resp.json() if item["id"] == str(member_id))
    assert heavy_row["tokens_7d"] == 2_500
    assert heavy_row["requests_7d"] == 1

    detail_resp = await admin_client.get(f"/api/admin/users/{member_id}/usage")
    assert detail_resp.status_code == 200
    assert detail_resp.json()["total_tokens"] == 12_500
    assert detail_resp.json()["total_requests"] == 2

    missing_resp = await admin_client.get(f"/api/admin/users/{uuid.uuid4()}/usage")
    assert missing_resp.status_code == 404

    await login_fn("heavy@test.com")
    forbidden_resp = await admin_client.get(f"/api/admin/users/{member_id}/usage")
    assert forbidden_resp.status_code == 403
