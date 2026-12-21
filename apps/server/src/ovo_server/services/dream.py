"""Dream — reliable memory consolidation (Phase 2).

A Dream cycle reads the team's current ``MEMORY.md`` + recent notes + recent
messages, asks the model to produce a consolidated update, and persists:

- a new **version** of ``MEMORY.md`` (``memory_service.put_document`` supersedes
  the current row and bumps ``version``), and
- every consolidated note as a pgvector-embedded ``memory_items`` row.

Iron laws honoured here (v1's classic failure modes):

- **The tool schema is fully inlined** — zero ``$defs``, zero ``$ref``,
  ``additionalProperties: false``. Third-party endpoints that do not resolve
  ``$ref`` (the v1 0-tool-call failure) receive a schema they can actually use.
  ``tests/test_dream.py`` asserts this recursively.
- **Text JSON fallback**: if the model answers with prose instead of a tool
  call, the first JSON object in the text is parsed and validated; only a
  total miss counts as a failed cycle (feeding the DLQ budget).
- **Strict validation**: ``memory_markdown`` must be a string and ``notes`` a
  list of strings; anything else raises ``DreamParseError``.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage
from sqlalchemy import select

from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.embeddings import get_embedder
from ovo_server.core.nats import NatsBus
from ovo_server.models import Message, Session, Team
from ovo_server.services import memory_service

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Fully inlined tool contract — ZERO $defs / ZERO $ref (recursive test).
# ---------------------------------------------------------------------------

CONSOLIDATION_TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["memory_markdown", "notes"],
    "properties": {
        "memory_markdown": {
            "type": "string",
            "description": (
                "The full updated MEMORY.md content: a concise, durable summary "
                "of everything the team should remember long-term."
            ),
        },
        "notes": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Individual key facts to persist as searchable memory notes.",
        },
    },
}

CONSOLIDATION_TOOL: dict[str, Any] = {
    "name": "consolidate_memory",
    "description": (
        "Save the consolidated memory produced by this Dream cycle. Call exactly "
        "once with the full updated MEMORY.md and the key facts."
    ),
    "parameters": CONSOLIDATION_TOOL_SCHEMA,
}

_TOOL_NAME = "consolidate_memory"

_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)


class DreamParseError(Exception):
    """The model produced neither a valid tool call nor parseable JSON."""


@dataclass(frozen=True)
class ConsolidationPayload:
    memory_markdown: str
    notes: list[str]


@dataclass
class DreamOutcome:
    team_id: uuid.UUID
    memory_version: int
    notes_saved: int
    digest_length: int
    source: str  # "tool_call" | "text_json"
    detail: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Digest + prompt.
# ---------------------------------------------------------------------------


def build_digest(
    *,
    current_memory: str | None,
    notes: list[str],
    messages: list[str],
) -> str:
    """Compose the consolidation digest from memory + notes + recent messages."""
    sections = ["## Current MEMORY.md", current_memory or "(empty)"]
    sections.append("## Recent notes")
    if notes:
        sections.extend(f"- {note}" for note in notes)
    else:
        sections.append("- (none)")
    sections.append("## Recent conversation excerpts")
    if messages:
        sections.extend(f"- {excerpt}" for excerpt in messages)
    else:
        sections.append("- (none)")
    return "\n".join(sections)


def build_consolidation_prompt(digest: str) -> str:
    return (
        "You are the Dream memory-consolidation cycle of OpenOctopus.\n"
        "Below is a digest of the team's current memory, notes and recent "
        "conversation. Produce ONE consolidated update by calling the "
        f"`{_TOOL_NAME}` tool exactly once.\n\n"
        f"{digest}\n"
    )


# ---------------------------------------------------------------------------
# Extraction (tool call first, text JSON fallback).
# ---------------------------------------------------------------------------


def _validate_payload(raw: dict[str, Any]) -> ConsolidationPayload:
    memory_markdown = raw.get("memory_markdown")
    notes = raw.get("notes")
    if not isinstance(memory_markdown, str):
        raise DreamParseError("'memory_markdown' must be a string")
    if not isinstance(notes, list) or not all(isinstance(n, str) for n in notes):
        raise DreamParseError("'notes' must be a list of strings")
    return ConsolidationPayload(memory_markdown=memory_markdown, notes=[str(n) for n in notes])


def extract_consolidation(message: AIMessage) -> tuple[ConsolidationPayload, str]:
    """Extract the consolidation payload; returns ``(payload, source)``."""
    # 1) Native tool call.
    for call in message.tool_calls or []:
        if call.get("name") == _TOOL_NAME:
            args = call.get("args") or {}
            if isinstance(args, dict):
                return _validate_payload(args), "tool_call"

    # 2) Text JSON fallback: the whole text, then the first {...} block.
    from ovo_server.agent.runtime import extract_message_text

    text = extract_message_text(message).strip()
    if not text:
        raise DreamParseError("empty model response")
    candidates = [text]
    block = _JSON_BLOCK_RE.search(text)
    if block is not None:
        candidates.append(block.group(0))
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return _validate_payload(parsed), "text_json"
    raise DreamParseError("no tool call and no parseable JSON object in the response")


# ---------------------------------------------------------------------------
# The cycle itself.
# ---------------------------------------------------------------------------


async def run_dream(
    database: Database,
    bus: NatsBus,
    settings: Settings,
    *,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
    model: Any,
) -> DreamOutcome:
    """Run one Dream cycle for a team; persists MEMORY.md version + notes.

    Raises ``DreamParseError`` (or whatever the model raises) so the automation
    worker can count the failure toward the DLQ budget.
    """
    embedder = get_embedder(settings)

    async with database.session() as db:
        team = await db.get(Team, team_id)
        is_personal = bool(team.is_personal) if team is not None else False
        dream_scope = (
            memory_service.SCOPE_PERSONAL if is_personal else memory_service.SCOPE_ORG
        )
        current_doc = await memory_service.get_document(
            db, team_id=team_id, document_key="MEMORY.md", scope=dream_scope
        )
        note_rows = await memory_service.list_notes(
            db, team_id=team_id, limit=50, scope=dream_scope
        )
        if is_personal:
            # Group chat messages NEVER enter a user's personal Dream.
            msg_stmt = (
                select(Message.content)
                .join(Session, Session.id == Message.session_id)
                .where(Message.team_id == team_id, Session.is_group.is_(False))
                .order_by(Message.created_at.desc())
                .limit(50)
            )
        else:
            msg_stmt = (
                select(Message.content)
                .where(Message.team_id == team_id)
                .order_by(Message.created_at.desc())
                .limit(50)
            )
        message_rows = (await db.execute(msg_stmt)).scalars().all()

        digest = build_digest(
            current_memory=current_doc.content if current_doc is not None else None,
            notes=[row.content for row in note_rows],
            messages=[str(content)[:500] for content in reversed(list(message_rows))],
        )

    # Release the read transaction before the potentially slow LLM call.
    prompt = build_consolidation_prompt(digest)
    bound = model.bind_tools([CONSOLIDATION_TOOL])
    response = await bound.ainvoke([HumanMessage(content=prompt)])
    if not isinstance(response, AIMessage):
        raise DreamParseError("model returned a non-AIMessage response")

    payload, source = extract_consolidation(response)

    async with database.session() as db:
        updated = await memory_service.put_document(
            db,
            embedder,
            team_id=team_id,
            user_id=user_id,
            document_key="MEMORY.md",
            content=payload.memory_markdown,
            scope=dream_scope,
        )
        for note in payload.notes:
            if note.strip():
                await memory_service.add_note(
                    db,
                    embedder,
                    team_id=team_id,
                    user_id=user_id,
                    content=note.strip(),
                    kind="dream",
                    scope=dream_scope,
                )
        await db.commit()

    logger.info(
        "dream completed: team=%s version=%d notes=%d source=%s",
        team_id,
        updated.version,
        len(payload.notes),
        source,
    )
    return DreamOutcome(
        team_id=team_id,
        memory_version=updated.version,
        notes_saved=len([n for n in payload.notes if n.strip()]),
        digest_length=len(digest),
        source=source,
    )
