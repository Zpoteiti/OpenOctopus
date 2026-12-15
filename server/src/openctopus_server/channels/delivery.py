from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

MAX_DELIVERY_ACTIONS = 32

ActionResultStatus = Literal["sent", "failed", "unknown"]
ActionFinalStatus = Literal["sent", "failed", "unknown", "skipped"]
DeliveryAggregateStatus = Literal["sent", "partial", "failed", "unknown"]


class DeliveryPlanTooLargeError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ActionResult:
    status: ActionResultStatus
    platform_message_id: str | None = None
    artifact_id: str | None = None
    error_code: str | None = None
    error_message: str | None = None


def split_text_actions(
    content: str,
    *,
    max_chars: int,
    max_actions: int = MAX_DELIVERY_ACTIONS,
) -> tuple[str, ...]:
    """Split text without loss, preferring newline, then whitespace boundaries."""
    if not content:
        raise ValueError("Delivery text must not be empty")
    if max_chars <= 0:
        raise ValueError("Text action limit must be positive")
    if max_actions <= 0:
        raise ValueError("Delivery action limit must be positive")

    remaining = content
    chunks: list[str] = []
    while remaining:
        if len(chunks) == max_actions:
            raise DeliveryPlanTooLargeError(
                f"Delivery plan exceeds the {max_actions}-action limit"
            )
        if len(remaining) <= max_chars:
            chunks.append(remaining)
            break

        candidate = remaining[:max_chars]
        split_at = candidate.rfind("\n")
        if split_at < 0:
            split_at = _last_whitespace(candidate)
        boundary = split_at + 1 if split_at >= 0 else max_chars
        chunks.append(remaining[:boundary])
        remaining = remaining[boundary:]

    return tuple(chunks)


def _last_whitespace(value: str) -> int:
    for index in range(len(value) - 1, -1, -1):
        if value[index].isspace():
            return index
    return -1
