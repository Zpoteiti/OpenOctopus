from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, cast
from uuid import UUID

from sqlalchemy import ColumnElement, and_, delete, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.db.models import (
    ChannelBinding,
    ChannelMembership,
    Device,
    DeviceGrant,
    McpConnection,
    McpConnectionGrant,
    User,
    Workspace,
    WorkspaceGrant,
)
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import AuthError, OpenOctopusError

ResourceRole = Literal["none", "viewer", "editor", "owner"]
GrantRole = Literal["viewer", "editor"]
GrantSubjectKind = Literal["user", "channel"]

_ROLE_RANK: dict[str, int] = {
    "none": 0,
    "viewer": 1,
    "editor": 2,
    "owner": 3,
}


def role_rank(role: ResourceRole) -> int:
    return _ROLE_RANK[role]


def max_role(*roles: ResourceRole) -> ResourceRole:
    if not roles:
        return "none"
    best: ResourceRole = "none"
    best_rank = 0
    for role in roles:
        rank = _ROLE_RANK[role]
        if rank > best_rank:
            best = role
            best_rank = rank
    return best


def is_reader_role(role: ResourceRole) -> bool:
    return role != "none"


def is_writer_role(role: ResourceRole) -> bool:
    return role in {"editor", "owner"}


async def user_channel_binding_ids(
    db: AsyncSession,
    user_id: UUID,
    *,
    include_binding_id: UUID | None = None,
) -> set[UUID]:
    ids = set(
        (
            await db.scalars(
                select(ChannelMembership.channel_binding_id).where(
                    ChannelMembership.user_id == user_id
                )
            )
        ).all()
    )
    if include_binding_id is not None:
        ids.add(include_binding_id)
    return ids


async def resolve_device_role(
    db: AsyncSession,
    *,
    device: Device,
    user_id: UUID,
    current_channel_binding_id: UUID | None = None,
    channel_only: bool = False,
) -> ResourceRole:
    if channel_only:
        if current_channel_binding_id is None:
            return "none"
        channel_role = await db.scalar(
            select(DeviceGrant.role).where(
                DeviceGrant.device_id == device.id,
                DeviceGrant.subject_kind == "channel",
                DeviceGrant.subject_id == current_channel_binding_id,
            )
        )
        if channel_role is None:
            return "none"
        if device.user_id == user_id:
            return "owner"
        direct_role = await db.scalar(
            select(DeviceGrant.role).where(
                DeviceGrant.device_id == device.id,
                DeviceGrant.subject_kind == "user",
                DeviceGrant.subject_id == user_id,
            )
        )
        roles: list[ResourceRole] = [cast(ResourceRole, channel_role)]
        if direct_role is not None:
            roles.append(cast(ResourceRole, direct_role))
        return max_role(*roles)
    if device.user_id == user_id:
        return "owner"
    channel_ids = await user_channel_binding_ids(
        db,
        user_id,
        include_binding_id=current_channel_binding_id,
    )
    predicates = [
        and_(
            DeviceGrant.subject_kind == "user",
            DeviceGrant.subject_id == user_id,
        )
    ]
    if channel_ids:
        predicates.append(
            and_(
                DeviceGrant.subject_kind == "channel",
                DeviceGrant.subject_id.in_(channel_ids),
            )
        )
    roles_all = (
        await db.scalars(
            select(DeviceGrant.role).where(
                DeviceGrant.device_id == device.id,
                or_(*predicates),
            )
        )
    ).all()
    return max_role(*(cast(ResourceRole, role) for role in roles_all))


