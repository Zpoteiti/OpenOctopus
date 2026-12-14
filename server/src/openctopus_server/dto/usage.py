from uuid import UUID

from pydantic import BaseModel


class DailyUsagePoint(BaseModel):
    date: str
    total_tokens: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    requests: int


class WeeklyUsagePoint(BaseModel):
    week_start: str
    total_tokens: int
    input_tokens: int
    output_tokens: int
    requests: int


class CumulativeUsagePoint(BaseModel):
    date: str
    cumulative_tokens: int


class UsageSummaryResponse(BaseModel):
    user_id: UUID
    user_name: str
    user_email: str
    timezone: str
    total_tokens: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    total_requests: int
    peak_daily_tokens: int
    peak_daily_date: str | None
    current_streak_days: int
    longest_streak_days: int
    longest_task_ms: int
    most_used_reasoning_effort: str | None
    most_used_reasoning_share: float | None
    distinct_tools_used: int
    total_tool_calls: int
    source_tokens: dict[str, int]
    daily: list[DailyUsagePoint]
    weekly: list[WeeklyUsagePoint]
    cumulative: list[CumulativeUsagePoint]
