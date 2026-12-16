from __future__ import annotations

from typing import cast

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.auth.dependencies import get_current_user, require_admin
from openctopus_server.channels.types import ExternalChannel
from openctopus_server.db.models import User
from openctopus_server.db.session import get_db
from openctopus_server.dto.channel import (
    ChannelBotResponse,
    ChannelConfigPatchRequest,
    ChannelConfigResponse,
    ChannelLastErrorResponse,
)
from openctopus_server.dto.error import ErrorResponse
from openctopus_server.services import channels
from openctopus_server.services.channels import (
    ChannelConfigPatch,
    ChannelConfigRuntime,
    ChannelCredentialsUnverifiedError,
    ChannelCredentialValidator,
    ChannelRuntimeSnapshot,
    ValidatedBotIdentity,
)

router = APIRouter(prefix="/api/channels", tags=["Channels"])


class _UnavailableCredentialValidator:
    async def validate_discord(self, bot_token: str) -> ValidatedBotIdentity:
        del bot_token
        raise ChannelCredentialsUnverifiedError

    async def validate_telegram(self, bot_token: str) -> ValidatedBotIdentity:
        del bot_token
        raise ChannelCredentialsUnverifiedError

    async def validate_slack(
        self,
        bot_token: str,
        app_token: str,
    ) -> ValidatedBotIdentity:
        del bot_token, app_token
        raise ChannelCredentialsUnverifiedError

    async def validate_wecom(
        self,
        bot_id: str,
        secret: str,
    ) -> ValidatedBotIdentity:
        del bot_id, secret
        raise ChannelCredentialsUnverifiedError


class _UnavailableRuntime:
    def status(self, channel: ExternalChannel) -> ChannelRuntimeSnapshot | None:
        del channel
        return None

    async def apply(self, channel: ExternalChannel) -> None:
        del channel
        raise RuntimeError("channel runtime is unavailable")

    async def remove(self, channel: ExternalChannel) -> None:
        del channel


_UNAVAILABLE_VALIDATOR = _UnavailableCredentialValidator()
_UNAVAILABLE_RUNTIME = _UnavailableRuntime()


def get_channel_credential_validator(request: Request) -> ChannelCredentialValidator:
    validator = getattr(request.app.state, "channel_credential_validator", None)
    return cast(
        ChannelCredentialValidator,
        validator if validator is not None else _UNAVAILABLE_VALIDATOR,
    )


def get_channel_runtime(request: Request) -> ChannelConfigRuntime:
    runtime = getattr(request.app.state, "channel_runtime", None)
    return cast(
        ChannelConfigRuntime,
        runtime if runtime is not None else _UNAVAILABLE_RUNTIME,
    )


@router.get("", response_model=list[ChannelConfigResponse])
async def list_channels(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    runtime: ChannelConfigRuntime = Depends(get_channel_runtime),
) -> list[ChannelConfigResponse]:
    can_manage = user.is_admin
    views = await channels.list_configs(db, runtime=runtime, can_manage=can_manage)
    return [_response(view) for view in views]


@router.patch(
    "/{channel}",
    response_model=ChannelConfigResponse,
    responses={
        400: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        503: {"model": ErrorResponse},
    },
)
async def patch_channel(
    channel: str,
    body: ChannelConfigPatchRequest,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    validator: ChannelCredentialValidator = Depends(
        get_channel_credential_validator
    ),
    runtime: ChannelConfigRuntime = Depends(get_channel_runtime),
) -> ChannelConfigResponse:
    can_manage = user.is_admin
    view = await channels.patch_config(
        db,
        channel=channel,
        patch=ChannelConfigPatch(
            bot_token=body.bot_token,
            app_token=body.app_token,
            bot_id=body.bot_id,
            bot_secret=body.bot_secret,
            oauth_client_id=body.oauth_client_id,
            oauth_client_secret=body.oauth_client_secret,
            clear_oauth=body.clear_oauth,
        ),
        validator=validator,
        runtime=runtime,
        can_manage=can_manage,
    )
    return _response(view)


@router.delete(
    "/{channel}",
    status_code=204,
    response_model=None,
    responses={
        400: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
    },
)
async def delete_channel(
    channel: str,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    runtime: ChannelConfigRuntime = Depends(get_channel_runtime),
) -> Response:
    del user
    await channels.delete_config(
        db,
        channel=channel,
        runtime=runtime,
    )
    return Response(status_code=204)


def _response(view: channels.ChannelConfigView) -> ChannelConfigResponse:
    last_error = (
        ChannelLastErrorResponse(
            code=view.last_error.code,
            message=view.last_error.message,
            at=view.last_error.at,
        )
        if view.last_error is not None
        else None
    )
    return ChannelConfigResponse(
        channel=view.channel,
        configured=view.configured,
        state=view.state,
        can_manage=view.can_manage,
        bot=(
            ChannelBotResponse(
                id=view.bot_id,
                name=view.bot_name,
                avatar_url=view.bot_avatar_url,
            )
            if view.bot_id is not None
            else None
        ),
        credential_hint="Configured" if view.configured else None,
        oauth_configured=view.oauth_configured,
        last_error=last_error,
    )
