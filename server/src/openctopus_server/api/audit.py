from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.auth.dependencies import get_current_user, require_scope
from openctopus_server.db.models import User
from openctopus_server.db.session import get_db
from openctopus_server.dto.audit import AuditListResponse
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import AuthError
from openctopus_server.services import self_audit
from openctopus_server.services.self_audit import AuditCategory

router = APIRouter(prefix="/api/audit", tags=["Audit"])

_require_read = require_scope("read")


@router.get("/self", response_model=AuditListResponse)
async def list_self_audit(
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    all_users: bool = Query(default=False),
    category: AuditCategory = Query(default="all"),
    user: User = Depends(get_current_user),
    _scope: None = Depends(_require_read),
    db: AsyncSession = Depends(get_db),
) -> AuditListResponse:
    """Paginated self-management audit trail for the caller.

    Admins may pass ``all_users=true`` to review every user's trail.
    ``category`` filters between the full trail, agent self-management rows,
    and device execution rows.
    """
    if all_users and not user.is_admin:
        raise AuthError(ErrorCode.AUTH_FORBIDDEN, "all_users requires an admin account")
    return await self_audit.list_recent(
        db,
        user_id=user.id,
        limit=limit,
        offset=offset,
        all_users=all_users,
        category=category,
    )
