from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID, uuid4

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.async_utils import await_future_cancellation_safe
from openctopus_server.channels.types import ORG_CHANNELS, ExternalChannel, OrgChannel
from openctopus_server.db.models import DiscordConfig, SlackConfig, TelegramConfig, WeComConfig
from openctopus_server.dto.channel import ChannelState
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import ConfigError

SINGLETON_BOT_ROW_ID = 1


@dataclass(frozen=True, slots=True)
class ValidatedBotIdentity:
    identity_id: str
    bot_user_id: str
    display_name: str | None
    avatar_url: str | None
    username: str | None = None


class ChannelCredentialsInvalidError(Exception):
    pass


class ChannelCredentialsUnverifiedError(Exception):
    pass


class ChannelCredentialValidator(Protocol):
    async def validate_discord(self, bot_token: str) -> ValidatedBotIdentity: ...

    async def validate_telegram(self, bot_token: str) -> ValidatedBotIdentity: ...

    async def validate_slack(
        self,
        bot_token: str,
        app_token: str,
    ) -> ValidatedBotIdentity: ...

    async def validate_wecom(
        self,
        bot_id: str,
        secret: str,
    ) -> ValidatedBotIdentity: ...


@dataclass(frozen=True, slots=True)
class SanitizedChannelError:
    code: str
    message: str
    at: datetime


@dataclass(frozen=True, slots=True)
class ChannelRuntimeSnapshot:
    state: ChannelState
    last_error: SanitizedChannelError | None = None


class ChannelConfigRuntime(Protocol):
    def status(
        self,
        channel: ExternalChannel,
    ) -> ChannelRuntimeSnapshot | None: ...

    async def apply(self, channel: ExternalChannel) -> None: ...

    async def remove(self, channel: ExternalChannel) -> None: ...


@dataclass(frozen=True, slots=True)
class ChannelConfigPatch:
    bot_token: str | None = None
    app_token: str | None = None
    bot_id: str | None = None
    bot_secret: str | None = None
    oauth_client_id: str | None = None
    oauth_client_secret: str | None = None
    clear_oauth: bool | None = None


@dataclass(frozen=True, slots=True)
class ChannelConfigView:
    channel: OrgChannel
    configured: bool
    state: ChannelState
    can_manage: bool
    bot_id: str | None
    bot_name: str | None
    bot_avatar_url: str | None
    oauth_configured: bool
    last_error: SanitizedChannelError | None


@dataclass(frozen=True, slots=True)
class _StoredConfig:
    channel: ExternalChannel
    identity_id: str
    credential: str
    secondary_credential: str | None
    bot_user_id: str
    bot_display_name: str | None
    bot_avatar_url: str | None
    oauth_client_id: str | None
    oauth_client_secret: str | None
    binding_generation: UUID
    revision: int


async def list_configs(
    db: AsyncSession,
    *,
    runtime: ChannelConfigRuntime,
    can_manage: bool = False,
) -> list[ChannelConfigView]:
    discord = await db.get(DiscordConfig, SINGLETON_BOT_ROW_ID)
    telegram = await db.get(TelegramConfig, SINGLETON_BOT_ROW_ID)
    slack = await db.get(SlackConfig, SINGLETON_BOT_ROW_ID)
    wecom = await db.get(WeComConfig, SINGLETON_BOT_ROW_ID)
    stored = {
        "discord": _stored_discord(discord) if discord is not None else None,
        "telegram": _stored_telegram(telegram) if telegram is not None else None,
        "slack": _stored_slack(slack) if slack is not None else None,
        "wecom": _stored_wecom(wecom) if wecom is not None else None,
    }
    await db.rollback()
    return [
        _view(
            channel=channel,
            stored=stored[channel],
            can_manage=can_manage,
            runtime_snapshot=_read_runtime_status(runtime, channel),
        )
        for channel in ORG_CHANNELS
    ]


