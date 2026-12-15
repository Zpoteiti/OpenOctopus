"""Per-user LLM usage telemetry recording and dashboard aggregation."""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic_ai.usage import RequestUsage
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.db.models import LlmUsageEvent, User
from openctopus_server.dto.usage import (
    CumulativeUsagePoint,
    DailyUsagePoint,
    UsageSummaryResponse,
    WeeklyUsagePoint,
)

UsageSource = Literal["chat", "delegate", "cron", "heartbeat", "dream"]

_LOGGER = logging.getLogger(__name__)
_MAX_TOOL_NAMES = 64
_DEFAULT_WEEKS = 26

_USAGE_ATTR: ContextVar[tuple[UUID | None, UsageSource] | None] = ContextVar(
    "oo_usage_attribution", default=None
)


@contextmanager
def usage_scope(*, user_id: UUID | None, source: UsageSource) -> Iterator[None]:
    """Bind attribution metadata for nested Phase 1 / Phase 2 automation LLM calls."""
    token = _USAGE_ATTR.set((user_id, source))
    try:
        yield
    finally:
        _USAGE_ATTR.reset(token)


def current_usage_attribution() -> tuple[UUID | None, UsageSource] | None:
    """Return active nested attribution metadata, if any."""
    return _USAGE_ATTR.get()


def _non_negative_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, value)


def _normalize_timezone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError):
        return ZoneInfo("UTC")


def _sunday_start(day: date) -> date:
    """Return the Sunday starting the calendar week containing ``day``."""
    # date.weekday(): Mon=0 .. Sat=5, Sun=6 -> Sunday offset is (weekday + 1) % 7
    return day - timedelta(days=(day.weekday() + 1) % 7)


def _compute_streaks(active_days: set[date], today: date) -> tuple[int, int]:
    if not active_days:
        return 0, 0
    ordered = sorted(active_days)
    longest = 1
    run = 1
    for prev, curr in zip(ordered, ordered[1:], strict=False):
        if curr == prev + timedelta(days=1):
            run += 1
            if run > longest:
                longest = run
        else:
            run = 1

    # Current streak stays alive through today or yesterday.
    anchor = today if today in active_days else today - timedelta(days=1)
    current = 0
    cursor = anchor
    while cursor in active_days:
        current += 1
        cursor -= timedelta(days=1)
    return current, longest


async def record_llm_usage(
    engine: AsyncEngine,
    *,
    user_id: UUID | None,
    session_id: UUID | None = None,
    workflow_id: str | None = None,
    source: UsageSource,
    model: str,
    reasoning_effort: str | None = None,
    usage: RequestUsage | None = None,
    duration_ms: int = 0,
    tool_names: Sequence[str] = (),
) -> None:
    """Persist one LLM invocation usage row in a short standalone transaction."""
    try:
        input_tokens = _non_negative_int(getattr(usage, "input_tokens", 0)) if usage else 0
        output_tokens = _non_negative_int(getattr(usage, "output_tokens", 0)) if usage else 0
        cache_read_tokens = (
            _non_negative_int(getattr(usage, "cache_read_tokens", 0)) if usage else 0
        )
        cache_write_tokens = (
            _non_negative_int(getattr(usage, "cache_write_tokens", 0)) if usage else 0
        )
        total_tokens = input_tokens + output_tokens
        normalized_tools = [
            name[:128] for name in tool_names if isinstance(name, str) and name
        ][:_MAX_TOOL_NAMES]
        event = LlmUsageEvent(
            user_id=user_id,
            session_id=session_id,
            workflow_id=workflow_id[:256] if workflow_id else None,
            source=source,
            model=(model or "unknown")[:256],
            reasoning_effort=reasoning_effort[:64] if reasoning_effort else None,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            total_tokens=total_tokens,
            duration_ms=max(0, int(duration_ms)),
            tool_call_count=len(normalized_tools),
            tool_names=normalized_tools,
        )
        async with AsyncSession(engine, expire_on_commit=False) as db:
            db.add(event)
            await db.commit()
    except Exception:
        _LOGGER.warning("Failed to persist LLM usage event", exc_info=True)


