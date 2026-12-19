from collections.abc import AsyncIterator
from typing import Annotated, Any, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.auth.dependencies import get_current_user
from openctopus_server.chat.attachments import (
    expand_server_workspace_attachments,
    normalize_browser_attachment_refs,
)
from openctopus_server.chat.runner import ChatRuntime, wake_interaction
from openctopus_server.db.engine import get_engine
from openctopus_server.db.models import Session, User
from openctopus_server.db.session import get_db
from openctopus_server.dto.error import ErrorResponse
from openctopus_server.dto.message import MessagesResponse, PostMessageRequest
from openctopus_server.dto.session import (
    DelegateSessionResponse,
    InteractionRespondRequest,
    InteractionResponse,
    SessionPatchRequest,
    SessionResponse,
    SessionSettingsRequest,
    SessionSettingsResponse,
)
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import ChatError
from openctopus_server.services import interactions as interaction_store
from openctopus_server.services import messages, sessions
from openctopus_server.workspace.service import WorkspaceService, get_workspace_service

collection_router = APIRouter(
    prefix="/api/sessions",
    tags=["Sessions"],
)

router = APIRouter(
    prefix="/api/sessions/{session_id}/messages",
    tags=["Sessions"],
)

control_router = APIRouter(
    prefix="/api/sessions/{session_id}",
    tags=["Sessions"],
)


async def get_chat_runtime(request: Request) -> ChatRuntime:
    runtime = getattr(request.app.state, "chat_runtime", None)
    if runtime is None:
        runtime = ChatRuntime(get_engine())
        request.app.state.chat_runtime = runtime
    return runtime