async def patch_config(
    db: AsyncSession,
    *,
    channel: str,
    patch: ChannelConfigPatch,
    validator: ChannelCredentialValidator,
    runtime: ChannelConfigRuntime,
    can_manage: bool = True,
) -> ChannelConfigView:
    platform = _org_channel(channel)
    _validate_patch(platform, patch)
    stored: _StoredConfig | None = None
    for _ in range(10):
        current = await _load_stored(db, channel=platform)
        await db.rollback()
        credentials = _candidate_credentials(platform, current=current, patch=patch)
        _validate_oauth_patch(channel=platform, current=current, patch=patch)
        validated: ValidatedBotIdentity | None = None
        if _has_credential_patch(platform, patch) or current is None:
            validated = await _validate_credentials(
                validator,
                channel=platform,
                credentials=credentials,
            )
        persisted = await _persist_patch(
            db,
            channel=platform,
            patch=patch,
            current=current,
            credentials=credentials,
            validated=validated,
        )
        if persisted is not None:
            stored = persisted
            break
    if stored is None:
        raise ConfigError(
            ErrorCode.CHANNEL_BINDING_CONFLICT,
            "Channel configuration changed concurrently; retry the update",
        )

    runtime_snapshot = await _apply_runtime(runtime, platform)
    return _view(
        channel=platform,
        stored=stored,
        can_manage=can_manage,
        runtime_snapshot=runtime_snapshot,
    )


