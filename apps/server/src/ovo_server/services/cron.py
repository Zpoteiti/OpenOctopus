"""Minimal 5-field cron expression engine (Phase 2 automations).

Supported syntax per field (minute hour dom month dow):

- ``*``            — every value.
- ``N``            — exact value.
- ``A-B``          — inclusive range.
- ``*/N``          — every Nth value (step over the full field range).
- ``A-B/N``        — every Nth value inside a range.
- ``a,b,c``        — list (each element may use any of the forms above).

DOW follows the standard cron rule: when BOTH dom and dow are restricted the
match is ``dom OR dow``; otherwise ``dom AND dow``. No month/day names, no
``#`` nth-dow — the platform's scheduled prompts never need them, and a
smaller engine is a smaller attack surface.

``next_after`` is a bounded minute scan (max 366 days) — correct for every
expression the engine accepts, cheap enough to run once per cron success.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

FIELD_NAMES = ("minute", "hour", "dom", "month", "dow")
_FIELD_RANGES = {
    "minute": (0, 59),
    "hour": (0, 23),
    "dom": (1, 31),
    "month": (1, 12),
    "dow": (0, 6),  # 0 = Sunday (Python convention; cron accepts 0 and 7)
}

_TERM_RE = re.compile(r"^(\d+|\*)(?:-(\d+|\*))?(?:/(\d+))?$")


class CronError(ValueError):
    """Raised for malformed cron expressions or unschedulable schedules."""


@dataclass(frozen=True)
class CronField:
    name: str
    values: frozenset[int]
    restricted: bool  # True when the field is not "*"


@dataclass(frozen=True)
class CronExpression:
    raw: str
    fields: tuple[CronField, ...]

    def matches(self, moment: datetime) -> bool:
        minute, hour, dom, month, dow = self.fields
        if moment.minute not in minute.values:
            return False
        if moment.hour not in hour.values:
            return False
        if moment.month not in month.values:
            return False

        dom_ok = moment.day in dom.values
        dow_ok = _cron_dow(moment.weekday()) in dow.values
        # Standard cron rule: both restricted -> OR; otherwise -> AND.
        if dom.restricted and dow.restricted:
            return dom_ok or dow_ok
        return dom_ok and dow_ok


def _cron_dow(python_weekday: int) -> int:
    """Python ``weekday()`` (Mon=0..Sun=6) -> cron dow (Sun=0..Sat=6)."""
    return (python_weekday + 1) % 7


def parse_cron(expression: str) -> CronExpression:
    """Parse and validate a 5-field cron expression."""
    parts = expression.strip().split()
    if len(parts) != 5:
        raise CronError(f"cron expression must have 5 fields, got {len(parts)}: {expression!r}")

    fields: list[CronField] = []
    for name, part in zip(FIELD_NAMES, parts, strict=True):
        low, high = _FIELD_RANGES[name]
        values: set[int] = set()
        restricted = part != "*"
        for term in part.split(","):
            match = _TERM_RE.match(term.strip())
            if match is None:
                raise CronError(f"bad term {term!r} in field {name} of {expression!r}")
            start_raw, end_raw, step_raw = match.groups()
            step = int(step_raw) if step_raw else 1
            if step < 1:
                raise CronError(f"step must be >= 1 in {term!r}")

            if start_raw == "*":
                start, end = low, high
            else:
                start = int(start_raw)
                # "N" or "N/step": single value stepped from itself.
                end = (start if step == 1 else high) if end_raw is None else int(end_raw)

            if start < low or end > high or start > end:
                raise CronError(
                    f"value out of range in {term!r} (field {name}: {low}-{high})"
                )
            values.update(range(start, end + 1, step))

        fields.append(CronField(name=name, values=frozenset(values), restricted=restricted))

    return CronExpression(raw=expression.strip(), fields=tuple(fields))


#: Hard ceiling for ``next_after`` scans (one year of minutes + slack).
_MAX_SCAN_MINUTES = 366 * 24 * 60


def next_after(expression: CronExpression | str, after: datetime) -> datetime:
    """The first minute matching ``expression`` strictly after ``after``."""
    parsed = expression if isinstance(expression, CronExpression) else parse_cron(expression)
    moment = after.astimezone(UTC).replace(second=0, microsecond=0) + timedelta(minutes=1)
    for _ in range(_MAX_SCAN_MINUTES):
        if parsed.matches(moment):
            return moment
        moment += timedelta(minutes=1)
    raise CronError(f"no occurrence within one year for {parsed.raw!r}")


def is_valid_cron(expression: str) -> bool:
    """True when the expression parses (used by REST validation)."""
    try:
        parse_cron(expression)
        return True
    except CronError:
        return False
