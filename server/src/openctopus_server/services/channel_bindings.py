from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, cast
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.channels.types import ExternalChannel, GroupReplyMode
from openctopus_server.db.models import (
    ChannelBinding,
    ChannelMembership,
    Device,
    DeviceGrant,
    McpConnectionGrant,
    Session,
    User,
    Workspace,
    WorkspaceGrant,
)
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import AuthError, OpenOctopusError

type GrantRole = Literal["viewer", "editor"]


class _Unset:
    pass


_UNSET = _Unset()


@dataclass(frozen=True, slots=True)
class BoundWorkspaceView:
    workspace_id: UUID
    workspace_name: str
    workspace_suffix: str
    role: GrantRole
    is_default: bool
    created_at: datetime


@dataclass(frozen=True, slots=True)
class BoundDeviceView:
    device_id: UUID
    device_name: str
    role: GrantRole
    created_at: datetime


@dataclass(frozen=True, slots=True)
class ChannelMemberView:
    user_id: UUID
    name: str
    email: str
    source: str
    last_seen_at: datetime


@dataclass(frozen=True, slots=True)
class ChannelBindingView:
    id: UUID
    platform: ExternalChannel
    chat_id: str
    display_name: str | None
    default_workspace_id: UUID | None
    group_mode: GroupReplyMode
    group_reply_guidance: str | None
    can_manage: bool
    workspaces: tuple[BoundWorkspaceView, ...]
    devices: tuple[BoundDeviceView, ...]
    members: tuple[ChannelMemberView, ...]
    created_at: datetime
    updated_at: datetime


async def list_bindings(
    db: AsyncSession,
    *,
    user_id: UUID,
    is_admin: bool,
) -> list[ChannelBindingView]:
    if is_admin:
        bindings = list(
            (
                await db.scalars(
                    select(ChannelBinding).order_by(
                        ChannelBinding.platform,
                        ChannelBinding.chat_id,
                    )
                )
            ).all()
        )
    else:
        bindings = list(
            (
                await db.scalars(
                    select(ChannelBinding)
                    .join(
                        ChannelMembership,
                        ChannelMembership.channel_binding_id == ChannelBinding.id,
                    )
                    .where(ChannelMembership.user_id == user_id)
                    .order_by(ChannelBinding.platform, ChannelBinding.chat_id)
                )
            ).all()
        )
    return await _hydrate_bindings(db, bindings, can_manage=is_admin)


async def get_binding(
    db: AsyncSession,
    *,
    binding_id: UUID,
    user_id: UUID,
    is_admin: bool,
) -> ChannelBindingView:
    binding = await db.get(ChannelBinding, binding_id)
    if binding is None:
        raise _not_found()
    if not is_admin:
        membership = await db.get(ChannelMembership, (binding_id, user_id))
        if membership is None:
            raise _not_found()
    return (await _hydrate_bindings(db, [binding], can_manage=is_admin))[0]


async def create_binding(
    db: AsyncSession,
    *,
    platform: ExternalChannel,
    chat_id: str,
    display_name: str | None,
    created_by: UUID,
) -> ChannelBindingView:
    now = datetime.now(UTC)
    binding = ChannelBinding(
        id=uuid.uuid4(),
        platform=platform,
        chat_id=chat_id,
        display_name=display_name,
        created_by=created_by,
        created_at=now,
        updated_at=now,
    )
    if db.in_transaction():
        await db.rollback()
    try:
        async with db.begin():
            db.add(binding)
            await db.flush()
            await db.execute(
                update(Session)
                .where(
                    Session.scope == "channel",
                    Session.channel == platform,
                    Session.chat_id == chat_id,
                    Session.channel_binding_id.is_(None),
                )
                .values(channel_binding_id=binding.id)
            )
    except IntegrityError as exc:
        await db.rollback()
        raise OpenOctopusError(
            ErrorCode.CHANNEL_BINDING_CONFLICT,
            "Channel binding already exists for this chat",
        ) from exc
    return (await _hydrate_bindings(db, [binding], can_manage=True))[0]


