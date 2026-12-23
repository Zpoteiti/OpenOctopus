"""Semantic + keyword hybrid memory service (pgvector, team-scoped).

Retrieval design:

- **Semantic**: pgvector cosine distance (``<=>``) over stored embeddings.
- **Keyword**: case-insensitive substring match (``ILIKE``).
- **Fusion**: reciprocal rank fusion (RRF, k=60) — rank-based, robust to
  incomparable score scales, no magic weights.

Everything is filtered by ``team_id`` first, so cross-tenant leakage is
structurally impossible regardless of embedding similarity.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from ovo_server.core.embeddings import Embedder
from ovo_server.models import MemoryItem, Team

DOCUMENT_KEYS: frozenset[str] = frozenset({"SOUL.md", "MEMORY.md"})
SCOPE_PERSONAL = "personal"
SCOPE_ORG = "org"

_RRF_K = 60


async def _infer_scope(session: AsyncSession, team_id: uuid.UUID, scope: str | None) -> str:
    if scope is not None:
        return scope
    team = await session.get(Team, team_id)
    if team is not None and team.is_personal:
        return SCOPE_PERSONAL
    return SCOPE_ORG


@dataclass(frozen=True)
class MemoryHit:
    """One search result with its fusion score and contributing channels."""

    item_id: uuid.UUID
    kind: str
    content: str
    document_key: str | None
    version: int
    score: float
    channels: list[str]


# -- documents (versioned SOUL.md / MEMORY.md) ------------------------------------


async def put_document(
    session: AsyncSession,
    embedder: Embedder,
    *,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
    document_key: str,
    content: str,
    scope: str | None = None,
) -> MemoryItem:
    """Upsert a versioned document: supersede the current row, insert a new one.

    Exactly one row per ``(team_id, document_key)`` stays ``is_current``.
    """
    if document_key not in DOCUMENT_KEYS:
        raise ValueError(f"document_key must be one of {sorted(DOCUMENT_KEYS)}")

    effective_scope = await _infer_scope(session, team_id, scope)
    current = await _get_current_document(
        session, team_id=team_id, document_key=document_key, for_update=True, scope=effective_scope
    )
    next_version = 1
    if current is not None:
        current.is_current = False
        next_version = current.version + 1

    item = MemoryItem(
        team_id=team_id,
        user_id=user_id,
        kind="document",
        document_key=document_key,
        content=content,
        embedding=embedder.embed(content),
        version=next_version,
        is_current=True,
        scope=effective_scope,
    )
    session.add(item)
    await session.flush()
    return item


async def restore_document_version(
    session: AsyncSession,
    embedder: Embedder,
    *,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
    document_key: str,
    target_version: int,
    scope: str | None = None,
) -> MemoryItem | None:
    """Create a new head version copying content from ``target_version``."""
    effective_scope = await _infer_scope(session, team_id, scope)
    stmt = select(MemoryItem).where(
        MemoryItem.team_id == team_id,
        MemoryItem.document_key == document_key,
        MemoryItem.version == target_version,
        MemoryItem.scope == effective_scope,
    )
    old = (await session.execute(stmt)).scalar_one_or_none()
    if old is None:
        return None
    return await put_document(
        session,
        embedder,
        team_id=team_id,
        user_id=user_id,
        document_key=document_key,
        content=old.content,
        scope=effective_scope,
    )


async def get_document(
    session: AsyncSession,
    *,
    team_id: uuid.UUID,
    document_key: str,
    scope: str | None = None,
) -> MemoryItem | None:
    """The current version of a document (team-scoped)."""
    return await _get_current_document(
        session, team_id=team_id, document_key=document_key, scope=scope
    )


async def get_document_history(
    session: AsyncSession,
    *,
    team_id: uuid.UUID,
    document_key: str,
    scope: str | None = None,
) -> list[MemoryItem]:
    """All versions of a document, newest first (team-scoped)."""
    stmt = select(MemoryItem).where(
        MemoryItem.team_id == team_id,
        MemoryItem.document_key == document_key,
    )
    if scope is not None:
        stmt = stmt.where(MemoryItem.scope == scope)
    result = await session.execute(stmt.order_by(MemoryItem.version.desc()))
    return list(result.scalars().all())


async def _get_current_document(
    session: AsyncSession,
    *,
    team_id: uuid.UUID,
    document_key: str,
    for_update: bool = False,
    scope: str | None = None,
) -> MemoryItem | None:
    stmt = select(MemoryItem).where(
        MemoryItem.team_id == team_id,
        MemoryItem.document_key == document_key,
        MemoryItem.is_current.is_(True),
    )
    if scope is not None:
        stmt = stmt.where(MemoryItem.scope == scope)
    if for_update:
        stmt = stmt.with_for_update()
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


# -- notes ---------------------------------------------------------------------------


async def add_note(
    session: AsyncSession,
    embedder: Embedder,
    *,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
    content: str,
    kind: str = "note",
    session_id: uuid.UUID | None = None,
    scope: str | None = None,
) -> MemoryItem:
    """Store one memory note with its embedding."""
    effective_scope = await _infer_scope(session, team_id, scope)
    item = MemoryItem(
        team_id=team_id,
        user_id=user_id,
        session_id=session_id,
        kind=kind,
        content=content,
        embedding=embedder.embed(content),
        version=1,
        is_current=True,
        scope=effective_scope,
    )
    session.add(item)
    await session.flush()
    return item


async def list_notes(
    session: AsyncSession,
    *,
    team_id: uuid.UUID,
    limit: int = 200,
    scope: str | None = None,
) -> list[MemoryItem]:
    """Recent notes for a team (documents excluded)."""
    stmt = select(MemoryItem).where(
        MemoryItem.team_id == team_id,
        MemoryItem.document_key.is_(None),
    )
    if scope is not None:
        stmt = stmt.where(MemoryItem.scope == scope)
    result = await session.execute(stmt.order_by(MemoryItem.created_at.desc()).limit(limit))
    return list(result.scalars().all())


async def delete_item(
    session: AsyncSession, *, team_id: uuid.UUID, item_id: uuid.UUID
) -> bool:
    """Delete one memory row (team-scoped); False when absent/foreign."""
    item = await session.get(MemoryItem, item_id)
    if item is None or item.team_id != team_id:
        return False
    await session.delete(item)
    return True


# -- hybrid search ----------------------------------------------------------------------


async def hybrid_search(
    session: AsyncSession,
    embedder: Embedder,
    *,
    team_id: uuid.UUID,
    query: str,
    limit: int = 20,
    include_documents: bool = True,
) -> list[MemoryHit]:
    """Semantic + keyword retrieval fused with reciprocal rank fusion.

    Both channels are filtered by ``team_id`` before ranking, so results can
    never cross tenant boundaries.
    """
    query_vector = embedder.embed(query)

    # Channel 1 — semantic (pgvector cosine distance, current versions only).
    semantic_stmt = (
        select(MemoryItem)
        .where(
            MemoryItem.team_id == team_id,
            MemoryItem.is_current.is_(True),
            MemoryItem.embedding.isnot(None),
        )
        .order_by(MemoryItem.embedding.cosine_distance(query_vector))
        .limit(max(limit * 3, 30))
    )
    if not include_documents:
        semantic_stmt = semantic_stmt.where(MemoryItem.document_key.is_(None))
    semantic_rows = list((await session.execute(semantic_stmt)).scalars().all())

    # Channel 2 — keyword (case-insensitive literal substring, current only).
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    keyword_stmt = (
        select(MemoryItem)
        .where(
            MemoryItem.team_id == team_id,
            MemoryItem.is_current.is_(True),
            MemoryItem.content.ilike(f"%{escaped}%", escape="\\"),
        )
        .order_by(MemoryItem.created_at.desc())
        .limit(max(limit * 3, 30))
    )
    if not include_documents:
        keyword_stmt = keyword_stmt.where(MemoryItem.document_key.is_(None))
    keyword_rows = list((await session.execute(keyword_stmt)).scalars().all())

    # Reciprocal rank fusion over both channels.
    scores: dict[uuid.UUID, float] = {}
    channels: dict[uuid.UUID, list[str]] = {}
    by_id: dict[uuid.UUID, MemoryItem] = {}

    for rank, item in enumerate(semantic_rows):
        scores[item.id] = scores.get(item.id, 0.0) + 1.0 / (_RRF_K + rank + 1)
        channels.setdefault(item.id, []).append("semantic")
        by_id[item.id] = item

    for rank, item in enumerate(keyword_rows):
        scores[item.id] = scores.get(item.id, 0.0) + 1.0 / (_RRF_K + rank + 1)
        channels.setdefault(item.id, []).append("keyword")
        by_id[item.id] = item

    ranked = sorted(scores.items(), key=lambda pair: pair[1], reverse=True)[:limit]
    return [
        MemoryHit(
            item_id=item_id,
            kind=item.kind,
            content=item.content,
            document_key=item.document_key,
            version=item.version,
            score=score,
            channels=channels[item_id],
        )
        for item_id, score in ranked
        for item in [by_id[item_id]]
    ]


async def backfill_embeddings(
    session: AsyncSession,
    embedder: Embedder,
    *,
    team_id: uuid.UUID | None = None,
    batch: int = 500,
) -> int:
    """Embed every row missing a vector; returns the number updated."""
    stmt = select(MemoryItem).where(MemoryItem.embedding.is_(None))
    if team_id is not None:
        stmt = stmt.where(MemoryItem.team_id == team_id)
    stmt = stmt.limit(batch)
    items = list((await session.execute(stmt)).scalars().all())
    for item in items:
        item.embedding = embedder.embed(item.content)
    return len(items)


# -- Step 4: global personal brain + group privacy isolation -----------------


async def _personal_team_id(session: AsyncSession, user_id: uuid.UUID) -> uuid.UUID:
    from ovo_server.services.team_service import get_personal_team

    personal = await get_personal_team(session, user_id=user_id)
    if personal is None:
        raise LookupError(f"personal space missing for user {user_id}")
    return personal.id


async def get_personal_document(
    session: AsyncSession, *, user_id: uuid.UUID, document_key: str
) -> MemoryItem | None:
    res = await session.execute(
        select(MemoryItem)
        .where(
            MemoryItem.user_id == user_id,
            MemoryItem.scope == SCOPE_PERSONAL,
            MemoryItem.document_key == document_key,
            MemoryItem.is_current.is_(True),
        )
        .order_by(MemoryItem.version.desc())
        .limit(1)
    )
    return res.scalar_one_or_none()


async def put_personal_document(
    session: AsyncSession,
    embedder: Embedder,
    *,
    user_id: uuid.UUID,
    document_key: str,
    content: str,
) -> MemoryItem:
    team_id = await _personal_team_id(session, user_id)
    return await put_document(
        session,
        embedder,
        team_id=team_id,
        user_id=user_id,
        document_key=document_key,
        content=content,
        scope=SCOPE_PERSONAL,
    )


async def get_personal_document_history(
    session: AsyncSession, *, user_id: uuid.UUID, document_key: str
) -> list[MemoryItem]:
    res = await session.execute(
        select(MemoryItem)
        .where(
            MemoryItem.user_id == user_id,
            MemoryItem.scope == SCOPE_PERSONAL,
            MemoryItem.document_key == document_key,
        )
        .order_by(MemoryItem.version.desc())
    )
    return list(res.scalars().all())


async def list_personal_notes(
    session: AsyncSession, *, user_id: uuid.UUID, limit: int = 200
) -> list[MemoryItem]:
    res = await session.execute(
        select(MemoryItem)
        .where(
            MemoryItem.user_id == user_id,
            MemoryItem.scope == SCOPE_PERSONAL,
            MemoryItem.document_key.is_(None),
        )
        .order_by(MemoryItem.created_at.desc())
        .limit(limit)
    )
    return list(res.scalars().all())


async def add_personal_note(
    session: AsyncSession,
    embedder: Embedder,
    *,
    user_id: uuid.UUID,
    content: str,
    kind: str = "note",
) -> MemoryItem:
    team_id = await _personal_team_id(session, user_id)
    return await add_note(
        session,
        embedder,
        team_id=team_id,
        user_id=user_id,
        content=content,
        kind=kind,
        scope=SCOPE_PERSONAL,
    )


async def delete_personal_item(
    session: AsyncSession, *, user_id: uuid.UUID, item_id: uuid.UUID
) -> bool:
    item = await session.get(MemoryItem, item_id)
    if item is None or item.user_id != user_id or item.scope != SCOPE_PERSONAL:
        return False
    await session.delete(item)
    return True


async def hybrid_search_for_invoker(
    session: AsyncSession,
    embedder: Embedder,
    *,
    user_id: uuid.UUID,
    team_id: uuid.UUID,
    is_group: bool,
    query: str,
    limit: int = 20,
    include_documents: bool = True,
) -> list[MemoryHit]:
    """Invoker-aware hybrid memory search with hard group privacy boundary.

    - ``is_group=True``: STRICTLY org-scoped memory only (personal brain is
      NEVER returned inside group chats).
    - ``is_group=False``: RRF fusion over global personal memory UNION active
      org shared memory.
    """
    visibility_filter: ColumnElement[bool]
    if is_group:
        visibility_filter = (MemoryItem.team_id == team_id) & (MemoryItem.scope == SCOPE_ORG)
    else:
        visibility_filter = or_(
            (MemoryItem.user_id == user_id) & (MemoryItem.scope == SCOPE_PERSONAL),
            (MemoryItem.team_id == team_id) & (MemoryItem.scope == SCOPE_ORG),
        )

    query_vector = embedder.embed(query)
    semantic_stmt = (
        select(MemoryItem)
        .where(
            visibility_filter,
            MemoryItem.is_current.is_(True),
            MemoryItem.embedding.isnot(None),
        )
        .order_by(MemoryItem.embedding.cosine_distance(query_vector))
        .limit(max(limit * 3, 30))
    )
    if not include_documents:
        semantic_stmt = semantic_stmt.where(MemoryItem.document_key.is_(None))
    semantic_rows = list((await session.execute(semantic_stmt)).scalars().all())

    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    keyword_stmt = (
        select(MemoryItem)
        .where(
            visibility_filter,
            MemoryItem.is_current.is_(True),
            MemoryItem.content.ilike(f"%{escaped}%", escape="\\"),
        )
        .order_by(MemoryItem.created_at.desc())
        .limit(max(limit * 3, 30))
    )
    if not include_documents:
        keyword_stmt = keyword_stmt.where(MemoryItem.document_key.is_(None))
    keyword_rows = list((await session.execute(keyword_stmt)).scalars().all())

    scores: dict[uuid.UUID, float] = {}
    channels: dict[uuid.UUID, list[str]] = {}
    by_id: dict[uuid.UUID, MemoryItem] = {}

    for rank, item in enumerate(semantic_rows):
        scores[item.id] = scores.get(item.id, 0.0) + 1.0 / (_RRF_K + rank + 1)
        channels.setdefault(item.id, []).append("semantic")
        by_id[item.id] = item
    for rank, item in enumerate(keyword_rows):
        scores[item.id] = scores.get(item.id, 0.0) + 1.0 / (_RRF_K + rank + 1)
        channels.setdefault(item.id, []).append("keyword")
        by_id[item.id] = item

    ranked = sorted(scores.items(), key=lambda pair: pair[1], reverse=True)[:limit]
    return [
        MemoryHit(
            item_id=item_id,
            kind=item.kind,
            content=item.content,
            document_key=item.document_key,
            version=item.version,
            score=score,
            channels=channels[item_id],
        )
        for item_id, score in ranked
        for item in [by_id[item_id]]
    ]


DEFAULT_EMPTY_MEMORY_PROMPT = (
    "There are currently no personal memories saved yet. Match the user's language "
    "(Chinese or English) and keep the conversation natural. When it fits, briefly "
    "introduce two capabilities: (1) you have your own cloud computer (sandbox), so "
    "you can keep working even when the user's computer is off; (2) with the user's "
    "explicit permission, you can also help control their paired local computer and "
    "browser. When appropriate, suggest trying a practical integration such as Gmail "
    "or Google Calendar via Composio (using the `onboarding-integrations` skill), and "
    "mention that once connected you can optionally configure a heartbeat or cron "
    "schedule to check in and proactively report back. Always check the conversation "
    "history first so you never repeat greetings or questions you already said. You "
    "may ask brief, friendly getting-to-know-you questions (such as their preferred "
    "name, role, timezone, communication preferences, or ongoing projects) and save "
    "durable facts with memory tools — keep it light, never interrogate, and never "
    "derail an urgent request."
)


async def build_invoker_memory_context(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    team_id: uuid.UUID,
    is_group: bool,
) -> str:
    """Assemble prompt memory context; omits personal docs in group chats."""
    sections: list[str] = []
    if not is_group:
        soul_doc = await get_personal_document(
            session, user_id=user_id, document_key="SOUL.md"
        )
        if soul_doc is not None and soul_doc.content.strip():
            sections.append(f"## Personal SOUL.md\n{soul_doc.content.strip()}")
        mem_doc = await get_personal_document(
            session, user_id=user_id, document_key="MEMORY.md"
        )
        if mem_doc is not None and mem_doc.content.strip():
            sections.append(f"## Personal MEMORY.md\n{mem_doc.content.strip()}")
        else:
            sections.append(f"## Personal MEMORY.md\n{DEFAULT_EMPTY_MEMORY_PROMPT}")
    team = await session.get(Team, team_id)
    if team is not None and not team.is_personal:
        org_doc = await get_document(
            session, team_id=team_id, document_key="MEMORY.md", scope=SCOPE_ORG
        )
        if org_doc is not None and org_doc.content.strip():
            sections.append(f"## Organization MEMORY.md\n{org_doc.content.strip()}")
    return "\n\n".join(sections)
