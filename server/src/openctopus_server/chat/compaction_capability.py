"""Configure multi-tier context compaction from the captured model deployment limits."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from pydantic_ai import RunContext
from pydantic_ai.messages import ToolCallPart
from pydantic_ai_harness.compaction import (
    ClampOversizedMessages,
    ClearToolResults,
    DeduplicateFileReads,
    FallbackCompaction,
    SlidingWindowCompaction,
    SummarizingCompaction,
    TieredCompaction,
)

if TYPE_CHECKING:
    from openctopus_server.chat.runner import ChatRuntime

_RUNAWAY_PART_MAX_CHARS = 64_000
_RUNAWAY_KEEP_CHARS = 4_000


def _file_read_key(call: ToolCallPart) -> str | None:
    """Return a deduplication key for ``read_file`` calls with identical target and slice."""
    if call.tool_name != "read_file":
        return None
    try:
        args = call.args_as_dict()
    except (ValueError, TypeError):
        return None
    path = args.get("path")
    if not isinstance(path, str) or not path:
        return None
    location = args.get("device") or args.get("location") or ""
    offset = args.get("offset", "")
    limit = args.get("limit", "")
    pages = args.get("pages", "")
    return f"{location}:{path}:{offset}:{limit}:{pages}"


def _build_tiers() -> tuple[
    ClampOversizedMessages[str],
    DeduplicateFileReads[str],
    ClearToolResults[str],
    FallbackCompaction[str],
]:
    return (
        ClampOversizedMessages[str](
            max_part_chars=_RUNAWAY_PART_MAX_CHARS,
            keep_head_chars=_RUNAWAY_KEEP_CHARS,
            keep_tail_chars=_RUNAWAY_KEEP_CHARS,
        ),
        DeduplicateFileReads[str](
            file_key=_file_read_key,
        ),
        ClearToolResults[str](
            max_messages=1,
            keep_pairs=4,
        ),
        FallbackCompaction[str](
            fallback_chain=(
                SummarizingCompaction[str](
                    keep_messages=8,
                    receipts=True,
                    max_messages=1,
                ),
                SlidingWindowCompaction[str](
                    keep_messages=8,
                    max_messages=1,
                ),
            ),
            max_tokens=None,
        ),
    )


class ConfiguredCompaction(TieredCompaction[str]):
    def __init__(self, runtime: ChatRuntime) -> None:
        super().__init__(
            tiers=_build_tiers(),
            target_fraction=0.8,
        )
        self.runtime = runtime

    async def for_run(self, ctx: RunContext[str]) -> TieredCompaction[str]:
        scope = self.runtime._agent_runs[ctx.deps]
        config = self.runtime._model_configurations[scope.model_revision]
        # Build a clean TieredCompaction instance without carrying host runtime
        # dependencies into any durable workflow arguments.
        tiers = _build_tiers()
        capability = TieredCompaction[str](
            tiers=tiers,
            target_fraction=0.8,
        )
        if config.compaction_threshold_tokens is not None:
            assert config.max_context_tokens is not None
            capability = replace(
                capability,
                target_fraction=None,
                target_tokens=config.max_context_tokens - config.compaction_threshold_tokens,
            )
        elif config.max_context_tokens is not None:
            capability = replace(capability, context_window=config.max_context_tokens)
        return capability