async def _persist_patch(
    db: AsyncSession,
    *,
    channel: ExternalChannel,
    patch: ChannelConfigPatch,
    current: _StoredConfig | None,
    credentials: tuple[str, str | None],
    validated: ValidatedBotIdentity | None,
) -> _StoredConfig | None:
    now = datetime.now(UTC)
    try:
        async with db.begin():
            if channel == "discord":
                discord_row = await db.scalar(
                    select(DiscordConfig)
                    .where(DiscordConfig.id == SINGLETON_BOT_ROW_ID)
                    .with_for_update()
                )
                if not _matches_current(discord_row, current):
                    return None
                if discord_row is None:
                    assert validated is not None
                    oauth_id, oauth_secret = _resolved_oauth_pair(
                        current_id=None,
                        current_secret=None,
                        default_client_id=validated.identity_id,
                        patch=patch,
                    )
                    discord_row = DiscordConfig(
                        id=SINGLETON_BOT_ROW_ID,
                        bot_token=credentials[0],
                        application_id=validated.identity_id,
                        bot_user_id=validated.bot_user_id,
                        bot_display_name=validated.display_name,
                        bot_avatar_url=validated.avatar_url,
                        oauth_client_id=oauth_id,
                        oauth_client_secret=oauth_secret,
                        binding_generation=uuid4(),
                        revision=1,
                        created_at=now,
                        updated_at=now,
                    )
                    db.add(discord_row)
                else:
                    if validated is not None:
                        identity_changed = (
                            discord_row.application_id != validated.identity_id
                        )
                        discord_row.bot_token = credentials[0]
                        _update_discord_identity(discord_row, validated)
                        if identity_changed:
                            discord_row.binding_generation = uuid4()
                    oauth_id, oauth_secret = _resolved_oauth_pair(
                        current_id=discord_row.oauth_client_id,
                        current_secret=discord_row.oauth_client_secret,
                        default_client_id=discord_row.application_id,
                        patch=patch,
                    )
                    discord_row.oauth_client_id = oauth_id
                    discord_row.oauth_client_secret = oauth_secret
                    discord_row.revision += 1
                    discord_row.updated_at = now
                await db.flush()
                stored = _stored_discord(discord_row)
            elif channel == "telegram":
                telegram_row = await db.scalar(
                    select(TelegramConfig)
                    .where(TelegramConfig.id == SINGLETON_BOT_ROW_ID)
                    .with_for_update()
                )
                if not _matches_current(telegram_row, current):
                    return None
                if telegram_row is None:
                    assert validated is not None
                    telegram_row = TelegramConfig(
                        id=SINGLETON_BOT_ROW_ID,
                        bot_token=credentials[0],
                        bot_user_id=validated.bot_user_id,
                        bot_username=validated.username,
                        bot_display_name=validated.display_name,
                        bot_avatar_url=validated.avatar_url,
                        binding_generation=uuid4(),
                        revision=1,
                        created_at=now,
                        updated_at=now,
                    )
                    db.add(telegram_row)
                else:
                    if validated is not None:
                        identity_changed = (
                            telegram_row.bot_user_id != validated.bot_user_id
                        )
                        telegram_row.bot_token = credentials[0]
                        telegram_row.bot_user_id = validated.bot_user_id
                        telegram_row.bot_username = validated.username
                        telegram_row.bot_display_name = validated.display_name
                        telegram_row.bot_avatar_url = validated.avatar_url
                        if identity_changed:
                            telegram_row.binding_generation = uuid4()
                    telegram_row.revision += 1
                    telegram_row.updated_at = now
                await db.flush()
                stored = _stored_telegram(telegram_row)
            elif channel == "slack":
                slack_row = await db.scalar(
                    select(SlackConfig)
                    .where(SlackConfig.id == SINGLETON_BOT_ROW_ID)
                    .with_for_update()
                )
                if not _matches_current(slack_row, current):
                    return None
                assert credentials[1] is not None
                if slack_row is None:
                    assert validated is not None
                    oauth_id, oauth_secret = _resolved_oauth_pair(
                        current_id=None,
                        current_secret=None,
                        default_client_id=None,
                        patch=patch,
                    )
                    slack_row = SlackConfig(
                        id=SINGLETON_BOT_ROW_ID,
                        bot_token=credentials[0],
                        app_token=credentials[1],
                        team_id=validated.identity_id,
                        bot_user_id=validated.bot_user_id,
                        bot_display_name=validated.display_name,
                        bot_avatar_url=validated.avatar_url,
                        oauth_client_id=oauth_id,
                        oauth_client_secret=oauth_secret,
                        binding_generation=uuid4(),
                        revision=1,
                        created_at=now,
                        updated_at=now,
                    )
                    db.add(slack_row)
                else:
                    if validated is not None:
                        identity_changed = slack_row.team_id != validated.identity_id
                        slack_row.bot_token = credentials[0]
                        slack_row.app_token = credentials[1]
                        slack_row.team_id = validated.identity_id
                        slack_row.bot_user_id = validated.bot_user_id
                        slack_row.bot_display_name = validated.display_name
                        slack_row.bot_avatar_url = validated.avatar_url
                        if identity_changed:
                            slack_row.binding_generation = uuid4()
                    oauth_id, oauth_secret = _resolved_oauth_pair(
                        current_id=slack_row.oauth_client_id,
                        current_secret=slack_row.oauth_client_secret,
                        default_client_id=None,
                        patch=patch,
                    )
                    slack_row.oauth_client_id = oauth_id
                    slack_row.oauth_client_secret = oauth_secret
                    slack_row.revision += 1
                    slack_row.updated_at = now
                await db.flush()
                stored = _stored_slack(slack_row)
            else:
                wecom_row = await db.scalar(
                    select(WeComConfig)
                    .where(WeComConfig.id == SINGLETON_BOT_ROW_ID)
                    .with_for_update()
                )
                if not _matches_current(wecom_row, current):
                    return None
                assert credentials[1] is not None
                if wecom_row is None:
                    assert validated is not None
                    wecom_row = WeComConfig(
                        id=SINGLETON_BOT_ROW_ID,
                        bot_id=credentials[0],
                        secret=credentials[1],
                        bot_display_name=validated.display_name,
                        binding_generation=uuid4(),
                        revision=1,
                        created_at=now,
                        updated_at=now,
                    )
                    db.add(wecom_row)
                else:
                    if validated is not None:
                        identity_changed = wecom_row.bot_id != credentials[0]
                        wecom_row.bot_id = credentials[0]
                        wecom_row.secret = credentials[1]
                        wecom_row.bot_display_name = validated.display_name
                        if identity_changed:
                            wecom_row.binding_generation = uuid4()
                    wecom_row.revision += 1
                    wecom_row.updated_at = now
                await db.flush()
                stored = _stored_wecom(wecom_row)
    except IntegrityError as exc:
        await db.rollback()
        raise ConfigError(
            ErrorCode.CHANNEL_BOT_ALREADY_BOUND,
            "Channel Bot configuration conflicted with an existing record",
        ) from exc
    return stored


