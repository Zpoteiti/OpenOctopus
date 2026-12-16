"""Personal WeChat (iLink) QR onboarding and status routes."""

from __future__ import annotations

from datetime import datetime
from typing import Literal, NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict

from openctopus_server.auth.dependencies import get_current_user
from openctopus_server.channels.wechat_manager import (
    WeChatManager,
    WeChatQRSessionNotFoundError,
)
from openctopus_server.db.models import User
from openctopus_server.dto.error import ErrorResponse
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import ConfigError, OpenOctopusError

router = APIRouter(prefix="/api/channels/wechat/personal", tags=["Channels"])


class PersonalWeChatConnectionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    status: Literal["disconnected", "connected", "expired"]
    ilink_user_id: str | None = None
    ilink_bot_id: str | None = None
    last_error: str | None = None
    updated_at: datetime | None = None


class PersonalWeChatQRStartResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    session_id: UUID
    qrcode_data_uri: str
    qrcode_url: str
    expires_at: datetime


class PersonalWeChatQRPollResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    status: Literal["wait", "scaned", "confirmed", "expired"]
    connection: PersonalWeChatConnectionResponse | None = None


def get_wechat_manager(request: Request) -> WeChatManager:
    manager = getattr(request.app.state, "wechat_manager", None)
    if manager is None:
        raise ConfigError(
            ErrorCode.CHANNEL_CREDENTIALS_UNVERIFIED,
            "Personal WeChat manager is unavailable",
        )
    return manager  # type: ignore[no-any-return]


@router.get(
    "",
    response_model=PersonalWeChatConnectionResponse,
    responses={503: {"model": ErrorResponse}},
)
async def get_personal_wechat(
    user: User = Depends(get_current_user),
    manager: WeChatManager = Depends(get_wechat_manager),
) -> PersonalWeChatConnectionResponse:
    view = await manager.get_status(user.id)
    return PersonalWeChatConnectionResponse(
        status=view.status,
        ilink_user_id=view.ilink_user_id,
        ilink_bot_id=view.ilink_bot_id,
        last_error=view.last_error,
        updated_at=view.updated_at,
    )


@router.post(
    "/qr",
    response_model=PersonalWeChatQRStartResponse,
    responses={502: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
)
async def start_personal_wechat_qr(
    user: User = Depends(get_current_user),
    manager: WeChatManager = Depends(get_wechat_manager),
) -> PersonalWeChatQRStartResponse:
    try:
        started = await manager.start_qr_login(user.id)
    except Exception as exc:
        _raise_ilink_error("Failed to request WeChat QR code", exc)
    return PersonalWeChatQRStartResponse(
        session_id=started.session_id,
        qrcode_data_uri=started.qrcode_data_uri,
        qrcode_url=started.qrcode_url,
        expires_at=started.expires_at,
    )


@router.get(
    "/qr/{session_id}",
    response_model=PersonalWeChatQRPollResponse,
    responses={
        404: {"model": ErrorResponse},
        502: {"model": ErrorResponse},
        503: {"model": ErrorResponse},
    },
)
async def poll_personal_wechat_qr(
    session_id: UUID,
    user: User = Depends(get_current_user),
    manager: WeChatManager = Depends(get_wechat_manager),
) -> PersonalWeChatQRPollResponse:
    try:
        polled = await manager.poll_qr_status(user.id, session_id)
    except WeChatQRSessionNotFoundError as exc:
        raise OpenOctopusError(ErrorCode.NOT_FOUND, "WeChat QR session not found") from exc
    except Exception as exc:
        _raise_ilink_error("Failed to check WeChat QR status", exc)
    conn = (
        PersonalWeChatConnectionResponse(
            status=polled.connection.status,
            ilink_user_id=polled.connection.ilink_user_id,
            ilink_bot_id=polled.connection.ilink_bot_id,
            last_error=polled.connection.last_error,
            updated_at=polled.connection.updated_at,
        )
        if polled.connection is not None
        else None
    )
    return PersonalWeChatQRPollResponse(status=polled.status, connection=conn)


@router.delete(
    "",
    status_code=204,
    response_model=None,
    responses={503: {"model": ErrorResponse}},
)
async def disconnect_personal_wechat(
    user: User = Depends(get_current_user),
    manager: WeChatManager = Depends(get_wechat_manager),
) -> Response:
    await manager.disconnect(user.id)
    return Response(status_code=204)


def _raise_ilink_error(prefix: str, exc: Exception) -> NoReturn:
    raise OpenOctopusError(ErrorCode.CHANNEL_OAUTH_FAILED, f"{prefix}: {exc}") from exc
