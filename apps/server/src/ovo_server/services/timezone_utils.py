"""User timezone normalization and KV-cache-safe per-message timestamp notes.

The current time must never be injected into the System Prompt: doing so
invalidates the prompt-cache prefix on every turn. Instead the runtime appends
a ``<message-time>`` block to the LLM-facing ``HumanMessage`` only (stored
message content in PostgreSQL is never mutated).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_OFFSET_ALIAS_RE = re.compile(
    r"^(?:(?:GMT|UTC))?([+-])(\d{1,2})(?::?(\d{2}))?$",
    re.IGNORECASE,
)


def normalize_timezone(raw: str | None) -> str | None:
    """Normalize a user-supplied timezone into an IANA name.

    - ``None`` / blank -> ``None``.
    - Valid IANA names (``Asia/Shanghai``, ``UTC``, ...) are returned stripped.
    - Offset aliases (``GMT+8``, ``UTC+08:00``, ``+08:00``, ``UTC-5``, ...) map
      to ``UTC`` (zero offset) or POSIX-inverted ``Etc/GMT`` names. Note the
      POSIX sign inversion: ``UTC+8`` -> ``Etc/GMT-8`` (offset +08:00).
    - Anything else raises ``ValueError``.
    """
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        return None

    match = _OFFSET_ALIAS_RE.fullmatch(value)
    if match is not None:
        sign, hours_raw, minutes_raw = match.groups()
        hours = int(hours_raw)
        minutes = int(minutes_raw) if minutes_raw is not None else 0
        if minutes == 0:
            offset_hours = hours if sign == "+" else -hours
            if offset_hours == 0:
                return "UTC"
            if -12 <= offset_hours <= 14:
                # POSIX Etc/GMT zones invert the sign: UTC+8 is Etc/GMT-8.
                if offset_hours > 0:
                    return f"Etc/GMT-{offset_hours}"
                return f"Etc/GMT+{abs(offset_hours)}"
        raise ValueError(f"invalid timezone: {raw}")

    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"invalid timezone: {raw}") from None
    return value


def _format_utc_offset(offset: timedelta | None) -> str:
    total_minutes = int((offset or timedelta(0)).total_seconds() // 60)
    sign = "+" if total_minutes >= 0 else "-"
    total_minutes = abs(total_minutes)
    hours, minutes = divmod(total_minutes, 60)
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def format_message_timestamp_note(dt: datetime, tz_name: str | None) -> str:
    """Render the KV-cache-safe ``<message-time>`` note for one HumanMessage.

    Configured, valid timezone -> local time with IANA name and UTC offset.
    Missing/invalid timezone -> UTC plus a gentle hint telling the agent to ask
    the user and persist via ``ovo_set_user_timezone`` before local schedules.
    """
    dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)

    clean_tz = tz_name.strip() if tz_name is not None else ""
    zone: ZoneInfo | None = None
    if clean_tz:
        try:
            zone = ZoneInfo(clean_tz)
        except (ZoneInfoNotFoundError, ValueError):
            zone = None

    if zone is not None:
        local = dt.astimezone(zone)
        offset = _format_utc_offset(local.utcoffset())
        stamp = local.strftime("%Y-%m-%d %H:%M %a")
        return f"<message-time>{stamp} · {clean_tz} ({offset})</message-time>"

    stamp = dt.strftime("%Y-%m-%d %H:%M %a")
    return (
        f"<message-time>{stamp} · UTC "
        "(user timezone not configured; ask the user and save via "
        "ovo_set_user_timezone before creating local-time schedules)</message-time>"
    )
