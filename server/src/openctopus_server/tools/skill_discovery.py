"""Progressive disclosure search and session unlocking for Agent Skills."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.db.models import SessionLoadedSkill
from openctopus_server.workspace.skills import (
    MAX_PRELOAD_SKILLS,
    SKILL_COMPACT_GROUP_THRESHOLD,
    SkillCatalogEntry,
)

SEARCH_SKILLS_NAME = "search_skills"
MAX_SEARCH_SKILLS_LIMIT = 25
MAX_LOAD_SKILLS_PER_CALL = MAX_PRELOAD_SKILLS

SEARCH_SKILLS_SCHEMA: dict[str, Any] = {
    "name": SEARCH_SKILLS_NAME,
    "description": (
        "Search available Agent Skills by keyword or group name when compact skill disclosure "
        "is active, and unlock the returned skills for this conversation."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "default": "",
                "description": "Search keywords matching skill name, description, group, or id.",
            },
            "group": {
                "type": ["string", "null"],
                "description": "Optional exact skill group name filter.",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_SEARCH_SKILLS_LIMIT,
                "default": 10,
                "description": "Maximum number of matches to return (1-25).",
            },
        },
        "required": [],
        "additionalProperties": False,
    },
}


def search_skill_catalog(
    catalog: Sequence[SkillCatalogEntry],
    *,
    query: str = "",
    group: str | None = None,
    limit: int = 10,
    loaded_ids: Collection[str] = (),
) -> list[dict[str, Any]]:
    clamped_limit = max(1, min(limit, MAX_SEARCH_SKILLS_LIMIT))
    tokens = [token for token in query.strip().casefold().split() if token]
    group_filter = (
        group.strip().casefold() if group is not None and group.strip() else None
    )
    loaded_set = frozenset(loaded_ids)
    matched: list[tuple[int, SkillCatalogEntry]] = []
    normalized_query = query.strip().casefold()
    for entry in catalog:
        if group_filter is not None and entry.group.casefold() != group_filter:
            continue
        name_key = entry.name.casefold()
        haystack = " ".join(
            (entry.name, entry.description, entry.group, entry.origin)
        ).casefold()
        if tokens and not all(token in haystack for token in tokens):
            continue
        if not tokens:
            rank = 0
        elif normalized_query in {name_key, entry.skill_id.casefold()}:
            rank = 0
        elif all(token in name_key for token in tokens):
            rank = 1
        else:
            rank = 2
        matched.append((rank, entry))
    matched.sort(
        key=lambda item: (
            item[0],
            item[1].group.casefold(),
            item[1].name.casefold(),
            item[1].skill_id,
        )
    )
    return [
        {
            "skill_id": entry.skill_id,
            "name": entry.name,
            "description": entry.description,
            "group": entry.group,
            "loaded": entry.skill_id in loaded_set,
        }
        for _, entry in matched[:clamped_limit]
    ]


async def load_session_skill_ids(
    db: AsyncSession,
    *,
    session_id: UUID,
    invoker_user_id: UUID,
) -> frozenset[str]:
    rows = (
        await db.execute(
            select(SessionLoadedSkill.skill_id).where(
                SessionLoadedSkill.session_id == session_id,
                SessionLoadedSkill.invoker_user_id == invoker_user_id,
            )
        )
    ).scalars()
    return frozenset(rows)


async def persist_session_skill_ids(
    engine: AsyncEngine,
    *,
    session_id: UUID,
    invoker_user_id: UUID,
    skill_ids: Sequence[str],
) -> None:
    unique_ids = list(dict.fromkeys(skill_ids))
    if not unique_ids:
        return
    values = [
        {
            "session_id": session_id,
            "invoker_user_id": invoker_user_id,
            "skill_id": skill_id,
        }
        for skill_id in unique_ids
    ]
    stmt = pg_insert(SessionLoadedSkill).values(values).on_conflict_do_nothing()
    async with AsyncSession(engine, expire_on_commit=False) as db:
        await db.execute(stmt)
        await db.commit()


__all__ = [
    "MAX_LOAD_SKILLS_PER_CALL",
    "MAX_SEARCH_SKILLS_LIMIT",
    "SEARCH_SKILLS_NAME",
    "SEARCH_SKILLS_SCHEMA",
    "SKILL_COMPACT_GROUP_THRESHOLD",
    "load_session_skill_ids",
    "persist_session_skill_ids",
    "search_skill_catalog",
]
