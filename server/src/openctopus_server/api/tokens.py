from uuid import UUID

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.auth.dependencies import get_current_user, require_scope
from openctopus_server.db.models import User
from openctopus_server.db.session import get_db
from openctopus_server.dto.tokens import (
    TokenCreateRequest,
    TokenCreateResponse,
    TokensResponse,
)
from openctopus_server.services import user_api_tokens

router = APIRouter(prefix="/api/tokens", tags=["Tokens"])

_require_personal = require_scope("manage_personal")


@router.get("", response_model=TokensResponse)
async def list_tokens(
    user: User = Depends(get_current_user),
    _scope: None = Depends(_require_personal),
    db: AsyncSession = Depends(get_db),
) -> TokensResponse:
    items = await user_api_tokens.list_for_user(db, user_id=user.id)
    return TokensResponse(items=items)


@router.post("", status_code=status.HTTP_201_CREATED, response_model=TokenCreateResponse)
async def create_token(
    body: TokenCreateRequest,
    user: User = Depends(get_current_user),
    _scope: None = Depends(_require_personal),
    db: AsyncSession = Depends(get_db),
) -> TokenCreateResponse:
    item, raw_token = await user_api_tokens.issue(db, user=user, request=body)
    return TokenCreateResponse(**item.model_dump(), raw_token=raw_token)


@router.delete("/{token_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_token(
    token_id: UUID,
    user: User = Depends(get_current_user),
    _scope: None = Depends(_require_personal),
    db: AsyncSession = Depends(get_db),
) -> Response:
    await user_api_tokens.revoke(db, user_id=user.id, token_id=token_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
