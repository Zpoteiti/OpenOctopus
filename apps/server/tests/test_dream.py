"""Dream memory-consolidation tests (Phase 2 P2-PR2).

- **Recursive schema assertion**: the consolidation tool schema is fully
  inlined — zero ``$defs``, zero ``$ref``, ``additionalProperties: false``.
- Tool-call extraction, text-JSON fallback and hard parse failure.
- Real pgvector persistence: a new ``MEMORY.md`` version supersedes the old
  one; notes are stored with embeddings; team isolation holds.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy import select

from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from ovo_server.core.security import hash_password
from ovo_server.models import MemoryItem, Team, TeamMember, TeamRole, User
from ovo_server.services import memory_service
from ovo_server.services.dream import (
    CONSOLIDATION_TOOL,
    CONSOLIDATION_TOOL_SCHEMA,
    DreamParseError,
    build_digest,
    extract_consolidation,
    run_dream,
)
from tests.fake_model import ScriptedModel, final_message, tool_call_message

# -- schema contract ---------------------------------------------------------------


def _walk(node: Any):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def test_tool_schema_is_fully_inlined() -> None:
    """Recursive assertion: zero $defs / zero $ref anywhere in the tool schema."""
    for node in _walk(CONSOLIDATION_TOOL_SCHEMA):
        assert "$defs" not in node, "dream tool schema must not use $defs"
        assert "$ref" not in node, "dream tool schema must not use $ref"


def test_tool_schema_is_closed_and_typed() -> None:
    schema = CONSOLIDATION_TOOL_SCHEMA
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"memory_markdown", "notes"}
    properties = schema["properties"]
    assert properties["memory_markdown"]["type"] == "string"
    assert properties["notes"]["type"] == "array"
    assert properties["notes"]["items"]["type"] == "string"

    tool = CONSOLIDATION_TOOL
    assert tool["name"] == "consolidate_memory"
    assert tool["parameters"] is schema
    # The whole tool dict also carries no $defs/$ref.
    for node in _walk(tool):
        assert "$defs" not in node
        assert "$ref" not in node


# -- extraction ----------------------------------------------------------------------


def test_extract_from_tool_call() -> None:
    message = tool_call_message(
        "consolidate_memory",
        {"memory_markdown": "# Memory\n- fact", "notes": ["fact one", "fact two"]},
    )
    payload, source = extract_consolidation(message)
    assert source == "tool_call"
    assert payload.memory_markdown == "# Memory\n- fact"
    assert payload.notes == ["fact one", "fact two"]


def test_extract_from_text_json_fallback() -> None:
    message = AIMessage(
        content=(
            "Sure! Here is the consolidation:\n"
            '```json\n{"memory_markdown": "updated memory", "notes": ["n1"]}\n```\n'
        )
    )
    payload, source = extract_consolidation(message)
    assert source == "text_json"
    assert payload.memory_markdown == "updated memory"
    assert payload.notes == ["n1"]


def test_extract_failure_raises() -> None:
    with pytest.raises(DreamParseError):
        extract_consolidation(AIMessage(content="I forgot to use the tool."))
    with pytest.raises(DreamParseError):
        extract_consolidation(AIMessage(content=""))
    with pytest.raises(DreamParseError):
        extract_consolidation(
            tool_call_message("consolidate_memory", {"memory_markdown": 42, "notes": "x"})
        )


def test_build_digest_shapes() -> None:
    digest = build_digest(current_memory=None, notes=[], messages=[])
    assert "(empty)" in digest and "(none)" in digest
    digest = build_digest(current_memory="old", notes=["n"], messages=["m"])
    assert "old" in digest and "n" in digest and "m" in digest


# -- real persistence ------------------------------------------------------------------


async def _team_with_user(db: Database) -> tuple[uuid.UUID, uuid.UUID]:
    async with db.session() as session:
        user = User(
            email=f"dream-{uuid.uuid4().hex[:8]}@test.local",
            password_hash=hash_password("x"),
            display_name="Dreamer",
        )
        session.add(user)
        await session.flush()
        team = Team(name=f"dream {uuid.uuid4().hex[:6]}", slug=f"dream-{uuid.uuid4().hex[:6]}")
        session.add(team)
        await session.flush()
        session.add(TeamMember(team_id=team.id, user_id=user.id, role=TeamRole.OWNER))
        await session.commit()
        return team.id, user.id


async def test_run_dream_tool_call_persists_versions(
    database: Database, bus: NatsBus, settings: Settings
) -> None:
    """Tool-call consolidation: MEMORY.md v1 then v2 supersedes v1; notes embedded."""
    team_id, user_id = await _team_with_user(database)

    model = ScriptedModel(
        responses=[
            tool_call_message(
                "consolidate_memory",
                {"memory_markdown": "# v1 memory", "notes": ["first fact"]},
                call_id="d1",
            ),
            final_message("done"),
        ]
    )
    outcome = await run_dream(
        database, bus, settings, team_id=team_id, user_id=user_id, model=model
    )
    assert outcome.source == "tool_call"
    assert outcome.memory_version == 1
    assert outcome.notes_saved == 1

    async with database.session() as db:
        current = await memory_service.get_document(db, team_id=team_id, document_key="MEMORY.md")
        assert current is not None
        assert current.version == 1
        assert current.content == "# v1 memory"
        assert current.embedding is not None  # pgvector embedding present

        notes = await memory_service.list_notes(db, team_id=team_id)
        assert [n.content for n in notes] == ["first fact"]
        assert all(n.embedding is not None for n in notes)
        await db.commit()

    # Second cycle supersedes v1 with v2.
    model2 = ScriptedModel(
        responses=[
            tool_call_message(
                "consolidate_memory",
                {"memory_markdown": "# v2 memory", "notes": []},
                call_id="d2",
            ),
            final_message("done"),
        ]
    )
    outcome2 = await run_dream(
        database, bus, settings, team_id=team_id, user_id=user_id, model=model2
    )
    assert outcome2.memory_version == 2

    async with database.session() as db:
        current = await memory_service.get_document(db, team_id=team_id, document_key="MEMORY.md")
        assert current is not None and current.version == 2
        history = await memory_service.get_document_history(
            db, team_id=team_id, document_key="MEMORY.md"
        )
        assert [item.version for item in history] == [2, 1]
        assert sum(1 for item in history if item.is_current) == 1
        await db.commit()


async def test_run_dream_text_json_fallback(
    database: Database, bus: NatsBus, settings: Settings
) -> None:
    """A prose answer with embedded JSON still consolidates (text_json source)."""
    team_id, user_id = await _team_with_user(database)

    model = ScriptedModel(
        responses=[
            AIMessage(
                content='Here you go: {"memory_markdown": "fallback memory", "notes": ["fb"]}'
            ),
            final_message("done"),
        ]
    )
    outcome = await run_dream(
        database, bus, settings, team_id=team_id, user_id=user_id, model=model
    )
    assert outcome.source == "text_json"

    async with database.session() as db:
        current = await memory_service.get_document(db, team_id=team_id, document_key="MEMORY.md")
        assert current is not None and current.content == "fallback memory"
        await db.commit()


async def test_run_dream_is_team_scoped(
    database: Database, bus: NatsBus, settings: Settings
) -> None:
    """Team A's dream never touches team B's memory."""
    team_a, user_a = await _team_with_user(database)
    team_b, user_b = await _team_with_user(database)

    model = ScriptedModel(
        responses=[
            tool_call_message(
                "consolidate_memory",
                {"memory_markdown": "A-only", "notes": ["a-fact"]},
                call_id="t1",
            ),
            final_message("done"),
        ]
    )
    await run_dream(database, bus, settings, team_id=team_a, user_id=user_a, model=model)

    async with database.session() as db:
        b_doc = await memory_service.get_document(db, team_id=team_b, document_key="MEMORY.md")
        assert b_doc is None
        b_notes = await memory_service.list_notes(db, team_id=team_b)
        assert b_notes == []
        a_docs = (
            await db.execute(
                select(MemoryItem).where(MemoryItem.team_id == team_a)
            )
        ).scalars().all()
        assert len(a_docs) == 2  # MEMORY.md v1 + one note
        await db.commit()