async def delete_config(
    db: AsyncSession,
    *,
    channel: str,
    runtime: ChannelConfigRuntime,
) -> None:
    platform = _org_channel(channel)
    model: type[DiscordConfig | TelegramConfig | SlackConfig | WeComConfig]
    if platform == "discord":
        model = DiscordConfig
    elif platform == "telegram":
        model = TelegramConfig
    elif platform == "slack":
        model = SlackConfig
    else:
        model = WeComConfig
    await db.execute(delete(model).where(model.id == SINGLETON_BOT_ROW_ID))
    await db.commit()
    removal = asyncio.create_task(runtime.remove(platform))
    try:
        await await_future_cancellation_safe(removal)
    except Exception:
        pass


async def _load_stored(
    db: AsyncSession,
    *,
    channel: OrgChannel,
) -> _StoredConfig | None:
    if channel == "discord":
        discord = await db.get(DiscordConfig, SINGLETON_BOT_ROW_ID)
        return _stored_discord(discord) if discord is not None else None
    if channel == "telegram":
        telegram = await db.get(TelegramConfig, SINGLETON_BOT_ROW_ID)
        return _stored_telegram(telegram) if telegram is not None else None
    if channel == "slack":
        slack = await db.get(SlackConfig, SINGLETON_BOT_ROW_ID)
        return _stored_slack(slack) if slack is not None else None
    wecom = await db.get(WeComConfig, SINGLETON_BOT_ROW_ID)
    return _stored_wecom(wecom) if wecom is not None else None


def _matches_current(
    row: DiscordConfig | TelegramConfig | SlackConfig | WeComConfig | None,
    current: _StoredConfig | None,
) -> bool:
    if current is None:
        return row is None
    return row is not None and row.revision == current.revision


def _candidate_credentials(
    channel: OrgChannel,
    *,
    current: _StoredConfig | None,
    patch: ChannelConfigPatch,
) -> tuple[str, str | None]:
    if channel in {"discord", "telegram"}:
        token = patch.bot_token or (current.credential if current is not None else None)
        if token is None:
            raise ConfigError(
                ErrorCode.CONFIG_VALIDATION_FAILED,
                f"{channel.capitalize()} create requires bot_token",
            )
        return token, None
    if channel == "wecom":
        bot_id = patch.bot_id or (current.credential if current is not None else None)
        bot_secret = patch.bot_secret or (
            current.secondary_credential if current is not None else None
        )
        if bot_id is None or bot_secret is None:
            raise ConfigError(
                ErrorCode.CONFIG_VALIDATION_FAILED,
                "WeCom create requires bot_id and bot_secret",
            )
        return bot_id, bot_secret

    bot_token = patch.bot_token or (current.credential if current is not None else None)
    app_token = patch.app_token or (
        current.secondary_credential if current is not None else None
    )
    if bot_token is None or app_token is None:
        raise ConfigError(
            ErrorCode.CONFIG_VALIDATION_FAILED,
            "Slack create requires bot_token and app_token",
        )
    return bot_token, app_token


def _validate_oauth_patch(
    *,
    channel: OrgChannel,
    current: _StoredConfig | None,
    patch: ChannelConfigPatch,
) -> None:
    if channel in {"telegram", "wecom"} and (
        patch.oauth_client_id is not None
        or patch.oauth_client_secret is not None
        or patch.clear_oauth is not None
    ):
        raise ConfigError(
            ErrorCode.CONFIG_VALIDATION_FAILED,
            f"{channel} does not support OAuth",
        )
    if patch.clear_oauth and (
        patch.oauth_client_id is not None or patch.oauth_client_secret is not None
    ):
        raise ConfigError(
            ErrorCode.CONFIG_VALIDATION_FAILED,
            "clear_oauth cannot be combined with oauth credentials",
        )
    if patch.oauth_client_id is not None and patch.oauth_client_secret is None:
        existing_secret = current.oauth_client_secret if current is not None else None
        if existing_secret is None:
            raise ConfigError(
                ErrorCode.CONFIG_VALIDATION_FAILED,
                "oauth_client_secret is required when configuring OAuth",
            )
    if (
        channel == "slack"
        and patch.oauth_client_secret is not None
        and patch.oauth_client_id is None
        and (current is None or current.oauth_client_id is None)
    ):
        raise ConfigError(
            ErrorCode.CONFIG_VALIDATION_FAILED,
            "oauth_client_id is required when configuring Slack OAuth",
        )


