"""Deterministic layer-0 gate for group chat reply decisions.

Only the main model can decide that a candidate group message deserves no
reply (``[NO_REPLY]``); this module performs the cheap, deterministic funnel
before any provider call: direct mentions/all-mode pass, noise/other-member/
unbound-sender messages become context only, and the remaining ai_decides
candidates enter a per-group debounce batch with a rate limit.
"""

from __future__ import annotations

import re
import time
import unicodedata
from collections import deque
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from typing import Literal

from openctopus_server.channels.types import ChannelEvent, GroupReplyMode

DEFAULT_DEBOUNCE_SECONDS = 3.0
DEFAULT_COOLDOWN_SECONDS = 60.0
DEFAULT_MAX_AUTO_EVALUATIONS = 3
DEFAULT_BOT_ACTIVE_WINDOW_SECONDS = 120.0

_NOISE_WORDS = frozenset(
    {
        "+1",
        "-1",
        "1",
        "0",
        "ok",
        "okay",
        "k",
        "kk",
        "lol",
        "lmao",
        "haha",
        "hehe",
        "hmm",
        "yes",
        "no",
        "thanks",
        "thx",
        "ty",
        "好的",
        "好",
        "好滴",
        "收到",
        "谢谢",
        "感谢",
        "谢了",
        "666",
        "牛",
        "牛的",
        "赞",
        "强",
        "厉害",
        "嗯",
        "嗯嗯",
        "哦",
        "噢",
        "啊",
        "行",
        "可以",
        "没问题",
        "哈",
        "哈哈",
        "哈哈哈",
        "嘿嘿",
        "草",
    }
)
_NOISE_PATTERN = re.compile(
    r"^(?:哈{2,}|h{2,}|he{2,}|lol+|lmao+|2333*|6{3,}|w{2,}|草+|牛+|赞+|👍+|🙏+|👌+|🔥+)$",
    re.IGNORECASE,
)
_TRAILING_PUNCTUATION = " .,!?~…~。，！？、;:'\"“”‘’（）()[]【】"


@dataclass(frozen=True, slots=True)
class GroupGateDecision:
    action: Literal["trigger", "evaluate", "context_only"]
    reason: str
    auto_reply: bool = False


def is_noise_message(text: str) -> bool:
    """Return True for chit-chat/emoji-only messages with no useful content."""

    stripped = text.strip()
    if not stripped:
        return True
    if not _has_meaningful_text(stripped):
        return True
    normalized = stripped.casefold().strip(_TRAILING_PUNCTUATION)
    if not normalized:
        return True
    if normalized in _NOISE_WORDS:
        return True
    return _NOISE_PATTERN.fullmatch(normalized) is not None


def _has_meaningful_text(text: str) -> bool:
    for char in text:
        if char.isspace():
            continue
        category = unicodedata.category(char)
        # Letters and numbers are meaningful; punctuation, symbols (including
        # emoji), separators, marks, and control characters are not.
        if category[0] in {"L", "N"}:
            return True
    return False


class GroupGate:
    """Stateful per-group gate with injectable clock for deterministic tests."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        max_auto_evaluations: int = DEFAULT_MAX_AUTO_EVALUATIONS,
        active_window_seconds: float = DEFAULT_BOT_ACTIVE_WINDOW_SECONDS,
    ) -> None:
        if debounce_seconds < 0 or cooldown_seconds <= 0 or max_auto_evaluations < 1:
            raise ValueError("Group gate limits must be positive")
        self._clock = clock
        self.debounce_seconds = debounce_seconds
        self.cooldown_seconds = cooldown_seconds
        self.max_auto_evaluations = max_auto_evaluations
        self.active_window_seconds = active_window_seconds
        self._last_bot_activity: dict[Hashable, float] = {}
        self._auto_evaluations: dict[Hashable, deque[float]] = {}

    def now(self) -> float:
        return self._clock()

    def note_bot_activity(self, key: Hashable, *, at: float | None = None) -> None:
        timestamp = self._clock() if at is None else at
        self._last_bot_activity[key] = timestamp

    def bot_active_in_window(self, key: Hashable, *, at: float | None = None) -> bool:
        timestamp = self._clock() if at is None else at
        last = self._last_bot_activity.get(key)
        if last is None:
            return False
        age = timestamp - last
        return 0.0 <= age <= self.active_window_seconds

    def allow_auto_evaluation(self, key: Hashable, *, at: float | None = None) -> bool:
        """Consume one auto-evaluation slot if the per-group cooldown allows it."""

        timestamp = self._clock() if at is None else at
        entries = self._auto_evaluations.setdefault(key, deque())
        cutoff = timestamp - self.cooldown_seconds
        while entries and entries[0] <= cutoff:
            entries.popleft()
        if len(entries) >= self.max_auto_evaluations:
            return False
        entries.append(timestamp)
        return True

    def decide(
        self,
        event: ChannelEvent,
        *,
        group_mode: GroupReplyMode,
        linked: bool,
        key: Hashable,
        at: float | None = None,
    ) -> GroupGateDecision:
        timestamp = self._clock() if at is None else at
        if event.conversation_kind == "dm":
            return GroupGateDecision("trigger", "dm")
        if event.sender_kind != "human":
            return GroupGateDecision("context_only", "non_human_sender")
        explicitly_addressed = event.explicitly_mentions_bot or event.reply_to_bot
        if explicitly_addressed:
            return GroupGateDecision("trigger", "addressed_to_bot")
        if group_mode == "all":
            if not linked:
                return GroupGateDecision("context_only", "unlinked_context")
            return GroupGateDecision("trigger", "group_all")
        if group_mode == "mention":
            return GroupGateDecision("context_only", "not_addressed_to_bot")
        # ai_decides: non-addressed message.
        if not linked:
            return GroupGateDecision("context_only", "unlinked_context")
        if not event.attachments and is_noise_message(event.text):
            return GroupGateDecision("context_only", "noise_filtered")
        active = self.bot_active_in_window(key, at=timestamp)
        replied_to_other = bool(event.reply_context) and not event.reply_to_bot
        if (event.mentions_other_users or replied_to_other) and not active:
            return GroupGateDecision("context_only", "addressed_to_other_member")
        return GroupGateDecision("evaluate", "debounce_queued", auto_reply=True)
