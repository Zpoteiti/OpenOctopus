"""PAT endpoints: list / create / revoke personal access tokens.

The plaintext ``ovo_pat_...`` is returned exactly once at creation; the
database stores only the SHA-256 hash, so listing never reveals it.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, status

from ovo_server.api.deps import Ctx
from ovo_server.api.schemas import TokenCreatedResponse, TokenCreateRequest, TokenOut
from ovo_server.models import ApiToken
from ovo_server.services.auth_service import create_pat, delete_pat, list_pats

router = APIRouter(prefix="/tokens", tags=["tokens"])


@router.get("", response_model=list[TokenOut])
async def list_tokens(ctx: Ctx) -> list[TokenOut]:
    """The caller's PAT metadata (hash-only storage; no plaintext anywhere)."""
    async with ctx.database.session() as session:
        tokens = await list_pats(session, user_id=ctx.user.user_id)
        out = [
            TokenOut(
                id=t.id,
                name=t.name,
                created_at=t.created_at,
                last_used_at=t.last_used_at,
                expires_at=t.expires_at,
            )
            for t in tokens
        ]
        await session.commit()
    return out


@router.post("", response_model=TokenCreatedResponse, status_code=status.HTTP_201_CREATED)
async def create_token(payload: TokenCreateRequest, ctx: Ctx) -> TokenCreatedResponse:
    """Mint a PAT; the plaintext is shown once and never stored."""
    async with ctx.database.session() as session:
        created = await create_pat(
            session, user_id=ctx.user.user_id, name=payload.name, expires_at=payload.expires_at
        )
        await session.commit()
        row = await session.get(ApiToken, created.token_id)

    if row is None:  # pragma: no cover — just inserted
        raise HTTPException(status_code=500, detail="token vanished")
    return TokenCreatedResponse(
        id=row.id,
        name=row.name,
        created_at=row.created_at,
        last_used_at=row.last_used_at,
        expires_at=row.expires_at,
        token=created.plaintext,
    )


@router.delete("/{token_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_token(ctx: Ctx, token_id: uuid.UUID) -> None:
    """Revoke a PAT owned by the caller."""
    async with ctx.database.session() as session:
        removed = await delete_pat(session, user_id=ctx.user.user_id, token_id=token_id)
        await session.commit()
    if not removed:
        raise HTTPException(status_code=404, detail="token not found")