def _resolved_oauth_pair(
    *,
    current_id: str | None,
    current_secret: str | None,
    default_client_id: str | None,
    patch: ChannelConfigPatch,
) -> tuple[str | None, str | None]:
    if patch.clear_oauth:
        return None, None
    next_id = patch.oauth_client_id if patch.oauth_client_id is not None else current_id
    next_secret = (
        patch.oauth_client_secret
        if patch.oauth_client_secret is not None
        else current_secret
    )
    if next_secret is not None and next_id is None and default_client_id is not None:
        next_id = default_client_id
    return next_id, next_secret


async def _validate_credentials(
    validator: ChannelCredentialValidator,
    *,
    channel: OrgChannel,
    credentials: tuple[str, str | None],
) -> ValidatedBotIdentity:
    try:
        if channel == "discord":
            validated = await validator.validate_discord(credentials[0])
        elif channel == "telegram":
            validated = await validator.validate_telegram(credentials[0])
        elif channel == "slack":
            assert credentials[1] is not None
            validated = await validator.validate_slack(
                credentials[0],
                credentials[1],
            )
        else:
            assert credentials[1] is not None
            validated = await validator.validate_wecom(
                credentials[0],
                credentials[1],
            )
    except ChannelCredentialsInvalidError as exc:
        raise ConfigError(
            ErrorCode.CHANNEL_CREDENTIALS_INVALID,
            "Channel credentials are invalid",
        ) from exc
    except (ChannelCredentialsUnverifiedError, TimeoutError, OSError) as exc:
        raise ConfigError(
            ErrorCode.CHANNEL_CREDENTIALS_UNVERIFIED,
            "Channel credentials could not be verified",
        ) from exc
    if not validated.identity_id or not validated.bot_user_id:
        raise ConfigError(
            ErrorCode.CHANNEL_CREDENTIALS_UNVERIFIED,
            "Channel identity response is incomplete",
        )
    return validated


def _validate_patch(channel: OrgChannel, patch: ChannelConfigPatch) -> None:
    fields_present = any(
        value is not None
        for value in (
            patch.bot_token,
            patch.app_token,
            patch.bot_id,
            patch.bot_secret,
            patch.oauth_client_id,
            patch.oauth_client_secret,
            patch.clear_oauth,
        )
    )
    if not fields_present:
        raise ConfigError(
            ErrorCode.CONFIG_VALIDATION_FAILED,
            "Channel patch must contain at least one field",
        )
    if channel != "slack" and patch.app_token is not None:
        raise ConfigError(
            ErrorCode.CONFIG_VALIDATION_FAILED,
            f"app_token is only supported for Slack, not {channel}",
        )
    if channel == "wecom" and patch.bot_token is not None:
        raise ConfigError(
            ErrorCode.CONFIG_VALIDATION_FAILED,
            "bot_token is not supported for WeCom; use bot_id and bot_secret",
        )
    if channel != "wecom" and (patch.bot_id is not None or patch.bot_secret is not None):
        raise ConfigError(
            ErrorCode.CONFIG_VALIDATION_FAILED,
            f"bot_id and bot_secret are only supported for WeCom, not {channel}",
        )


def _has_credential_patch(
    channel: OrgChannel,
    patch: ChannelConfigPatch,
) -> bool:
    if channel == "slack":
        return patch.bot_token is not None or patch.app_token is not None
    if channel == "wecom":
        return patch.bot_id is not None or patch.bot_secret is not None
    return patch.bot_token is not None


def _update_discord_identity(
    row: DiscordConfig,
    identity: ValidatedBotIdentity,
) -> None:
    row.application_id = identity.identity_id
    row.bot_user_id = identity.bot_user_id
    row.bot_display_name = identity.display_name
    row.bot_avatar_url = identity.avatar_url


async def _apply_runtime(
    runtime: ChannelConfigRuntime,
    channel: ExternalChannel,
) -> ChannelRuntimeSnapshot:
    activation = asyncio.create_task(runtime.apply(channel))
    try:
        await await_future_cancellation_safe(activation)
        snapshot = runtime.status(channel)
    except Exception:
        snapshot = None
    return snapshot or _runtime_unavailable()