async def list_accessible_devices(
    db: AsyncSession,
    *,
    user_id: UUID,
    current_channel_binding_id: UUID | None = None,
    channel_only: bool = False,
    for_update: bool = False,
) -> list[tuple[Device, ResourceRole]]:
    if channel_only:
        if current_channel_binding_id is None:
            return []
        channel_rows = (
            await db.execute(
                select(DeviceGrant.device_id, DeviceGrant.role).where(
                    DeviceGrant.subject_kind == "channel",
                    DeviceGrant.subject_id == current_channel_binding_id,
                )
            )
        ).all()
        if not channel_rows:
            return []
        grant_roles: dict[UUID, ResourceRole] = {
            device_id: cast(ResourceRole, raw_role)
            for device_id, raw_role in channel_rows
        }
        direct_rows = (
            await db.execute(
                select(DeviceGrant.device_id, DeviceGrant.role).where(
                    DeviceGrant.subject_kind == "user",
                    DeviceGrant.subject_id == user_id,
                    DeviceGrant.device_id.in_(grant_roles),
                )
            )
        ).all()
        for device_id, raw_role in direct_rows:
            role = cast(ResourceRole, raw_role)
            grant_roles[device_id] = max_role(grant_roles[device_id], role)
        statement = (
            select(Device)
            .where(Device.id.in_(grant_roles))
            .order_by(Device.created_at, Device.id)
        )
        if for_update:
            statement = statement.with_for_update(read=True)
        devices = list((await db.scalars(statement)).all())
        return [
            (
                device,
                "owner" if device.user_id == user_id else grant_roles[device.id],
            )
            for device in devices
        ]

    channel_ids = await user_channel_binding_ids(
        db,
        user_id,
        include_binding_id=current_channel_binding_id,
    )
    predicates = [
        and_(
            DeviceGrant.subject_kind == "user",
            DeviceGrant.subject_id == user_id,
        )
    ]
    if channel_ids:
        predicates.append(
            and_(
                DeviceGrant.subject_kind == "channel",
                DeviceGrant.subject_id.in_(channel_ids),
            )
        )
    grant_rows = (
        await db.execute(
            select(DeviceGrant.device_id, DeviceGrant.role).where(or_(*predicates))
        )
    ).all()
    grant_roles = {}
    for device_id, raw_role in grant_rows:
        role = cast(ResourceRole, raw_role)
        grant_roles[device_id] = max_role(grant_roles.get(device_id, "none"), role)

    where_clause = (
        or_(Device.user_id == user_id, Device.id.in_(grant_roles))
        if grant_roles
        else (Device.user_id == user_id)
    )
    statement = select(Device).where(where_clause).order_by(Device.created_at, Device.id)
    if for_update:
        statement = statement.with_for_update(read=True)
    devices = list((await db.scalars(statement)).all())
    return [
        (
            device,
            "owner" if device.user_id == user_id else grant_roles[device.id],
        )
        for device in devices
    ]


def disambiguate_device_names(
    items: list[tuple[Device, ResourceRole]],
    *,
    user_id: UUID,
) -> dict[UUID, str]:
    """Return caller-unique routing names.

    Owned devices keep their canonical name. A granted device keeps its name
    unless it collides with another visible device, in which case it gets a
    stable ``-<id prefix>`` suffix that still satisfies the device-name grammar.
    """
    owned_names = {device.name for device, _ in items if device.user_id == user_id}
    counts = Counter(device.name for device, _ in items)
    used: set[str] = set(owned_names)
    result: dict[UUID, str] = {}
    for device, _ in items:
        if device.user_id == user_id:
            result[device.id] = device.name
    for device, _ in items:
        if device.user_id == user_id:
            continue
        if device.name not in owned_names and counts[device.name] == 1:
            candidate = device.name
        else:
            hex_id = device.id.hex
            width = 8
            candidate = f"{device.name[: 63 - width]}-{hex_id[:width]}"
            while candidate in used and width < len(hex_id):
                width += 4
                candidate = f"{device.name[: 63 - width]}-{hex_id[:width]}"
        used.add(candidate)
        result[device.id] = candidate
    return result


