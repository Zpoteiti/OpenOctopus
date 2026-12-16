"""Epoch-frozen system memory baseline with append-only user-turn delta updates."""

from __future__ import annotations

import hashlib
from copy import copy
from dataclasses import dataclass, replace
from typing import Any

from pydantic_ai import RunContext
from pydantic_ai.messages import (
    InstructionPart,
    ModelRequest,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestContext
from pydantic_ai_harness.memory import Memory

MAIN_MEMORY_FILENAME = "MEMORY.md"
MEMORY_BASELINE_METADATA_KEY = "oo_memory_baseline"
MEMORY_UPDATE_METADATA_KEY = "oo_memory_update"
MEMORY_DATA_PREFIX = "<memory>\n"
MEMORY_DATA_SUFFIX = "\n</memory>"
MEMORY_UPDATE_PREFIX = "<memory-update>\n"
MEMORY_UPDATE_SUFFIX = "\n</memory-update>"

_CHARS_PER_TOKEN = 4
_MIN_FILENAME_LIST_CHARS = 6


@dataclass
class StableMemory(Memory[str]):
    """Freeze session memory in top instructions and emit updates only on user turns.

    Unlike the upstream ``Memory`` capability—which strips and re-appends
    ``<memory>`` to the trailing ``ModelRequest`` on every step (including after
    tool returns)—this capability keeps the session's initial memory snapshot
    frozen in system ``instruction_parts`` for the entire epoch and only appends
    a compact ``<memory-update>`` block inside a real subsequent ``UserPromptPart``
    when persistent memory actually changes.
    """

    async def before_model_request(
        self,
        ctx: RunContext[str],
        request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        if not self.inject_memory or not request_context.messages:
            return request_context

        anchor_pair = next(
            (
                (index, message)
                for index, message in enumerate(request_context.messages)
                if isinstance(message, ModelRequest)
            ),
            None,
        )
        if anchor_pair is None:
            return request_context
        anchor_index, anchor_req = anchor_pair

        latest = request_context.messages[-1]
        if not isinstance(latest, ModelRequest):
            return request_context

        scope_hash = self._scope_hash(ctx)
        baseline = _read_baseline(anchor_req.metadata, scope_hash=scope_hash)

        if baseline is None:
            snapshot = await self._load_rendered_snapshot(ctx)
            if snapshot is None:
                return request_context
            rendered, digest = snapshot
            anchor_meta = dict(anchor_req.metadata or {})
            anchor_meta[MEMORY_BASELINE_METADATA_KEY] = {
                "scope_hash": scope_hash,
                "digest": digest,
                "rendered": rendered,
            }
            updated_anchor = replace(
                anchor_req,
                metadata=anchor_meta,
            )
            request_context.messages[anchor_index] = updated_anchor
            if (
                anchor_index < len(ctx.messages)
                and isinstance(ctx.messages[anchor_index], ModelRequest)
            ):
                ctx.messages[anchor_index] = updated_anchor
            return _with_baseline_instruction(request_context, rendered)

        baseline_digest, baseline_rendered = baseline
        updated_context = _with_baseline_instruction(request_context, baseline_rendered)

        is_tool_return_step = any(
            isinstance(part, ToolReturnPart) for part in latest.parts
        )
        user_part_index = next(
            (
                index
                for index, part in enumerate(latest.parts)
                if isinstance(part, UserPromptPart)
            ),
            None,
        )
        already_checked = _has_update_marker(latest.metadata, scope_hash=scope_hash)
        if is_tool_return_step or user_part_index is None or already_checked:
            return updated_context

        last_seen_digest = _find_last_seen_digest(
            updated_context.messages[:-1],
            scope_hash=scope_hash,
            baseline_digest=baseline_digest,
        )
        snapshot = await self._load_rendered_snapshot(ctx)
        if snapshot is None:
            return updated_context
        current_rendered, current_digest = snapshot

        latest_meta = dict(latest.metadata or {})
        latest_meta[MEMORY_UPDATE_METADATA_KEY] = {
            "scope_hash": scope_hash,
            "digest": current_digest,
        }

        if current_digest == last_seen_digest:
            updated_latest = replace(latest, metadata=latest_meta)
            updated_context.messages[-1] = updated_latest
            if ctx.messages and isinstance(ctx.messages[-1], ModelRequest):
                ctx.messages[-1] = updated_latest
            return updated_context

        update_body = (
            current_rendered
            if current_rendered
            else "Persistent memory is now empty."
        )
        update_block = f"{MEMORY_UPDATE_PREFIX}{update_body}{MEMORY_UPDATE_SUFFIX}"

        existing_user_part = latest.parts[user_part_index]
        assert isinstance(existing_user_part, UserPromptPart)
        updated_parts = list(latest.parts)
        updated_parts[user_part_index] = _prepend_user_part_text(
            existing_user_part, update_block
        )
        updated_latest = replace(
            latest,
            parts=updated_parts,
            metadata=latest_meta,
        )
        updated_context.messages[-1] = updated_latest
        if ctx.messages and isinstance(ctx.messages[-1], ModelRequest):
            ctx.messages[-1] = updated_latest
        return updated_context

    def _scope_hash(self, ctx: RunContext[str]) -> str:
        _, scope = self.resolve_scope(ctx)
        return hashlib.sha256(scope.encode("utf-8")).hexdigest()[:16]

    async def _load_rendered_snapshot(
        self, ctx: RunContext[str]
    ) -> tuple[str, str] | None:
        store, scope = self.resolve_scope(ctx)
        listing_limit = max(1, self.max_tokens * _CHARS_PER_TOKEN // _MIN_FILENAME_LIST_CHARS)
        prefix = f"{scope}/"
        try:
            main = await store.read(
                f"{prefix}{MAIN_MEMORY_FILENAME}",
                max_chars=self.max_memory_size,
            )
            returned_paths = await store.list_paths(prefix, limit=listing_limit + 2)
        except Exception:
            if self.injection_errors == "raise":
                raise
            return None

        subfiles: list[str] = []
        for path in returned_paths[: listing_limit + 2]:
            if not path.startswith(prefix):
                raise RuntimeError("memory backend returned a path outside the requested scope")
            name = path.removeprefix(prefix)
            if "/" not in name and name != MAIN_MEMORY_FILENAME and name.endswith(".md"):
                subfiles.append(name)
        subfiles.sort()
        files_truncated = (
            len(subfiles) > listing_limit or len(returned_paths) >= listing_limit + 2
        )
        subfiles = subfiles[:listing_limit]

        main_content = "" if main is None else main.content
        main_truncated = main is not None and main.truncated
        if not main_content.strip() and not subfiles and not files_truncated:
            rendered = ""
        else:
            rendered = _render_bounded_memory(
                main_content,
                subfiles,
                heading=self.heading,
                max_lines=self.max_lines,
                max_tokens=self.max_tokens,
                main_truncated=main_truncated,
                files_truncated=files_truncated,
            )
        digest = hashlib.sha256(rendered.encode("utf-8")).hexdigest()[:16]
        return rendered, digest


def _read_baseline(
    metadata: dict[str, Any] | None, *, scope_hash: str
) -> tuple[str, str] | None:
    if not isinstance(metadata, dict):
        return None
    raw = metadata.get(MEMORY_BASELINE_METADATA_KEY)
    if not isinstance(raw, dict):
        return None
    if raw.get("scope_hash") != scope_hash:
        return None
    digest = raw.get("digest")
    rendered = raw.get("rendered")
    if not isinstance(digest, str) or not isinstance(rendered, str):
        return None
    return digest, rendered


def _has_update_marker(metadata: dict[str, Any] | None, *, scope_hash: str) -> bool:
    if not isinstance(metadata, dict):
        return False
    raw = metadata.get(MEMORY_UPDATE_METADATA_KEY)
    return isinstance(raw, dict) and raw.get("scope_hash") == scope_hash


def _find_last_seen_digest(
    prior_messages: list[Any], *, scope_hash: str, baseline_digest: str
) -> str:
    for message in reversed(prior_messages):
        if not isinstance(message, ModelRequest) or not isinstance(message.metadata, dict):
            continue
        raw = message.metadata.get(MEMORY_UPDATE_METADATA_KEY)
        if isinstance(raw, dict) and raw.get("scope_hash") == scope_hash:
            digest = raw.get("digest")
            if isinstance(digest, str):
                return digest
    return baseline_digest


def _with_baseline_instruction(
    request_context: ModelRequestContext, rendered: str
) -> ModelRequestContext:
    if not rendered:
        return request_context
    memory_instruction = InstructionPart(
        content=f"{MEMORY_DATA_PREFIX}{rendered}{MEMORY_DATA_SUFFIX}",
        dynamic=False,
    )
    existing_parts = list(request_context.model_request_parameters.instruction_parts or [])
    existing_parts.append(memory_instruction)
    return replace(
        request_context,
        model_request_parameters=replace(
            request_context.model_request_parameters,
            instruction_parts=existing_parts,
        ),
    )


def _prepend_user_part_text(part: UserPromptPart, update_block: str) -> UserPromptPart:
    content = part.content
    if isinstance(content, str):
        return copy(replace(part, content=[update_block, content]))
    items = list(content)
    insert_at = (
        1
        if items and isinstance(items[0], str) and items[0].startswith("<runtime>")
        else 0
    )
    items.insert(insert_at, update_block)
    return copy(replace(part, content=items))


def _render_bounded_memory(
    main_content: str,
    subfiles: list[str],
    *,
    heading: str,
    max_lines: int,
    max_tokens: int,
    main_truncated: bool,
    files_truncated: bool,
) -> str:
    budget = max(1, max_tokens * _CHARS_PER_TOKEN)
    source_lines = main_content.rstrip().splitlines()
    kept_lines = source_lines[-max_lines:] if max_lines else []
    dropped_lines = len(source_lines) - len(kept_lines)

    shown_files = list(subfiles[: min(len(subfiles), budget // 4)])
    omitted_files = len(subfiles) - len(shown_files)

    def build() -> str:
        sections = [f"## {heading}"] if heading else []
        if kept_lines or dropped_lines or main_truncated:
            lines = list(kept_lines)
            if dropped_lines:
                lines.insert(
                    0,
                    f"... [{dropped_lines} earlier lines; use read_memory(\"{MAIN_MEMORY_FILENAME}\") for the full notebook] ...",
                )
            if main_truncated:
                lines.append(
                    f"... [truncated; use read_memory(\"{MAIN_MEMORY_FILENAME}\") or search_memory] ..."
                )
            sections.append("\n".join(lines))
        if shown_files or omitted_files or files_truncated:
            file_items = list(shown_files)
            if omitted_files or files_truncated:
                file_items.append("... (use search_memory for more files)")
            sections.append("Available memory files (use read_memory): " + ", ".join(file_items))
        return "\n\n".join(sections)

    rendered = build()
    while len(rendered) > budget and shown_files:
        shown_files.pop()
        omitted_files += 1
        rendered = build()
    while len(rendered) > budget and kept_lines:
        kept_lines.pop(0)
        dropped_lines += 1
        rendered = build()
    if len(rendered) <= budget:
        return rendered
    return rendered[:budget]
