from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.channels.types import ExternalChannel
from openctopus_server.db.models import (
    ChannelBinding,
    ChannelDeviceBinding,
    ChannelMembership,
    ChannelWorkspaceBinding,
    Device,
    User,
    Workspace,
    WorkspaceDeletion,
)
from openctopus_server.dto.channel_binding import ChannelWorkspaceAccessPolicy
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import (
    AuthError,
    DeviceError,
    OpenOctopusError,
    WorkspaceError,
)


@dataclass(frozen=True, slots=True)
class BoundWorkspaceView:
    workspace_id: UUID
    workspace_name: str
    workspace_suffix: str
    access_policy: ChannelWorkspaceAccessPolicy
    available_in_member_dm: bool
    is_default: bool
    created_at: datetime


@dataclass(frozen=True, slots=True)
class BoundDeviceView:
    device_id: UUID
    device_name: str
    shared_access: str
    available_in_member_dm: bool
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
    display_name: str | None,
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
        binding.display_name = display_name
        binding.updated_at = datetime.now(UTC)
        await db.flush()
    return (await _hydrate_bindings(db, [binding], can_manage=True))[0]


async def delete_binding(
    db: AsyncSession,
    *,
    binding_id: UUID,
) -> None:
    result = await db.execute(
        delete(ChannelBinding).where(ChannelBinding.id == binding_id)
    )
    await db.commit()
    if (result.rowcount or 0) == 0:  # type: ignore[attr-defined]
        raise _not_found()