async def resolve_workspace_role(
    db: AsyncSession,
    *,
    workspace: Workspace,
    user_id: UUID,
    current_channel_binding_id: UUID | None = None,
    channel_only: bool = False,
) -> ResourceRole:
    if channel_only:
        if current_channel_binding_id is None:
            return "none"
        channel_role = await db.scalar(
            select(WorkspaceGrant.role).where(
                WorkspaceGrant.workspace_id == workspace.id,
                WorkspaceGrant.subject_kind == "channel",
                WorkspaceGrant.subject_id == current_channel_binding_id,
            )
        )
        if channel_role is None:
            return "none"
        if workspace.owner_id == user_id:
            return "owner"
        direct_role = await db.scalar(
            select(WorkspaceGrant.role).where(
                WorkspaceGrant.workspace_id == workspace.id,
                WorkspaceGrant.subject_kind == "user",
                WorkspaceGrant.subject_id == user_id,
            )
        )
        roles: list[ResourceRole] = [cast(ResourceRole, channel_role)]
        if direct_role is not None:
            roles.append(cast(ResourceRole, direct_role))
        return max_role(*roles)
    if workspace.owner_id == user_id:
        return "owner"
    channel_ids = await user_channel_binding_ids(
        db,
        user_id,
        include_binding_id=current_channel_binding_id,
    )
    predicates = [
        and_(
            WorkspaceGrant.subject_kind == "user",
            WorkspaceGrant.subject_id == user_id,
        )
    ]
    if channel_ids:
        predicates.append(
            and_(
                WorkspaceGrant.subject_kind == "channel",
                WorkspaceGrant.subject_id.in_(channel_ids),
            )
        )
    roles_all = (
        await db.scalars(
            select(WorkspaceGrant.role).where(
                WorkspaceGrant.workspace_id == workspace.id,
                or_(*predicates),
            )
        )
    ).all()
    return max_role(*(cast(ResourceRole, role) for role in roles_all))


async def list_accessible_workspaces(
    db: AsyncSession,
    *,
    user_id: UUID,
    current_channel_binding_id: UUID | None = None,
    channel_only: bool = False,
    for_update: bool = False,
) -> list[tuple[Workspace, ResourceRole]]:
    if channel_only:
        if current_channel_binding_id is None:
            return []
        channel_rows = (
            await db.execute(
                select(WorkspaceGrant.workspace_id, WorkspaceGrant.role).where(
                    WorkspaceGrant.subject_kind == "channel",
                    WorkspaceGrant.subject_id == current_channel_binding_id,
                )
            )
        ).all()
        if not channel_rows:
            return []
        grant_roles: dict[UUID, ResourceRole] = {
            workspace_id: cast(ResourceRole, raw_role)
            for workspace_id, raw_role in channel_rows
        }
        direct_rows = (
            await db.execute(
                select(WorkspaceGrant.workspace_id, WorkspaceGrant.role).where(
                    WorkspaceGrant.subject_kind == "user",
                    WorkspaceGrant.subject_id == user_id,
                    WorkspaceGrant.workspace_id.in_(grant_roles),
                )
            )
        ).all()
        for workspace_id, raw_role in direct_rows:
            role = cast(ResourceRole, raw_role)
            grant_roles[workspace_id] = max_role(grant_roles[workspace_id], role)
        statement = (
            select(Workspace)
            .where(Workspace.id.in_(grant_roles))
            .order_by(Workspace.created_at, Workspace.id)
        )
        if for_update:
            statement = statement.with_for_update(read=True)
        workspaces = list((await db.scalars(statement)).all())
        return [
            (
                workspace,
                "owner" if workspace.owner_id == user_id else grant_roles[workspace.id],
            )
            for workspace in workspaces
        ]

    channel_ids = await user_channel_binding_ids(
        db,
        user_id,
        include_binding_id=current_channel_binding_id,
    )
    predicates = [
        and_(
            WorkspaceGrant.subject_kind == "user",
            WorkspaceGrant.subject_id == user_id,
        )
    ]
    if channel_ids:
        predicates.append(
            and_(
                WorkspaceGrant.subject_kind == "channel",
                WorkspaceGrant.subject_id.in_(channel_ids),
            )
        )
    grant_rows = (
        await db.execute(
            select(WorkspaceGrant.workspace_id, WorkspaceGrant.role).where(or_(*predicates))
        )
    ).all()
    grant_roles = {}
    for workspace_id, raw_role in grant_rows:
        role = cast(ResourceRole, raw_role)
        grant_roles[workspace_id] = max_role(grant_roles.get(workspace_id, "none"), role)

    where_clause = (
        or_(Workspace.owner_id == user_id, Workspace.id.in_(grant_roles))
        if grant_roles
        else (Workspace.owner_id == user_id)
    )
    statement = (
        select(Workspace)
        .where(where_clause)
        .order_by(Workspace.created_at, Workspace.id)
    )
    if for_update:
        statement = statement.with_for_update(read=True)
    workspaces = list((await db.scalars(statement)).all())
    return [
        (
            workspace,
            "owner" if workspace.owner_id == user_id else grant_roles[workspace.id],
        )
        for workspace in workspaces
    ]