def _read_runtime_status(
    runtime: ChannelConfigRuntime,
    channel: ExternalChannel,
) -> ChannelRuntimeSnapshot | None:
    try:
        return runtime.status(channel)
    except Exception:
        return None


def _runtime_unavailable() -> ChannelRuntimeSnapshot:
    return ChannelRuntimeSnapshot(
        state="degraded",
        last_error=SanitizedChannelError(
            code="channel_runtime_unavailable",
            message="Channel runtime is unavailable",
            at=datetime.now(UTC),
        ),
    )


def _view(
    *,
    channel: OrgChannel,
    stored: _StoredConfig | None,
    can_manage: bool,
    runtime_snapshot: ChannelRuntimeSnapshot | None,
) -> ChannelConfigView:
    if stored is None:
        return ChannelConfigView(
            channel=channel,
            configured=False,
            state="stopped",
            can_manage=can_manage,
            bot_id=None,
            bot_name=None,
            bot_avatar_url=None,
            oauth_configured=False,
            last_error=None,
        )
    snapshot = runtime_snapshot or _runtime_unavailable()
    error = snapshot.last_error
    if error is not None:
        error = SanitizedChannelError(
            code=error.code,
            message=error.message[:512],
            at=error.at,
        )
    return ChannelConfigView(
        channel=channel,
        configured=True,
        state=snapshot.state,
        can_manage=can_manage,
        bot_id=stored.identity_id,
        bot_name=stored.bot_display_name,
        bot_avatar_url=stored.bot_avatar_url,
        oauth_configured=bool(stored.oauth_client_secret),
        last_error=error,
    )


def _stored_discord(row: DiscordConfig) -> _StoredConfig:
    return _StoredConfig(
        channel="discord",
        identity_id=row.application_id,
        credential=row.bot_token,
        secondary_credential=None,
        bot_user_id=row.bot_user_id,
        bot_display_name=row.bot_display_name,
        bot_avatar_url=row.bot_avatar_url,
        oauth_client_id=row.oauth_client_id,
        oauth_client_secret=row.oauth_client_secret,
        binding_generation=row.binding_generation,
        revision=row.revision,
    )


def _stored_telegram(row: TelegramConfig) -> _StoredConfig:
    return _StoredConfig(
        channel="telegram",
        identity_id=row.bot_user_id,
        credential=row.bot_token,
        secondary_credential=None,
        bot_user_id=row.bot_user_id,
        bot_display_name=row.bot_display_name,
        bot_avatar_url=row.bot_avatar_url,
        oauth_client_id=None,
        oauth_client_secret=None,
        binding_generation=row.binding_generation,
        revision=row.revision,
    )


def _stored_slack(row: SlackConfig) -> _StoredConfig:
    return _StoredConfig(
        channel="slack",
        identity_id=row.team_id,
        credential=row.bot_token,
        secondary_credential=row.app_token,
        bot_user_id=row.bot_user_id,
        bot_display_name=row.bot_display_name,
        bot_avatar_url=row.bot_avatar_url,
        oauth_client_id=row.oauth_client_id,
        oauth_client_secret=row.oauth_client_secret,
        binding_generation=row.binding_generation,
        revision=row.revision,
    )


def _stored_wecom(row: WeComConfig) -> _StoredConfig:
    return _StoredConfig(
        channel="wecom",
        identity_id=row.bot_id,
        credential=row.bot_id,
        secondary_credential=row.secret,
        bot_user_id=row.bot_id,
        bot_display_name=row.bot_display_name,
        bot_avatar_url=None,
        oauth_client_id=None,
        oauth_client_secret=None,
        binding_generation=row.binding_generation,
        revision=row.revision,
    )


def _org_channel(channel: str) -> OrgChannel:
    if channel == "discord":
        return "discord"
    if channel == "telegram":
        return "telegram"
    if channel == "slack":
        return "slack"
    if channel == "wecom":
        return "wecom"
    raise ConfigError(
        ErrorCode.CHANNEL_NOT_SUPPORTED,
        "Channel is not supported",
    )
