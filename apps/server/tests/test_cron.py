"""Cron expression engine unit tests (Phase 2 automations)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from ovo_server.services.cron import (
    CronError,
    is_valid_cron,
    next_after,
    parse_cron,
)


def test_every_minute_matches() -> None:
    expression = parse_cron("* * * * *")
    after = datetime(2026, 12, 20, 10, 30, 0, tzinfo=UTC)
    assert next_after(expression, after) == datetime(2026, 12, 20, 10, 31, tzinfo=UTC)


def test_hourly_job() -> None:
    expression = parse_cron("0 * * * *")
    after = datetime(2026, 12, 20, 10, 30, 0, tzinfo=UTC)
    assert next_after(expression, after) == datetime(2026, 12, 20, 11, 0, tzinfo=UTC)
    # Exactly on the hour: strictly AFTER the given moment.
    on_hour = datetime(2026, 12, 20, 11, 0, 0, tzinfo=UTC)
    assert next_after(expression, on_hour) == datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def test_every_n_minutes() -> None:
    expression = parse_cron("*/15 * * * *")
    after = datetime(2026, 12, 20, 10, 3, 0, tzinfo=UTC)
    assert next_after(expression, after) == datetime(2026, 12, 20, 10, 15, tzinfo=UTC)


def test_lists_and_ranges() -> None:
    expression = parse_cron("0,30 * * * *")
    after = datetime(2026, 12, 20, 10, 5, 0, tzinfo=UTC)
    assert next_after(expression, after) == datetime(2026, 12, 20, 10, 30, tzinfo=UTC)

    ranged = parse_cron("10-12 * * * *")
    assert next_after(ranged, datetime(2026, 12, 20, 10, 5, 0, tzinfo=UTC)) == datetime(
        2026, 12, 20, 10, 10, tzinfo=UTC
    )


def test_day_of_week_and_dom_or_rule() -> None:
    # 2026-12-20 is a Sunday (cron dow 0).
    sunday = datetime(2026, 12, 20, 9, 0, 0, tzinfo=UTC)
    assert sunday.weekday() == 6  # Python Monday=0 -> Sunday=6

    # dow restricted, dom wildcard -> AND rule; next Sunday 09:00.
    sundays = parse_cron("0 9 * * 0")
    assert next_after(sundays, sunday) == datetime(2026, 12, 27, 9, 0, tzinfo=UTC)

    # BOTH restricted -> OR rule: any Monday OR the 25th.
    either = parse_cron("0 8 25 * 1")
    after = datetime(2026, 12, 20, 9, 0, 0, tzinfo=UTC)  # Sunday 09:00
    # Next Monday 08:00 = 2026-12-21 (OR fires on Monday even though dom!=25).
    assert next_after(either, after) == datetime(2026, 12, 21, 8, 0, tzinfo=UTC)


def test_month_boundary() -> None:
    expression = parse_cron("0 0 1 1 *")  # Jan 1st midnight
    after = datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC)
    assert next_after(expression, after) == datetime(2027, 1, 1, 0, 0, tzinfo=UTC)


def test_invalid_expressions() -> None:
    with pytest.raises(CronError):
        parse_cron("* * *")  # too few fields
    with pytest.raises(CronError):
        parse_cron("60 * * * *")  # minute out of range
    with pytest.raises(CronError):
        parse_cron("*/0 * * * *")  # zero step
    with pytest.raises(CronError):
        parse_cron("5-1 * * * *")  # reversed range
    assert is_valid_cron("* * * * *")
    assert not is_valid_cron("nope")


def test_next_after_accepts_raw_string() -> None:
    after = datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC)
    assert next_after("*/30 * * * *", after) == datetime(2026, 12, 20, 10, 30, tzinfo=UTC)