async def can_use_shared_mcp_connection(
    db: AsyncSession,
    *,
    connection_id: UUID,
    user_id: UUID,
    is_admin: bool,
    current_channel_binding_id: UUID | None = None,
    channel_only: bool = False,
) -> bool:
    if channel_only:
        if current_channel_binding_id is None:
            return False
        row_id = await db.scalar(
            select(McpConnectionGrant.connection_id)
            .where(
                McpConnectionGrant.connection_id == connection_id,
                McpConnectionGrant.subject_kind == "channel",
                McpConnectionGrant.subject_id == current_channel_binding_id,
            )
            .limit(1)
        )
        return row_id is not None
    if is_admin:
        return True
    channel_ids = await user_channel_binding_ids(
        db,
        user_id,
        include_binding_id=current_channel_binding_id,
    )
    predicates = [
        and_(
            McpConnectionGrant.subject_kind == "user",
            McpConnectionGrant.subject_id == user_id,
        )
    ]
    if channel_ids:
        predicates.append(
            and_(
                McpConnectionGrant.subject_kind == "channel",
                McpConnectionGrant.subject_id.in_(channel_ids),
            )
        )
    row_id = await db.scalar(
        select(McpConnectionGrant.connection_id)
        .where(
            McpConnectionGrant.connection_id == connection_id,
            or_(*predicates),
        )
        .limit(1)
    )
    return row_id is not None


async def list_visible_shared_mcp_connection_ids(
    db: AsyncSession,
    *,
    user_id: UUID,
    is_admin: bool,
    current_channel_binding_id: UUID | None = None,
) -> set[UUID] | None:
    if is_admin:
        return None
    channel_ids = await user_channel_binding_ids(
        db,
        user_id,
        include_binding_id=current_channel_binding_id,
    )
    predicates = [
        and_(
            McpConnectionGrant.subject_kind == "user",
            McpConnectionGrant.subject_id == user_id,
        )
    ]
    if channel_ids:
        predicates.append(
            and_(
                McpConnectionGrant.subject_kind == "channel",
                McpConnectionGrant.subject_id.in_(channel_ids),
            )
        )
    ids = (
        await db.scalars(
            select(McpConnectionGrant.connection_id)
            .join(McpConnection, McpConnection.id == McpConnectionGrant.connection_id)
            .where(McpConnection.device_id.is_(None), or_(*predicates))
        )
    ).all()
    return set(ids)



# ---------------------------------------------------------------------------
# SQL predicates (single-statement access checks)
# ---------------------------------------------------------------------------


def _member_channel_ids(user_id: UUID):  # type: ignore[no-untyped-def]
    return select(ChannelMembership.channel_binding_id).where(
        ChannelMembership.user_id == user_id
    )


def _grant_roles(min_role: GrantRole) -> tuple[str, ...]:
    return ("viewer", "editor") if min_role == "viewer" else ("editor",)