async def get_users_recent_usage_totals(
    db: AsyncSession,
    user_ids: Sequence[UUID],
    *,
    days: int = 7,
    now_utc: datetime | None = None,
) -> dict[UUID, tuple[int, int]]:
    """Aggregate (total_tokens, total_requests) over the rolling ``days`` window per user."""
    if not user_ids:
        return {}
    cutoff = (now_utc or datetime.now(UTC)).astimezone(UTC) - timedelta(days=days)
    rows = await db.execute(
        select(
            LlmUsageEvent.user_id,
            func.coalesce(func.sum(LlmUsageEvent.total_tokens), 0),
            func.count(LlmUsageEvent.id),
        )
        .where(
            LlmUsageEvent.user_id.in_(list(user_ids)),
            LlmUsageEvent.created_at >= cutoff,
        )
        .group_by(LlmUsageEvent.user_id)
    )
    totals: dict[UUID, tuple[int, int]] = {}
    for uid, tokens, count in rows.all():
        if uid is not None:
            totals[uid] = (int(tokens or 0), int(count or 0))
    return totals


async def get_user_usage_summary(
    db: AsyncSession,
    *,
    user: User,
    weeks: int = _DEFAULT_WEEKS,
    now_utc: datetime | None = None,
) -> UsageSummaryResponse:
    """Compute lifetime KPIs, activity heatmap, weekly, and cumulative series for a user."""
    clamped_weeks = max(1, min(weeks, 53))
    tz = _normalize_timezone(user.timezone)
    now = (now_utc or datetime.now(UTC)).astimezone(UTC)
    today = now.astimezone(tz).date()

    tz_name = str(getattr(tz, "key", "UTC") or "UTC")

    totals_row = (
        await db.execute(
            select(
                func.coalesce(func.sum(LlmUsageEvent.total_tokens), 0),
                func.coalesce(func.sum(LlmUsageEvent.input_tokens), 0),
                func.coalesce(func.sum(LlmUsageEvent.output_tokens), 0),
                func.coalesce(func.sum(LlmUsageEvent.cache_read_tokens), 0),
                func.coalesce(func.sum(LlmUsageEvent.cache_write_tokens), 0),
                func.count(LlmUsageEvent.id),
                func.coalesce(func.sum(LlmUsageEvent.tool_call_count), 0),
            ).where(LlmUsageEvent.user_id == user.id)
        )
    ).one()
    total_tokens = int(totals_row[0] or 0)
    input_tokens = int(totals_row[1] or 0)
    output_tokens = int(totals_row[2] or 0)
    cache_read_tokens = int(totals_row[3] or 0)
    cache_write_tokens = int(totals_row[4] or 0)
    total_requests = int(totals_row[5] or 0)
    total_tool_calls = int(totals_row[6] or 0)

    source_rows = (
        await db.execute(
            select(
                LlmUsageEvent.source,
                func.coalesce(func.sum(LlmUsageEvent.total_tokens), 0),
            )
            .where(LlmUsageEvent.user_id == user.id)
            .group_by(LlmUsageEvent.source)
        )
    ).all()
    source_tokens: dict[str, int] = defaultdict(int)
    for src, src_tok in source_rows:
        source_tokens[str(src)] = int(src_tok or 0)

    reasoning_rows = (
        await db.execute(
            select(LlmUsageEvent.reasoning_effort, func.count(LlmUsageEvent.id))
            .where(
                LlmUsageEvent.user_id == user.id,
                LlmUsageEvent.reasoning_effort.is_not(None),
                LlmUsageEvent.reasoning_effort != "",
            )
            .group_by(LlmUsageEvent.reasoning_effort)
        )
    ).all()
    reasoning_counts: Counter[str] = Counter(
        {str(effort): int(cnt) for effort, cnt in reasoning_rows if effort}
    )

    distinct_tool_rows = (
        await db.execute(
            text("""
                SELECT DISTINCT elem
                FROM llm_usage_events e
                CROSS JOIN LATERAL jsonb_array_elements_text(e.tool_names) AS elem
                WHERE e.user_id = :user_id
                  AND jsonb_typeof(e.tool_names) = 'array'
                  AND elem <> ''
            """),
            {"user_id": user.id},
        )
    ).scalars().all()
    distinct_tools: set[str] = set(distinct_tool_rows)

    task_duration_rows = (
        await db.execute(
            text("""
                SELECT
                    COALESCE(NULLIF(workflow_id, ''), 'event:' || id::text) AS task_key,
                    COALESCE(SUM(duration_ms), 0) AS dur
                FROM llm_usage_events
                WHERE user_id = :user_id
                GROUP BY task_key
            """),
            {"user_id": user.id},
        )
    ).all()
    task_durations: dict[str, int] = {
        str(task_key): int(dur or 0) for task_key, dur in task_duration_rows
    }

    daily_rows = (
        await db.execute(
            text("""
                SELECT
                    (created_at AT TIME ZONE :tz_name)::date AS local_day,
                    COALESCE(SUM(total_tokens), 0) AS tot_tok,
                    COALESCE(SUM(input_tokens), 0) AS in_tok,
                    COALESCE(SUM(output_tokens), 0) AS out_tok,
                    COALESCE(SUM(cache_read_tokens), 0) AS cr_tok,
                    COUNT(id) AS reqs
                FROM llm_usage_events
                WHERE user_id = :user_id
                GROUP BY local_day
                ORDER BY local_day ASC
            """),
            {"user_id": user.id, "tz_name": tz_name},
        )
    ).all()
    daily_buckets: dict[date, list[int]] = defaultdict(lambda: [0, 0, 0, 0, 0])
    for local_day, tot_tok, in_tok, out_tok, cr_tok, reqs in daily_rows:
        daily_buckets[local_day] = [
            int(tot_tok or 0),
            int(in_tok or 0),
            int(out_tok or 0),
            int(cr_tok or 0),
            int(reqs or 0),
        ]

    peak_daily_tokens = 0
    peak_daily_date: str | None = None
    for day, metrics in sorted(daily_buckets.items()):
        if metrics[0] > peak_daily_tokens or (metrics[0] > 0 and metrics[0] == peak_daily_tokens):
            peak_daily_tokens = metrics[0]
            peak_daily_date = day.isoformat()

    active_days = {day for day, metrics in daily_buckets.items() if metrics[0] > 0 or metrics[4] > 0}
    current_streak, longest_streak = _compute_streaks(active_days, today)
    longest_task_ms = max(task_durations.values(), default=0)

    most_used_reasoning_effort: str | None = None
    most_used_reasoning_share: float | None = None
    if reasoning_counts:
        total_reasoning = sum(reasoning_counts.values())
        effort_label, effort_count = reasoning_counts.most_common(1)[0]
        most_used_reasoning_effort = effort_label
        most_used_reasoning_share = round(effort_count / total_reasoning, 4)

    current_week_start = _sunday_start(today)
    first_week_start = current_week_start - timedelta(weeks=clamped_weeks - 1)

    pre_window_total = sum(
        metrics[0] for day, metrics in daily_buckets.items() if day < first_week_start
    )
    running_cumulative = pre_window_total

    daily: list[DailyUsagePoint] = []
    cumulative: list[CumulativeUsagePoint] = []
    cursor = first_week_start
    while cursor <= today:
        metrics = daily_buckets.get(cursor, [0, 0, 0, 0, 0])
        day_iso = cursor.isoformat()
        daily.append(
            DailyUsagePoint(
                date=day_iso,
                total_tokens=metrics[0],
                input_tokens=metrics[1],
                output_tokens=metrics[2],
                cache_read_tokens=metrics[3],
                requests=metrics[4],
            )
        )
        running_cumulative += metrics[0]
        cumulative.append(
            CumulativeUsagePoint(date=day_iso, cumulative_tokens=running_cumulative)
        )
        cursor += timedelta(days=1)

    weekly: list[WeeklyUsagePoint] = []
    for week_idx in range(clamped_weeks):
        wk_start = first_week_start + timedelta(weeks=week_idx)
        wk_end = min(today, wk_start + timedelta(days=6))
        wk_tot = 0
        wk_in = 0
        wk_out = 0
        wk_req = 0
        day_cursor = wk_start
        while day_cursor <= wk_end:
            m = daily_buckets.get(day_cursor)
            if m is not None:
                wk_tot += m[0]
                wk_in += m[1]
                wk_out += m[2]
                wk_req += m[4]
            day_cursor += timedelta(days=1)
        weekly.append(
            WeeklyUsagePoint(
                week_start=wk_start.isoformat(),
                total_tokens=wk_tot,
                input_tokens=wk_in,
                output_tokens=wk_out,
                requests=wk_req,
            )
        )

    return UsageSummaryResponse(
        user_id=user.id,
        user_name=user.name,
        user_email=user.email,
        timezone=str(tz),
        total_tokens=total_tokens,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
        total_requests=total_requests,
        peak_daily_tokens=peak_daily_tokens,
        peak_daily_date=peak_daily_date,
        current_streak_days=current_streak,
        longest_streak_days=longest_streak,
        longest_task_ms=longest_task_ms,
        most_used_reasoning_effort=most_used_reasoning_effort,
        most_used_reasoning_share=most_used_reasoning_share,
        distinct_tools_used=len(distinct_tools),
        total_tool_calls=total_tool_calls,
        source_tokens=dict(source_tokens),
        daily=daily,
        weekly=weekly,
        cumulative=cumulative,
    )
