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

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.core.embeddings import Embedder
from ovo_server.models import MemoryItem

DOCUMENT_KEYS: frozenset[str] = frozenset({"SOUL.md", "MEMORY.md"})

_RRF_K = 60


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
) -> MemoryItem:
    """Upsert a versioned document: supersede the current row, insert a new one.

    Exactly one row per ``(team_id, document_key)`` stays ``is_current``.
    """
    if document_key not in DOCUMENT_KEYS:
        raise ValueError(f"document_key must be one of {sorted(DOCUMENT_KEYS)}")

    current = await _get_current_document(
        session, team_id=team_id, document_key=document_key, for_update=True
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
    )
    session.add(item)
    await session.flush()
    return item


async def get_document(
    session: AsyncSession, *, team_id: uuid.UUID, document_key: str
) -> MemoryItem | None:
    """The current version of a document (team-scoped)."""
    return await _get_current_document(
        session, team_id=team_id, document_key=document_key
    )


async def get_document_history(
    session: AsyncSession, *, team_id: uuid.UUID, document_key: str
) -> list[MemoryItem]:
    """All versions of a document, newest first (team-scoped)."""
    result = await session.execute(
        select(MemoryItem)
        .where(
            MemoryItem.team_id == team_id,
            MemoryItem.document_key == document_key,
        )
        .order_by(MemoryItem.version.desc())
    )
    return list(result.scalars().all())


async def _get_current_document(
    session: AsyncSession,
    *,
    team_id: uuid.UUID,
    document_key: str,
    for_update: bool = False,
) -> MemoryItem | None:
    stmt = select(MemoryItem).where(
        MemoryItem.team_id == team_id,
        MemoryItem.document_key == document_key,
        MemoryItem.is_current.is_(True),
    )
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
) -> MemoryItem:
    """Store one memory note with its embedding."""
    item = MemoryItem(
        team_id=team_id,
        user_id=user_id,
        session_id=session_id,
        kind=kind,
        content=content,
        embedding=embedder.embed(content),
        version=1,
        is_current=True,
    )
    session.add(item)
    await session.flush()
    return item


async def list_notes(
    session: AsyncSession, *, team_id: uuid.UUID, limit: int = 200
) -> list[MemoryItem]:
    """Recent notes for a team (documents excluded)."""
    result = await session.execute(
        select(MemoryItem)
        .where(
            MemoryItem.team_id == team_id,
            MemoryItem.document_key.is_(None),
        )
        .order_by(MemoryItem.created_at.desc())
        .limit(limit)
    )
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