def device_access_predicate(
    user_id: UUID,
    *,
    min_role: GrantRole = "viewer",
) -> ColumnElement[bool]:
    """Device rows the user may use at ``min_role`` or above (owner always)."""

    grant_exists = exists().where(
        DeviceGrant.device_id == Device.id,
        DeviceGrant.role.in_(_grant_roles(min_role)),
        or_(
            and_(DeviceGrant.subject_kind == "user", DeviceGrant.subject_id == user_id),
            and_(
                DeviceGrant.subject_kind == "channel",
                DeviceGrant.subject_id.in_(_member_channel_ids(user_id)),
            ),
        ),
    )
    return or_(Device.user_id == user_id, grant_exists)


def workspace_access_predicate(
    user_id: UUID,
    *,
    min_role: GrantRole = "viewer",
) -> ColumnElement[bool]:
    grant_exists = exists().where(
        WorkspaceGrant.workspace_id == Workspace.id,
        WorkspaceGrant.role.in_(_grant_roles(min_role)),
        or_(
            and_(WorkspaceGrant.subject_kind == "user", WorkspaceGrant.subject_id == user_id),
            and_(
                WorkspaceGrant.subject_kind == "channel",
                WorkspaceGrant.subject_id.in_(_member_channel_ids(user_id)),
            ),
        ),
    )
    return or_(Workspace.owner_id == user_id, grant_exists)


# ---------------------------------------------------------------------------
# Grant management shared by Devices and Workspaces
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class GrantView:
    subject_kind: GrantSubjectKind
    subject_id: UUID
    role: GrantRole
    granted_by: UUID | None
    created_at: datetime
    subject_label: str | None = None


GrantModel = type[DeviceGrant] | type[WorkspaceGrant]


def _grant_resource_column(model: GrantModel):  # type: ignore[no-untyped-def]
    return model.device_id if model is DeviceGrant else model.workspace_id  # type: ignore[union-attr]


async def _subject_labels(
    db: AsyncSession,
    rows: list[tuple[str, UUID]],
) -> dict[tuple[str, UUID], str | None]:
    user_ids = [subject_id for kind, subject_id in rows if kind == "user"]
    channel_ids = [subject_id for kind, subject_id in rows if kind == "channel"]
    labels: dict[tuple[str, UUID], str | None] = {}
    if user_ids:
        for uid, name in (
            await db.execute(select(User.id, User.name).where(User.id.in_(user_ids)))
        ).all():
            labels[("user", uid)] = name
    if channel_ids:
        for cid, platform, chat_id, display_name in (
            await db.execute(
                select(
                    ChannelBinding.id,
                    ChannelBinding.platform,
                    ChannelBinding.chat_id,
                    ChannelBinding.display_name,
                ).where(ChannelBinding.id.in_(channel_ids))
            )
        ).all():
            labels[("channel", cid)] = display_name or f"{platform}:{chat_id}"
    return labels


async def list_grants(
    db: AsyncSession,
    model: GrantModel,
    *,
    resource_id: UUID,
) -> list[GrantView]:
    table: Any = model
    column = _grant_resource_column(model)
    rows: list[Any] = list(
        (
            await db.scalars(
                select(table).where(column == resource_id).order_by(table.created_at)
            )
        ).all()
    )
    labels = await _subject_labels(db, [(row.subject_kind, row.subject_id) for row in rows])
    return [
        GrantView(
            subject_kind=cast(GrantSubjectKind, row.subject_kind),
            subject_id=row.subject_id,
            role=cast(GrantRole, row.role),
            granted_by=row.granted_by,
            created_at=row.created_at,
            subject_label=labels.get((row.subject_kind, row.subject_id)),
        )
        for row in rows
    ]