async def put_workspace_binding(
    db: AsyncSession,
    *,
    binding_id: UUID,
    workspace_id: UUID,
    access_policy: ChannelWorkspaceAccessPolicy,
    available_in_member_dm: bool,
    is_default: bool,
    bound_by: UUID,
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
        workspace = await db.get(Workspace, workspace_id)
        if workspace is None:
            raise WorkspaceError(
                ErrorCode.WORKSPACE_NOT_FOUND,
                "Workspace not found",
            )
        deletion = await db.get(WorkspaceDeletion, ("shared", workspace_id))
        if deletion is not None:
            raise WorkspaceError(
                ErrorCode.WORKSPACE_SOFT_LOCKED,
                "Workspace is pending deletion",
            )
        if is_default:
            await db.execute(
                update(ChannelWorkspaceBinding)
                .where(
                    ChannelWorkspaceBinding.channel_binding_id == binding_id,
                    ChannelWorkspaceBinding.workspace_id != workspace_id,
                    ChannelWorkspaceBinding.is_default.is_(True),
                )
                .values(is_default=False)
            )
        existing = await db.get(ChannelWorkspaceBinding, (binding_id, workspace_id))
        if existing is None:
            db.add(
                ChannelWorkspaceBinding(
                    channel_binding_id=binding_id,
                    workspace_id=workspace_id,
                    access_policy=access_policy,
                    available_in_member_dm=available_in_member_dm,
                    is_default=is_default,
                    bound_by=bound_by,
                    created_at=now,
                )
            )
        else:
            existing.access_policy = access_policy
            existing.available_in_member_dm = available_in_member_dm
            existing.is_default = is_default
            existing.bound_by = bound_by
        binding.updated_at = now
        await db.flush()
    return (await _hydrate_bindings(db, [binding], can_manage=True))[0]


async def delete_workspace_binding(
    db: AsyncSession,
    *,
    binding_id: UUID,
    workspace_id: UUID,
) -> None:
    binding = await db.get(ChannelBinding, binding_id)
    if binding is None:
        raise _not_found()
    result = await db.execute(
        delete(ChannelWorkspaceBinding).where(
            ChannelWorkspaceBinding.channel_binding_id == binding_id,
            ChannelWorkspaceBinding.workspace_id == workspace_id,
        )
    )
    if (result.rowcount or 0) == 0:  # type: ignore[attr-defined]
        await db.rollback()
        raise _not_found()
    binding.updated_at = datetime.now(UTC)
    await db.commit()


async def put_device_binding(
    db: AsyncSession,
    *,
    binding_id: UUID,
    device_id: UUID,
    available_in_member_dm: bool,
    bound_by: UUID,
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
        device = await db.get(Device, device_id)
        if device is None:
            raise DeviceError(ErrorCode.DEVICE_NOT_FOUND, "Device not found")
        if device.scope != "shared":
            raise DeviceError(
                ErrorCode.DEVICE_INVALID_REQUEST,
                "Only shared devices can be bound to a channel",
            )
        existing = await db.get(ChannelDeviceBinding, (binding_id, device_id))
        if existing is None:
            db.add(
                ChannelDeviceBinding(
                    channel_binding_id=binding_id,
                    device_id=device_id,
                    available_in_member_dm=available_in_member_dm,
                    bound_by=bound_by,
                    created_at=now,
                )
            )
        else:
            existing.available_in_member_dm = available_in_member_dm
            existing.bound_by = bound_by
        binding.updated_at = now
        await db.flush()
    return (await _hydrate_bindings(db, [binding], can_manage=True))[0]


async def delete_device_binding(
    db: AsyncSession,
    *,
    binding_id: UUID,
    device_id: UUID,
) -> None:
    binding = await db.get(ChannelBinding, binding_id)
    if binding is None:
        raise _not_found()
    result = await db.execute(
        delete(ChannelDeviceBinding).where(
            ChannelDeviceBinding.channel_binding_id == binding_id,
            ChannelDeviceBinding.device_id == device_id,
        )
    )
    if (result.rowcount or 0) == 0:  # type: ignore[attr-defined]
        await db.rollback()
        raise _not_found()
    binding.updated_at = datetime.now(UTC)
    await db.commit()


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
) -> None:
    binding_id = await db.scalar(
        select(ChannelBinding.id).where(
            ChannelBinding.platform == platform,
            ChannelBinding.chat_id == chat_id,
        )
    )
    if binding_id is None:
        return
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


async def _hydrate_bindings(
    db: AsyncSession,
    bindings: list[ChannelBinding],
    *,
    can_manage: bool,
) -> list[ChannelBindingView]:
    if not bindings:
        return []
    binding_ids = [binding.id for binding in bindings]

    ws_rows = (
        await db.execute(
            select(ChannelWorkspaceBinding, Workspace)
            .join(Workspace, Workspace.id == ChannelWorkspaceBinding.workspace_id)
            .where(ChannelWorkspaceBinding.channel_binding_id.in_(binding_ids))
            .order_by(
                ChannelWorkspaceBinding.is_default.desc(),
                Workspace.name,
                Workspace.suffix,
                Workspace.id,
            )
        )
    ).all()
    ws_by_binding: dict[UUID, list[BoundWorkspaceView]] = {bid: [] for bid in binding_ids}
    for link, workspace in ws_rows:
        ws_by_binding[link.channel_binding_id].append(
            BoundWorkspaceView(
                workspace_id=workspace.id,
                workspace_name=workspace.name,
                workspace_suffix=workspace.suffix,
                access_policy=cast(ChannelWorkspaceAccessPolicy, link.access_policy),
                available_in_member_dm=link.available_in_member_dm,
                is_default=link.is_default,
                created_at=link.created_at,
            )
        )

    dev_rows = (
        await db.execute(
            select(ChannelDeviceBinding, Device)
            .join(Device, Device.id == ChannelDeviceBinding.device_id)
            .where(ChannelDeviceBinding.channel_binding_id.in_(binding_ids))
            .order_by(Device.name, Device.id)
        )
    ).all()
    dev_by_binding: dict[UUID, list[BoundDeviceView]] = {bid: [] for bid in binding_ids}
    for dev_link, device in dev_rows:
        dev_by_binding[dev_link.channel_binding_id].append(
            BoundDeviceView(
                device_id=device.id,
                device_name=device.name,
                shared_access=device.shared_access,
                available_in_member_dm=dev_link.available_in_member_dm,
                created_at=dev_link.created_at,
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