async def update_binding(
    db: AsyncSession,
    *,
    binding_id: UUID,
    display_name: str | None | _Unset = _UNSET,
    default_workspace_id: UUID | None | _Unset = _UNSET,
    group_mode: GroupReplyMode | _Unset = _UNSET,
    group_reply_guidance: str | None | _Unset = _UNSET,
) -> ChannelBindingView:
    if db.in_transaction():
        await db.rollback()
    async with db.begin():
        binding = await db.scalar(
            select(ChannelBinding)
            .where(ChannelBinding.id == binding_id)
            .with_for_update()
        )
        if binding is None:
            raise _not_found()
        if not isinstance(display_name, _Unset):
            binding.display_name = display_name
        if not isinstance(default_workspace_id, _Unset):
            if default_workspace_id is not None:
                grant = await db.scalar(
                    select(WorkspaceGrant).where(
                        WorkspaceGrant.workspace_id == default_workspace_id,
                        WorkspaceGrant.subject_kind == "channel",
                        WorkspaceGrant.subject_id == binding_id,
                    )
                )
                if grant is None:
                    raise OpenOctopusError(
                        ErrorCode.INVALID_REQUEST,
                        "Default workspace must first be granted to this channel",
                    )
            binding.default_workspace_id = default_workspace_id
        if not isinstance(group_mode, _Unset):
            binding.group_mode = group_mode
        if not isinstance(group_reply_guidance, _Unset):
            guidance = (
                group_reply_guidance.strip()
                if isinstance(group_reply_guidance, str)
                else None
            )
            binding.group_reply_guidance = guidance or None
        binding.updated_at = datetime.now(UTC)
        await db.flush()
    return (await _hydrate_bindings(db, [binding], can_manage=True))[0]


async def delete_binding(
    db: AsyncSession,
    *,
    binding_id: UUID,
) -> None:
    await db.execute(
        delete(DeviceGrant).where(
            DeviceGrant.subject_kind == "channel",
            DeviceGrant.subject_id == binding_id,
        )
    )
    await db.execute(
        delete(WorkspaceGrant).where(
            WorkspaceGrant.subject_kind == "channel",
            WorkspaceGrant.subject_id == binding_id,
        )
    )
    await db.execute(
        delete(McpConnectionGrant).where(
            McpConnectionGrant.subject_kind == "channel",
            McpConnectionGrant.subject_id == binding_id,
        )
    )
    result = await db.execute(
        delete(ChannelBinding).where(ChannelBinding.id == binding_id)
    )
    await db.commit()
    if (result.rowcount or 0) == 0:  # type: ignore[attr-defined]
        raise _not_found()


async def put_member(
    db: AsyncSession,
    *,
    binding_id: UUID,
    target_user_id: UUID,
) -> ChannelBindingView:
    now = datetime.now(UTC)
    if db.in_transaction():
        await db.rollback()
    async with db.begin():
        binding = await db.scalar(
            select(ChannelBinding)
            .where(ChannelBinding.id == binding_id)
            .with_for_update()
        )
        if binding is None:
            raise _not_found()
        target_user = await db.get(User, target_user_id)
        if target_user is None:
            raise AuthError(ErrorCode.USER_NOT_FOUND, "User not found")
        existing = await db.get(ChannelMembership, (binding_id, target_user_id))
        if existing is None:
            db.add(
                ChannelMembership(
                    channel_binding_id=binding_id,
                    user_id=target_user_id,
                    source="manual",
                    last_seen_at=now,
                )
            )
        else:
            existing.source = "manual"
            existing.last_seen_at = now
        binding.updated_at = now
        await db.flush()
    return (await _hydrate_bindings(db, [binding], can_manage=True))[0]


async def delete_member(
    db: AsyncSession,
    *,
    binding_id: UUID,
    target_user_id: UUID,
) -> None:
    binding = await db.get(ChannelBinding, binding_id)
    if binding is None:
        raise _not_found()
    result = await db.execute(
        delete(ChannelMembership).where(
            ChannelMembership.channel_binding_id == binding_id,
            ChannelMembership.user_id == target_user_id,
        )
    )
    if (result.rowcount or 0) == 0:  # type: ignore[attr-defined]
        await db.rollback()
        raise _not_found()
    binding.updated_at = datetime.now(UTC)
    await db.commit()


