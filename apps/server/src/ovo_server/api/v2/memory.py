"""Memory endpoints: org-scoped & global personal brain, versioning, hybrid search."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ovo_server.api.deps import Ctx, require_team_member
from ovo_server.core.embeddings import get_embedder
from ovo_server.services import memory_service
from ovo_server.services.audit import record_audit

router = APIRouter(prefix="/teams", tags=["memory"])

MemberGate = Annotated[None, Depends(require_team_member(None))]


class DocumentOut(BaseModel):
    document_key: str
    version: int
    content: str
    item_id: uuid.UUID
    created_at: str


class DocumentHistoryOut(BaseModel):
    document_key: str
    versions: list[DocumentOut]


class NoteCreateRequest(BaseModel):
    content: str = Field(min_length=1)
    kind: str = Field(default="note", max_length=32)


class NoteOut(BaseModel):
    id: uuid.UUID
    kind: str
    content: str
    created_at: str


class SearchHitOut(BaseModel):
    item_id: uuid.UUID
    kind: str
    content: str
    document_key: str | None
    version: int
    score: float
    channels: list[str]


def _document_out(item: object) -> DocumentOut:
    return DocumentOut(
        document_key=item.document_key or "",  # type: ignore[attr-defined]
        version=item.version,  # type: ignore[attr-defined]
        content=item.content,  # type: ignore[attr-defined]
        item_id=item.id,  # type: ignore[attr-defined]
        created_at=item.created_at.isoformat(),  # type: ignore[attr-defined]
    )


def _hit_out(h: memory_service.MemoryHit) -> SearchHitOut:
    return SearchHitOut(
        item_id=h.item_id,
        kind=h.kind,
        content=h.content,
        document_key=h.document_key,
        version=h.version,
        score=h.score,
        channels=h.channels,
    )


# -- org/team memory (/api/v2/teams/{team_id}/memory) -------------------------


@router.get("/{team_id}/memory/documents/{document_key}", response_model=DocumentOut)
async def get_document(
    ctx: Ctx, team_id: uuid.UUID, document_key: str, _gate: MemberGate
) -> DocumentOut:
    """Current version of SOUL.md / MEMORY.md (404 when absent)."""
    if document_key not in memory_service.DOCUMENT_KEYS:
        raise HTTPException(status_code=422, detail="document_key must be SOUL.md or MEMORY.md")
    async with ctx.database.session() as db:
        item = await memory_service.get_document(
            db, team_id=team_id, document_key=document_key
        )
        await db.commit()
    if item is None:
        raise HTTPException(status_code=404, detail="document not found")
    return _document_out(item)


@router.put("/{team_id}/memory/documents/{document_key}", response_model=DocumentOut)
async def put_document(
    ctx: Ctx, team_id: uuid.UUID, document_key: str, payload: NoteCreateRequest, _gate: MemberGate
) -> DocumentOut:
    """Write a new version of the document (embeddings computed server-side)."""
    if document_key not in memory_service.DOCUMENT_KEYS:
        raise HTTPException(status_code=422, detail="document_key must be SOUL.md or MEMORY.md")
    embedder = get_embedder(ctx.settings)
    async with ctx.database.session() as db:
        item = await memory_service.put_document(
            db,
            embedder,
            team_id=team_id,
            user_id=ctx.user.user_id,
            document_key=document_key,
            content=payload.content,
        )
        await record_audit(
            db,
            action="memory.document.put",
            resource=f"teams/{team_id}/memory/documents/{document_key}",
            user_id=ctx.user.user_id,
            team_id=team_id,
            detail={"version": item.version},
        )
        await db.commit()
    return _document_out(item)


@router.get("/{team_id}/memory/documents/{document_key}/history", response_model=DocumentHistoryOut)
async def get_document_history(
    ctx: Ctx, team_id: uuid.UUID, document_key: str, _gate: MemberGate
) -> DocumentHistoryOut:
    """All versions of a document, newest first."""
    if document_key not in memory_service.DOCUMENT_KEYS:
        raise HTTPException(status_code=422, detail="document_key must be SOUL.md or MEMORY.md")
    async with ctx.database.session() as db:
        items = await memory_service.get_document_history(
            db, team_id=team_id, document_key=document_key
        )
        out = DocumentHistoryOut(
            document_key=document_key, versions=[_document_out(i) for i in items]
        )
        await db.commit()
    return out


@router.post(
    "/{team_id}/memory/documents/{document_key}/restore/{version}",
    response_model=DocumentOut,
)
async def restore_team_document_version(
    ctx: Ctx, team_id: uuid.UUID, document_key: str, version: int, _gate: MemberGate
) -> DocumentOut:
    """Restore an older version by creating a new head version copying its content."""
    if document_key not in memory_service.DOCUMENT_KEYS:
        raise HTTPException(status_code=422, detail="document_key must be SOUL.md or MEMORY.md")
    embedder = get_embedder(ctx.settings)
    async with ctx.database.session() as db:
        item = await memory_service.restore_document_version(
            db,
            embedder,
            team_id=team_id,
            user_id=ctx.user.user_id,
            document_key=document_key,
            target_version=version,
        )
        if item is None:
            raise HTTPException(status_code=404, detail="version not found")
        await db.commit()
    return _document_out(item)


@router.post("/{team_id}/memory/items", response_model=NoteOut, status_code=201)
async def create_note(
    ctx: Ctx, team_id: uuid.UUID, payload: NoteCreateRequest, _gate: MemberGate
) -> NoteOut:
    """Store one memory note (embedding computed server-side)."""
    embedder = get_embedder(ctx.settings)
    async with ctx.database.session() as db:
        item = await memory_service.add_note(
            db,
            embedder,
            team_id=team_id,
            user_id=ctx.user.user_id,
            content=payload.content,
            kind=payload.kind,
        )
        await db.commit()
    return NoteOut(
        id=item.id, kind=item.kind, content=item.content, created_at=item.created_at.isoformat()
    )


@router.get("/{team_id}/memory/items", response_model=list[NoteOut])
async def list_notes(ctx: Ctx, team_id: uuid.UUID, _gate: MemberGate) -> list[NoteOut]:
    """Recent notes for the team."""
    async with ctx.database.session() as db:
        items = await memory_service.list_notes(db, team_id=team_id)
        out = [
            NoteOut(
                id=i.id,
                kind=i.kind,
                content=i.content,
                created_at=i.created_at.isoformat(),
            )
            for i in items
        ]
        await db.commit()
    return out


@router.delete("/{team_id}/memory/items/{item_id}", status_code=204)
async def delete_memory_item(
    ctx: Ctx, team_id: uuid.UUID, item_id: uuid.UUID, _gate: MemberGate
) -> None:
    """Delete one memory row (team-scoped)."""
    async with ctx.database.session() as db:
        removed = await memory_service.delete_item(
            db, team_id=team_id, item_id=item_id
        )
        await db.commit()
    if not removed:
        raise HTTPException(status_code=404, detail="memory item not found")


@router.get("/{team_id}/memory/search", response_model=list[SearchHitOut])
async def search_memory(
    ctx: Ctx,
    team_id: uuid.UUID,
    _gate: MemberGate,
    q: str,
    limit: int = 20,
    include_documents: bool = True,
) -> list[SearchHitOut]:
    """Hybrid semantic + keyword search (RRF fusion, team-scoped)."""
    embedder = get_embedder(ctx.settings)
    async with ctx.database.session() as db:
        hits = await memory_service.hybrid_search(
            db,
            embedder,
            team_id=team_id,
            query=q,
            limit=limit,
            include_documents=include_documents,
        )
        out = [_hit_out(h) for h in hits]
        await db.commit()
    return out
