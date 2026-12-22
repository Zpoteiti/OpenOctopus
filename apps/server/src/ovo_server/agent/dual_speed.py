"""MiniSkydive-style Fast/Slow dual-mode helper for GUI desktop control.

The desktop loop alternates between two reasoning speeds over the SAME
conversation prefix:

- **fast** — observation / routine GUI step. When the connection declares
  support for the ``none`` reasoning effort, use it; otherwise fall back to the
  cheapest supported effort (``minimal`` -> ``low`` -> first declared).
- **slow** — verification, error recovery and risky confirmations. Prefer
  ``low`` (falling back to ``minimal`` / ``medium`` / first declared).

Fast and slow plans share an immutable system+history prefix so switching
speed never invalidates the provider's prompt cache. Mutating actions are
never auto-approved from partial/speculative input:
``ALLOW_SPECULATIVE_MUTATING`` is always ``False``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

SpeedMode = Literal["fast", "slow"]

FAST_MODE: SpeedMode = "fast"
SLOW_MODE: SpeedMode = "slow"

#: Fast-path effort preference order (best first).
_FAST_EFFORT_PREFERENCE: tuple[str, ...] = ("none", "minimal", "low", "medium", "high")
#: Slow-path effort preference order (best first).
_SLOW_EFFORT_PREFERENCE: tuple[str, ...] = ("low", "minimal", "medium", "high", "none")

#: Fast-path intents (GUI observation / routine step).
_FAST_INTENTS: frozenset[str] = frozenset(
    {
        "observe",
        "observation",
        "screen_capture",
        "capture",
        "elements",
        "gui_step",
        "step",
        "fast_action",
    }
)
#: Slow-path intents (verification / error recovery / risky confirmation).
_SLOW_INTENTS: frozenset[str] = frozenset(
    {
        "verify",
        "verification",
        "error_recovery",
        "recovery",
        "retry",
        "risky_confirmation",
        "confirmation",
        "confirm",
        "risky",
    }
)

#: Iron law: never auto-mutate on partial/speculative input.
ALLOW_SPECULATIVE_MUTATING: bool = False


@dataclass(frozen=True)
class SharedPrefix:
    """Immutable system + history prefix reused by both speed modes."""

    system: tuple[Any, ...]
    history: tuple[Any, ...]

    def as_messages(self) -> tuple[Any, ...]:
        """Return the flattened immutable prefix (system first, then history)."""
        return (*self.system, *self.history)

    def __len__(self) -> int:
        return len(self.system) + len(self.history)


@dataclass(frozen=True)
class DualSpeedPlan:
    """One model-call plan: chosen speed, effort and shared immutable prefix."""

    mode: SpeedMode
    reasoning_effort: str | None
    shared_prefix: SharedPrefix
    allow_speculative_mutating: bool = ALLOW_SPECULATIVE_MUTATING
    speculative: bool = False
    mutating: bool = False

    @property
    def requires_confirmation(self) -> bool:
        """True whenever a mutating action must wait for explicit confirmation."""
        return bool(self.mutating and (self.speculative or not self.allow_speculative_mutating))


def _as_tuple(value: Any) -> tuple[Any, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes)):
        return (value,)
    if isinstance(value, tuple):
        return value
    if isinstance(value, Sequence):
        return tuple(value)
    return (value,)


def build_shared_prefix(
    system: Any = None, history: Sequence[Any] | None = None
) -> SharedPrefix:
    """Build an immutable prefix from system prompt/messages + history."""
    return SharedPrefix(system=_as_tuple(system), history=_as_tuple(history))


def classify_speed_mode(intent: str) -> SpeedMode:
    """Map an intent label onto ``fast`` or ``slow`` (defaults to ``fast``)."""
    normalized = (intent or "").strip().lower().replace("-", "_").replace(" ", "_")
    if normalized in _SLOW_INTENTS:
        return SLOW_MODE
    if normalized in _FAST_INTENTS:
        return FAST_MODE
    return FAST_MODE


def choose_reasoning_effort(
    mode: SpeedMode | str,
    reasoning_effort_levels: Sequence[str] | None,
) -> str | None:
    """Pick a supported ``reasoning_effort`` for the requested speed mode.

    Returns ``None`` when the connection declares no reasoning effort support
    (so callers omit the parameter entirely).
    """
    if not reasoning_effort_levels:
        return None
    supported = {str(level).strip().lower() for level in reasoning_effort_levels}
    supported.discard("")
    if not supported:
        return None
    normalized_mode = str(mode).strip().lower()
    preferences = (
        _SLOW_EFFORT_PREFERENCE
        if normalized_mode == SLOW_MODE
        else _FAST_EFFORT_PREFERENCE
    )
    for candidate in preferences:
        if candidate in supported:
            return candidate
    # Fallback: preserve declaration order and return the first usable level.
    for level in reasoning_effort_levels:
        cleaned = str(level).strip().lower()
        if cleaned:
            return cleaned
    return None


def plan_dual_speed(
    *,
    intent: str = "observe",
    reasoning_effort_levels: Sequence[str] | None,
    prefix: SharedPrefix | None = None,
    system: Any = None,
    history: Sequence[Any] | None = None,
    speculative: bool = False,
    mutating: bool = False,
) -> DualSpeedPlan:
    """Build a dual-speed plan sharing one immutable system+history prefix."""
    mode = classify_speed_mode(intent)
    shared_prefix = prefix if prefix is not None else build_shared_prefix(system, history)
    effort = choose_reasoning_effort(mode, reasoning_effort_levels)
    return DualSpeedPlan(
        mode=mode,
        reasoning_effort=effort,
        shared_prefix=shared_prefix,
        allow_speculative_mutating=ALLOW_SPECULATIVE_MUTATING,
        speculative=bool(speculative),
        mutating=bool(mutating),
    )


def allow_speculative_mutating() -> bool:
    """Return the iron-law flag (always ``False``)."""
    return ALLOW_SPECULATIVE_MUTATING


def can_auto_mutate(*, speculative: bool, mutating: bool) -> bool:
    """True only for an explicit, non-speculative mutating action."""
    return bool(mutating and not speculative and ALLOW_SPECULATIVE_MUTATING)