async def _assert_subject_exists(
    db: AsyncSession,
    *,
    subject_kind: GrantSubjectKind,
    subject_id: UUID,
) -> None:
    if subject_kind == "user":
        if await db.get(User, subject_id) is None:
            raise AuthError(ErrorCode.USER_NOT_FOUND, "User not found")
        return
    if subject_kind == "channel":
        if await db.get(ChannelBinding, subject_id) is None:
            raise OpenOctopusError(
                ErrorCode.CHANNEL_BINDING_NOT_FOUND,
                "Channel binding not found",
            )
        return
    raise OpenOctopusError(ErrorCode.INVALID_REQUEST, "Grant subject kind is invalid")


async def upsert_grant(
    db: AsyncSession,
    model: GrantModel,
    *,
    resource_id: UUID,
    owner_id: UUID,
    subject_kind: GrantSubjectKind,
    subject_id: UUID,
    role: GrantRole,
    granted_by: UUID,
) -> GrantView:
    if role not in {"viewer", "editor"}:
        raise OpenOctopusError(ErrorCode.INVALID_REQUEST, "Grant role is invalid")
    if subject_kind == "user" and subject_id == owner_id:
        raise OpenOctopusError(
            ErrorCode.INVALID_REQUEST,
            "The owner already has full access",
        )
    await _assert_subject_exists(db, subject_kind=subject_kind, subject_id=subject_id)
    table: Any = model
    column = _grant_resource_column(model)
    existing: Any = await db.scalar(
        select(table).where(
            column == resource_id,
            table.subject_kind == subject_kind,
            table.subject_id == subject_id,
        )
    )
    if existing is None:
        kwargs: dict[str, object] = {
            "subject_kind": subject_kind,
            "subject_id": subject_id,
            "role": role,
            "granted_by": granted_by,
            "created_at": datetime.now(UTC),
        }
        kwargs["device_id" if model is DeviceGrant else "workspace_id"] = resource_id
        existing = table(**kwargs)
        db.add(existing)
    else:
        existing.role = role
        existing.granted_by = granted_by
    await db.flush()
    labels = await _subject_labels(db, [(subject_kind, subject_id)])
    view = GrantView(
        subject_kind=subject_kind,
        subject_id=subject_id,
        role=role,
        granted_by=existing.granted_by,
        created_at=existing.created_at,
        subject_label=labels.get((subject_kind, subject_id)),
    )
    await db.commit()
    return view


async def delete_grant(
    db: AsyncSession,
    model: GrantModel,
    *,
    resource_id: UUID,
    subject_kind: GrantSubjectKind,
    subject_id: UUID,
) -> bool:
    column = _grant_resource_column(model)
    result = await db.execute(
        delete(model).where(
            column == resource_id,
            model.subject_kind == subject_kind,
            model.subject_id == subject_id,
        )
    )
    await db.commit()
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def direct_user_editor(
    db: AsyncSession,
    model: GrantModel,
    *,
    resource_id: UUID,
    user_id: UUID,
) -> bool:
    column = _grant_resource_column(model)
    found = await db.scalar(
        select(model.subject_id).where(
            column == resource_id,
            model.subject_kind == "user",
            model.subject_id == user_id,
            model.role == "editor",
        )
    )
    return found is not None


async def swap_owner_grants(
    db: AsyncSession,
    model: GrantModel,
    *,
    resource_id: UUID,
    old_owner_id: UUID,
    new_owner_id: UUID,
    granted_by: UUID,
) -> None:
    """Remove the new owner's grant and demote the previous owner to editor."""

    column = _grant_resource_column(model)
    await db.execute(
        delete(model).where(
            column == resource_id,
            model.subject_kind == "user",
            model.subject_id.in_([new_owner_id, old_owner_id]),
        )
    )
    kwargs: dict[str, object] = {
        "subject_kind": "user",
        "subject_id": old_owner_id,
        "role": "editor",
        "granted_by": granted_by,
        "created_at": datetime.now(UTC),
    }
    kwargs["device_id" if model is DeviceGrant else "workspace_id"] = resource_id
    db.add(model(**kwargs))
