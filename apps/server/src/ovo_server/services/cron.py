"""5-field cron expression engine backed by ``croniter`` (Phase 2 automations)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from croniter import CroniterBadCronError, CroniterBadDateError, croniter  # type: ignore[import-untyped]


class CronError(ValueError):
    """Raised for malformed cron expressions or unschedulable schedules."""


@dataclass(frozen=True)
class CronExpression:
    raw: str

    def matches(self, moment: datetime) -> bool:
        return bool(croniter.match(self.raw, moment))


def parse_cron(expression: str) -> CronExpression:
    """Parse and validate a 5-field cron expression."""
    cleaned = expression.strip()
    parts = cleaned.split()
    if len(parts) != 5:
        raise CronError(f"cron expression must have 5 fields, got {len(parts)}: {expression!r}")
    for part in parts:
        for term in part.split(","):
            if "/" in term:
                _, _, step_raw = term.partition("/")
                if not step_raw.isdigit() or int(step_raw) < 1:
                    raise CronError(f"step must be >= 1 in {term!r}")
            range_part = term.partition("/")[0]
            if "-" in range_part:
                start_raw, _, end_raw = range_part.partition("-")
                if start_raw.isdigit() and end_raw.isdigit() and int(start_raw) > int(end_raw):
                    raise CronError(f"reversed range {term!r} in {expression!r}")
    try:
        if not croniter.is_valid(cleaned):
            raise CronError(f"invalid cron expression: {expression!r}")
        # Validate iteration eagerly so unschedulable expressions fail on parse.
        croniter(cleaned, datetime(2026, 1, 1, tzinfo=UTC), day_or=True)
    except (CroniterBadCronError, CroniterBadDateError, ValueError, KeyError) as exc:
        raise CronError(f"invalid cron expression {expression!r}: {exc}") from exc
    return CronExpression(raw=cleaned)


def next_after(expression: CronExpression | str, after: datetime) -> datetime:
    """The first minute matching ``expression`` strictly after ``after``."""
    parsed = expression if isinstance(expression, CronExpression) else parse_cron(expression)
    base = after.astimezone(UTC) if after.tzinfo is not None else after.replace(tzinfo=UTC)
    try:
        it = croniter(parsed.raw, base, day_or=True)
        nxt: datetime = it.get_next(datetime)
    except (CroniterBadCronError, CroniterBadDateError, ValueError) as exc:
        raise CronError(f"no occurrence for {parsed.raw!r}: {exc}") from exc
    if nxt - base > timedelta(days=366):
        raise CronError(f"no occurrence within one year for {parsed.raw!r}")
    return nxt.astimezone(UTC)


def is_valid_cron(expression: str) -> bool:
    """True when the expression parses (used by REST validation)."""
    try:
        parse_cron(expression)
        return True
    except CronError:
        return False