async def observe_channel_member(
    db: AsyncSession,
    *,
    platform: ExternalChannel,
    chat_id: str,
    user_id: UUID,
    now: datetime | None = None,
) -> UUID | None:
    binding_id = await db.scalar(
        select(ChannelBinding.id).where(
            ChannelBinding.platform == platform,
            ChannelBinding.chat_id == chat_id,
        )
    )
    if binding_id is None:
        return None
    current = now or datetime.now(UTC)
    existing = await db.scalar(
        select(ChannelMembership)
        .where(
            ChannelMembership.channel_binding_id == binding_id,
            ChannelMembership.user_id == user_id,
        )
        .with_for_update()
    )
    if existing is None:
        db.add(
            ChannelMembership(
                channel_binding_id=binding_id,
                user_id=user_id,
                source="observed",
                last_seen_at=current,
            )
        )
    else:
        existing.last_seen_at = current
    return binding_id


async def _hydrate_bindings(
    db: AsyncSession,
    bindings: list[ChannelBinding],
    *,
    can_manage: bool,
) -> list[ChannelBindingView]:
    if not bindings:
        return []
    binding_ids = [binding.id for binding in bindings]
    default_ws_by_binding = {b.id: b.default_workspace_id for b in bindings}

    ws_rows = (
        await db.execute(
            select(WorkspaceGrant, Workspace)
            .join(Workspace, Workspace.id == WorkspaceGrant.workspace_id)
            .where(
                WorkspaceGrant.subject_kind == "channel",
                WorkspaceGrant.subject_id.in_(binding_ids),
            )
            .order_by(Workspace.name, Workspace.suffix, Workspace.id)
        )
    ).all()
    ws_by_binding: dict[UUID, list[BoundWorkspaceView]] = {bid: [] for bid in binding_ids}
    for grant, workspace in ws_rows:
        binding_id = grant.subject_id
        ws_by_binding[binding_id].append(
            BoundWorkspaceView(
                workspace_id=workspace.id,
                workspace_name=workspace.name,
                workspace_suffix=workspace.suffix,
                role=cast(GrantRole, grant.role),
                is_default=(workspace.id == default_ws_by_binding.get(binding_id)),
                created_at=grant.created_at,
            )
        )
    for ws_list in ws_by_binding.values():
        ws_list.sort(key=lambda item: (not item.is_default, item.workspace_name, item.workspace_id))

    dev_rows = (
        await db.execute(
            select(DeviceGrant, Device)
            .join(Device, Device.id == DeviceGrant.device_id)
            .where(
                DeviceGrant.subject_kind == "channel",
                DeviceGrant.subject_id.in_(binding_ids),
            )
            .order_by(Device.name, Device.id)
        )
    ).all()
    dev_by_binding: dict[UUID, list[BoundDeviceView]] = {bid: [] for bid in binding_ids}
    for dev_grant, device in dev_rows:
        dev_by_binding[dev_grant.subject_id].append(
            BoundDeviceView(
                device_id=device.id,
                device_name=device.name,
                role=cast(GrantRole, dev_grant.role),
                created_at=dev_grant.created_at,
            )
        )

    member_rows = (
        await db.execute(
            select(ChannelMembership, User)
            .join(User, User.id == ChannelMembership.user_id)
            .where(ChannelMembership.channel_binding_id.in_(binding_ids))
            .order_by(User.name, User.id)
        )
    ).all()
    members_by_binding: dict[UUID, list[ChannelMemberView]] = {
        bid: [] for bid in binding_ids
    }
    for mem_link, user in member_rows:
        members_by_binding[mem_link.channel_binding_id].append(
            ChannelMemberView(
                user_id=user.id,
                name=user.name,
                email=user.email,
                source=mem_link.source,
                last_seen_at=mem_link.last_seen_at,
            )
        )

    views = [
        ChannelBindingView(
            id=binding.id,
            platform=cast(ExternalChannel, binding.platform),
            chat_id=binding.chat_id,
            display_name=binding.display_name,
            default_workspace_id=binding.default_workspace_id,
            group_mode=cast(GroupReplyMode, binding.group_mode),
            group_reply_guidance=binding.group_reply_guidance,
            can_manage=can_manage,
            workspaces=tuple(ws_by_binding[binding.id]),
            devices=tuple(dev_by_binding[binding.id]),
            members=tuple(members_by_binding[binding.id]),
            created_at=binding.created_at,
            updated_at=binding.updated_at,
        )
        for binding in bindings
    ]
    await db.rollback()
    return views


def _not_found() -> OpenOctopusError:
    return OpenOctopusError(
        ErrorCode.CHANNEL_BINDING_NOT_FOUND,
        "Channel binding not found",
    )