@collection_router.get(
    "",
    response_model=list[SessionResponse],
)
async def list_sessions(
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    include_delegates: bool = False,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[SessionResponse]:
    return await sessions.list_owned(
        db,
        user_id=user.id,
        limit=limit,
        offset=offset,
        is_admin=user.is_admin,
        include_delegates=include_delegates,
    )


@router.get(
    "",
    response_model=MessagesResponse,
)
async def get_messages(
    session_id: UUID,
    before: UUID | None = None,
    after: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    result = await messages.get_messages_response(
        db,
        user_id=user.id,
        session_id=session_id,
        before=before,
        after=after,
        limit=limit,
        is_admin=user.is_admin,
    )
    payload = result.model_dump(mode="json", exclude_none=True)
    payload["active_turn_id"] = (
        str(result.active_turn_id) if result.active_turn_id is not None else None
    )
    payload["last_message_id"] = (
        str(result.last_message_id) if result.last_message_id is not None else None
    )
    return JSONResponse(payload)


@router.post(
    "",
    response_model=None,
    response_class=StreamingResponse,
    responses={
        200: {
            "description": "Newline-delimited best-effort agent events.",
            "content": {
                "application/x-ndjson": {
                    "schema": {"type": "string"},
                }
            },
        },
        400: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        429: {"model": ErrorResponse},
        503: {"model": ErrorResponse},
    },
)
async def post_message(
    session_id: UUID,
    body: PostMessageRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    runtime: ChatRuntime = Depends(get_chat_runtime),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
) -> StreamingResponse:
    async with runtime.session_operation(session_id):
        await messages.preflight_message_target(
            db,
            user_id=user.id,
            session_id=session_id,
        )
        attachment_refs = await normalize_browser_attachment_refs(
            db,
            user_id=user.id,
            attachments=body.attachments,
        )
        content = await expand_server_workspace_attachments(
            db,
            workspace_service=workspace_service,
            user_id=user.id,
            content=[
                block.model_dump(mode="json", exclude_none=True) for block in body.content
            ],
            attachments=body.attachments,
        )
        release_stream = await runtime.reserve_web_stream(session_id)
        try:
            accepted = await messages.accept_message(
                db,
                user=user,
                session_id=session_id,
                content=content,
                attachment_refs=attachment_refs,
                effort=body.effort,
                runner_instance_id=runtime.runner_instance_id,
            )
            await runtime.schedule(accepted)
            subscriber = await runtime.register(accepted, on_close=release_stream)
        except BaseException:
            release_stream()
            raise

    # Explicitly release the pooled DB connection BEFORE entering StreamingResponse,
    # because FastAPI yield-dependencies stay open until the stream closes.
    await db.close()

    async def event_stream() -> AsyncIterator[bytes]:
        try:
            async for chunk in subscriber.ndjson():
                yield chunk
        finally:
            await runtime.unregister(
                session_id=session_id,
                subscriber=subscriber,
            )

    return StreamingResponse(
        event_stream(),
        media_type="application/x-ndjson",
    )


@control_router.get(
    "",
    response_model=SessionResponse,
    responses={400: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
)
async def get_session(
    session_id: UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> SessionResponse:
    return await sessions.get_viewable(
        db,
        user=user,
        session_id=session_id,
    )


@control_router.get(
    "/delegates",
    response_model=list[DelegateSessionResponse],
    responses={400: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
)
async def list_session_delegates(
    session_id: UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[DelegateSessionResponse]:
    return await sessions.list_delegates(
        db,
        user=user,
        parent_session_id=session_id,
    )


@control_router.patch(
    "",
    response_model=SessionResponse,
    responses={400: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
)
async def patch_session(
    session_id: UUID,
    body: SessionPatchRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> SessionResponse:
    return await sessions.patch_owned(
        db,
        user=user,
        session_id=session_id,
        patch=body,
    )


@control_router.get(
    "/interactions/pending",
    response_model=list[InteractionResponse],
    responses={400: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
)
async def list_pending_interactions(
    session_id: UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[InteractionResponse]:
    """Pending durable interactions for one session (approval cards recover after refresh)."""

    session = await db.get(Session, session_id)
    if session is None or not await sessions.can_view_session(db, session=session, user=user):
        raise ChatError(ErrorCode.NOT_FOUND, "Session not found")
    rows = await interaction_store.list_pending_for_session(db, session_id=session_id)
    return [_interaction_response(row) for row in rows]


@control_router.post(
    "/interactions/{interaction_id}/respond",
    response_model=InteractionResponse,
    responses={400: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
)
async def respond_to_interaction(
    session_id: UUID,
    interaction_id: UUID,
    body: InteractionRespondRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> InteractionResponse:
    """Record one approval or AskUser decision and wake the suspended turn."""

    session = await db.get(Session, session_id)
    if session is None or not await sessions.can_view_session(db, session=session, user=user):
        raise ChatError(ErrorCode.NOT_FOUND, "Session not found")
    interaction = await interaction_store.get(db, interaction_id=interaction_id)
    if interaction is None or interaction.session_id != session_id:
        raise ChatError(ErrorCode.NOT_FOUND, "Interaction not found")
    await interaction_store.expire_if_stale(db, interaction=interaction)
    if interaction.status != "pending":
        return _interaction_response(interaction)
    resolved = await interaction_store.respond(db, interaction=interaction, request=body)
    wake_interaction(resolved.id)
    return _interaction_response(resolved)


def _interaction_response(row: Any) -> InteractionResponse:
    return InteractionResponse(
        id=row.id,
        session_id=row.session_id,
        turn_id=row.turn_id,
        user_id=row.user_id,
        kind=cast(Any, row.kind),
        status=cast(Any, row.status),
        payload=dict(row.payload),
        response=dict(row.response) if isinstance(row.response, dict) else None,
        expires_at=row.expires_at,
        created_at=row.created_at,
        resolved_at=row.resolved_at,
    )


@control_router.put(
    "/settings",
    response_model=SessionSettingsResponse,
    responses={400: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
)
async def update_session_settings(
    session_id: UUID,
    body: SessionSettingsRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> SessionSettingsResponse:
    return await sessions.update_session_settings(
        db,
        user=user,
        session_id=session_id,
        allow_personal_resources=body.allow_personal_resources,
    )


@control_router.delete(
    "",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
async def delete_session(
    session_id: UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    runtime: ChatRuntime = Depends(get_chat_runtime),
) -> Response:
    await sessions.delete_owned(
        db,
        user_id=user.id,
        session_id=session_id,
        runtime=runtime,
        is_admin=user.is_admin,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@control_router.post("/cancel", status_code=202)
async def cancel_session(
    session_id: UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    runtime: ChatRuntime = Depends(get_chat_runtime),
) -> dict[str, bool]:
    async with runtime.session_operation(session_id):
        cancel_requested = await messages.request_cancel(
            db,
            user_id=user.id,
            session_id=session_id,
            is_admin=user.is_admin,
        )
        if cancel_requested and runtime.durable.started:
            await runtime.durable.apply_cancellations(session_id)
    return {"cancel_requested": cancel_requested}
