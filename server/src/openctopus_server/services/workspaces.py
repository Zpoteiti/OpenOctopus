from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, cast
from uuid import UUID, uuid4

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.db.advisory import lock_shared_quota_read, lock_workspace_refs
from openctopus_server.db.models import SystemConfig, User, Workspace, WorkspaceGrant
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import WorkspaceError
from openctopus_server.identifiers import validate_display_identifier_name
from openctopus_server.services import acl
from openctopus_server.services.workspace_deletions import (
    WorkspaceLifecycle,
    reactivate_if_deletion_rolled_back,
    retire_workspace_targets,
    try_finalize_workspace_deletions,
)
from openctopus_server.workspace.fs import WorkspaceTarget

_SHARED_QUOTA_DEFAULT = 500 * 1024 * 1024
WorkspaceRole = Literal["owner", "editor", "viewer"]


@dataclass(frozen=True)
class MemberSnapshot:
    user_id: UUID
    email: str
    name: str
    role: WorkspaceRole = "editor"


@dataclass(frozen=True)
class WorkspaceSnapshot:
    id: UUID
    name: str
    kind: str
    quota_bytes: int
    target: WorkspaceTarget
    suffix: str | None = None
    owner_id: UUID | None = None
    owner_name: str | None = None
    role: WorkspaceRole = "owner"
    members: tuple[MemberSnapshot, ...] | None = None

    @property
    def can_manage(self) -> bool:
        return self.role == "owner"

    @property
    def ref(self) -> str | None:
        if self.suffix is None:
            return None
        return f"{self.name}@{self.suffix}"


async def list_authorized(
    db: AsyncSession,
    *,
    user_id: UUID,
    limit: int,
    offset: int,
) -> tuple[list[WorkspaceSnapshot], int | None]:
    user = await db.scalar(select(User).where(User.id == user_id))
    if user is None:
        raise _not_found()
    quota_bytes = await _config_int(db, "quota_bytes", _SHARED_QUOTA_DEFAULT)
    personal = WorkspaceSnapshot(
        id=user.id,
        name=user.name,
        kind="personal",
        quota_bytes=quota_bytes,
        target=WorkspaceTarget.personal(user.id),
        owner_id=user.id,
        owner_name=user.name,
        role="owner",
    )

    accessible = await acl.list_accessible_workspaces(db, user_id=user_id)
    accessible.sort(key=lambda pair: (pair[0].created_at, pair[0].id))
    owner_names = await _owner_names(db, [ws.owner_id for ws, _ in accessible])
    shared_items = [
        _snapshot(
            ws,
            members=None,
            role=role,
            owner_name=owner_names.get(ws.owner_id),
        )
        for ws, role in accessible
        if role != "none"
    ]
    combined = [personal, *shared_items]
    page = combined[offset : offset + limit]
    has_more = len(combined) > offset + limit
    return page, offset + limit if has_more else None


async def create_shared(
    db: AsyncSession,
    *,
    user_id: UUID,
    name: str,
    quota_bytes: int,
) -> WorkspaceSnapshot:
    normalized_name = _validate_name(name)
    await lock_shared_quota_read(db)
    await _validate_shared_quota(db, quota_bytes)
    creator = await _locked_user(db, user_id=user_id)
    if creator is None:
        raise _not_found()
    await lock_workspace_refs(db, [user_id])

    workspace_id = uuid4()
    suffix = await _available_suffix(db, workspace_id=workspace_id, user_ids=[user_id])
    workspace = Workspace(
        id=workspace_id,
        name=normalized_name,
        suffix=suffix,
        quota_bytes=quota_bytes,
        owner_id=user_id,
    )
    db.add(workspace)
    await db.flush()
    snapshot = _snapshot(
        workspace,
        members=(
            MemberSnapshot(
                user_id=creator.id,
                email=creator.email,
                name=creator.name,
                role="owner",
            ),
        ),
        role="owner",
        owner_name=creator.name,
    )
    await db.commit()
    return snapshot


async def get_authorized(
    db: AsyncSession,
    *,
    user_id: UUID,
    workspace_ref: str,
    for_update: bool = False,
    include_members: bool = True,
) -> WorkspaceSnapshot:
    name, suffix = _parse_ref(workspace_ref)
    statement = select(Workspace).where(
        Workspace.name == name,
        Workspace.suffix == suffix,
    )
    if for_update:
        statement = statement.with_for_update()
    workspace = (await db.execute(statement)).scalar_one_or_none()
    if workspace is None:
        raise _not_found()
    role = await acl.resolve_workspace_role(db, workspace=workspace, user_id=user_id)
    if role == "none":
        raise _not_found()
    owner_names = await _owner_names(db, [workspace.owner_id])
    members = None
    if include_members:
        by_workspace = await _members_by_workspace(db, [workspace])
        members = by_workspace.get(workspace.id, ())
    return _snapshot(
        workspace,
        members=members,
        role=role,
        owner_name=owner_names.get(workspace.owner_id),
    )


async def patch_shared(
    db: AsyncSession,
    *,
    user_id: UUID,
    workspace_ref: str,
    name: str | None,
    quota_bytes: int | None,
) -> WorkspaceSnapshot:
    if name is None and quota_bytes is None:
        raise _invalid("Workspace patch must change name or quota_bytes")
    normalized_name = _validate_name(name) if name is not None else None
    if quota_bytes is not None:
        await lock_shared_quota_read(db)
        await _validate_shared_quota(db, quota_bytes)
    snapshot = await get_authorized(
        db,
        user_id=user_id,
        workspace_ref=workspace_ref,
        for_update=True,
    )
    if snapshot.role != "owner":
        raise _permission_denied("Only the workspace owner can update settings")
    workspace = await db.get(Workspace, snapshot.id)
    assert workspace is not None
    if normalized_name is not None:
        workspace.name = normalized_name
    if quota_bytes is not None:
        workspace.quota_bytes = quota_bytes
    await db.flush()
    assert snapshot.members is not None
    updated = _snapshot(
        workspace,
        members=snapshot.members,
        role="owner",
        owner_name=snapshot.owner_name,
    )
    await db.commit()
    return updated


async def delete_shared(
    db: AsyncSession,
    *,
    user_id: UUID,
    workspace_ref: str,
    workspace_fs: WorkspaceLifecycle,
) -> None:
    snapshot = await get_authorized(
        db,
        user_id=user_id,
        workspace_ref=workspace_ref,
        for_update=True,
        include_members=False,
    )
    if snapshot.role != "owner":
        raise _permission_denied("Only the workspace owner can delete the workspace")
    workspace = await db.get(Workspace, snapshot.id)
    if workspace is None:
        return
    await _retire_and_delete_workspace(db, workspace=workspace, workspace_fs=workspace_fs)


async def _retire_and_delete_workspace(
    db: AsyncSession,
    *,
    workspace: Workspace,
    workspace_fs: WorkspaceLifecycle,
) -> None:
    target = WorkspaceTarget.shared(workspace.id)
    retired_targets: list[WorkspaceTarget] = []
    try:
        retired_targets = await retire_workspace_targets(db, [target], workspace_fs)
        await db.delete(workspace)
    except BaseException:
        for retired_target in retired_targets:
            await workspace_fs.reactivate_workspace(retired_target)
        await db.rollback()
        raise
    try:
        await db.commit()
    except BaseException:
        await db.rollback()
        await reactivate_if_deletion_rolled_back(db, retired_targets, workspace_fs)
        raise
    await try_finalize_workspace_deletions(db, retired_targets, workspace_fs)


async def list_members(
    db: AsyncSession,
    *,
    user_id: UUID,
    workspace_ref: str,
    limit: int,
    offset: int,
) -> tuple[list[MemberSnapshot], int | None]:
    snapshot = await get_authorized(
        db,
        user_id=user_id,
        workspace_ref=workspace_ref,
        include_members=False,
    )
    workspace = await db.get(Workspace, snapshot.id)
    assert workspace is not None
    by_workspace = await _members_by_workspace(db, [workspace])
    all_members = list(by_workspace.get(workspace.id, ()))
    page = all_members[offset : offset + limit]
    has_more = len(all_members) > offset + limit
    return page, offset + limit if has_more else None


async def add_member(
    db: AsyncSession,
    *,
    user_id: UUID,
    workspace_ref: str,
    member_user_id: UUID | None,
    email: str | None,
    role: acl.GrantRole = "editor",
) -> MemberSnapshot:
    if (member_user_id is None) == (email is None):
        raise _invalid("Exactly one of user_id or email is required")
    if role not in {"editor", "viewer"}:
        raise _invalid("Workspace member role is invalid")
    member = await _locked_user(db, user_id=member_user_id, email=email)
    snapshot = await get_authorized(
        db,
        user_id=user_id,
        workspace_ref=workspace_ref,
        for_update=True,
        include_members=False,
    )
    if snapshot.role != "owner":
        raise _permission_denied("Only the workspace owner can add members")
    if member is None:
        raise WorkspaceError(ErrorCode.USER_NOT_FOUND, "User not found")
    if member.id == snapshot.owner_id:
        await db.commit()
        return MemberSnapshot(
            user_id=member.id,
            email=member.email,
            name=member.name,
            role="owner",
        )

    await lock_workspace_refs(db, [member.id])
    workspace = await db.get(Workspace, snapshot.id)
    assert workspace is not None
    existing = await db.scalar(
        select(WorkspaceGrant).where(
            WorkspaceGrant.workspace_id == workspace.id,
            WorkspaceGrant.subject_kind == "user",
            WorkspaceGrant.subject_id == member.id,
        )
    )
    if existing is not None:
        if existing.role != role:
            existing.role = role
            existing.granted_by = user_id
        await db.commit()
        return MemberSnapshot(
            user_id=member.id,
            email=member.email,
            name=member.name,
            role=role,
        )
    await _assert_no_suffix_collision(db, workspace=workspace, target_user_id=member.id)
    db.add(
        WorkspaceGrant(
            workspace_id=workspace.id,
            subject_kind="user",
            subject_id=member.id,
            role=role,
            granted_by=user_id,
        )
    )
    await db.commit()
    return MemberSnapshot(
        user_id=member.id,
        email=member.email,
        name=member.name,
        role=role,
    )


async def remove_authorized_member(
    db: AsyncSession,
    *,
    user_id: UUID,
    workspace_ref: str,
    member_user_id: UUID,
    workspace_fs: WorkspaceLifecycle,
) -> None:
    del workspace_fs
    snapshot = await get_authorized(
        db,
        user_id=user_id,
        workspace_ref=workspace_ref,
        for_update=True,
        include_members=False,
    )
    if snapshot.role != "owner" and member_user_id != user_id:
        raise _permission_denied("Only the workspace owner can remove other members")
    if member_user_id == snapshot.owner_id:
        raise _invalid(
            "The workspace owner cannot be removed; delete or transfer ownership instead"
        )
    await db.execute(
        delete(WorkspaceGrant).where(
            WorkspaceGrant.workspace_id == snapshot.id,
            WorkspaceGrant.subject_kind == "user",
            WorkspaceGrant.subject_id == member_user_id,
        )
    )
    await db.commit()


async def list_workspace_grants(
    db: AsyncSession,
    *,
    user_id: UUID,
    workspace_ref: str,
) -> list[acl.GrantView]:
    snapshot = await get_authorized(
        db,
        user_id=user_id,
        workspace_ref=workspace_ref,
        include_members=False,
    )
    if snapshot.role != "owner":
        raise _permission_denied("Only the workspace owner can view grants")
    return await acl.list_grants(db, WorkspaceGrant, resource_id=snapshot.id)


async def upsert_workspace_grant(
    db: AsyncSession,
    *,
    user_id: UUID,
    workspace_ref: str,
    subject_kind: acl.GrantSubjectKind,
    subject_id: UUID,
    role: acl.GrantRole,
) -> acl.GrantView:
    snapshot = await get_authorized(
        db,
        user_id=user_id,
        workspace_ref=workspace_ref,
        for_update=True,
        include_members=False,
    )
    if snapshot.role != "owner":
        raise _permission_denied("Only the workspace owner can manage grants")
    workspace = await db.get(Workspace, snapshot.id)
    assert workspace is not None
    if subject_kind == "user":
        await lock_workspace_refs(db, [subject_id])
        await _assert_no_suffix_collision(db, workspace=workspace, target_user_id=subject_id)
    return await acl.upsert_grant(
        db,
        WorkspaceGrant,
        resource_id=workspace.id,
        owner_id=workspace.owner_id,
        subject_kind=subject_kind,
        subject_id=subject_id,
        role=role,
        granted_by=user_id,
    )


async def delete_workspace_grant(
    db: AsyncSession,
    *,
    user_id: UUID,
    workspace_ref: str,
    subject_kind: acl.GrantSubjectKind,
    subject_id: UUID,
) -> None:
    snapshot = await get_authorized(
        db,
        user_id=user_id,
        workspace_ref=workspace_ref,
        for_update=True,
        include_members=False,
    )
    if snapshot.role != "owner":
        raise _permission_denied("Only the workspace owner can manage grants")
    removed = await acl.delete_grant(
        db,
        WorkspaceGrant,
        resource_id=snapshot.id,
        subject_kind=subject_kind,
        subject_id=subject_id,
    )
    if not removed:
        raise _not_found()


async def transfer_owner(
    db: AsyncSession,
    *,
    user_id: UUID,
    workspace_ref: str,
    new_owner_id: UUID,
) -> WorkspaceSnapshot:
    snapshot = await get_authorized(
        db,
        user_id=user_id,
        workspace_ref=workspace_ref,
        for_update=True,
        include_members=False,
    )
    if snapshot.role != "owner":
        raise _permission_denied("Only the workspace owner can transfer ownership")
    if not await acl.direct_user_editor(
        db,
        WorkspaceGrant,
        resource_id=snapshot.id,
        user_id=new_owner_id,
    ):
        raise _invalid("Ownership can only be transferred to a direct user editor")
    workspace = await db.get(Workspace, snapshot.id)
    assert workspace is not None
    old_owner_id = workspace.owner_id
    await lock_workspace_refs(db, [old_owner_id, new_owner_id])
    await _assert_no_suffix_collision(db, workspace=workspace, target_user_id=new_owner_id)
    await acl.swap_owner_grants(
        db,
        WorkspaceGrant,
        resource_id=workspace.id,
        old_owner_id=old_owner_id,
        new_owner_id=new_owner_id,
        granted_by=new_owner_id,
    )
    workspace.owner_id = new_owner_id
    await db.flush()
    owner_names = await _owner_names(db, [new_owner_id])
    by_workspace = await _members_by_workspace(db, [workspace])
    updated = _snapshot(
        workspace,
        members=by_workspace.get(workspace.id, ()),
        role="editor",
        owner_name=owner_names.get(new_owner_id),
    )
    await db.commit()
    return updated


async def _assert_no_suffix_collision(
    db: AsyncSession,
    *,
    workspace: Workspace,
    target_user_id: UUID,
) -> None:
    collision = await db.scalar(
        select(Workspace.id)
        .where(
            acl.workspace_access_predicate(target_user_id),
            Workspace.id != workspace.id,
            Workspace.suffix == workspace.suffix,
        )
        .limit(1)
    )
    if collision is not None:
        raise WorkspaceError(
            ErrorCode.WORKSPACE_REF_CONFLICT,
            "Adding this member would create a workspace reference collision",
        )


async def _owner_names(db: AsyncSession, owner_ids: list[UUID]) -> dict[UUID, str]:
    unique_ids = set(owner_ids)
    if not unique_ids:
        return {}
    rows = (
        await db.execute(select(User.id, User.name).where(User.id.in_(unique_ids)))
    ).all()
    return {row_id: row_name for row_id, row_name in rows}


async def _members_by_workspace(
    db: AsyncSession,
    workspaces: list[Workspace],
) -> dict[UUID, tuple[MemberSnapshot, ...]]:
    if not workspaces:
        return {}
    workspace_ids = [ws.id for ws in workspaces]
    owner_ids = {ws.owner_id for ws in workspaces}
    owners = {
        row.id: MemberSnapshot(
            user_id=row.id,
            email=row.email,
            name=row.name,
            role="owner",
        )
        for row in (await db.scalars(select(User).where(User.id.in_(owner_ids)))).all()
    }
    rows = (
        await db.execute(
            select(
                WorkspaceGrant.workspace_id,
                User.id,
                User.email,
                User.name,
                WorkspaceGrant.role,
            )
            .join(User, User.id == WorkspaceGrant.subject_id)
            .where(
                WorkspaceGrant.workspace_id.in_(workspace_ids),
                WorkspaceGrant.subject_kind == "user",
            )
            .order_by(WorkspaceGrant.created_at, User.id)
        )
    ).all()
    grouped: dict[UUID, list[MemberSnapshot]] = {}
    for ws in workspaces:
        owner = owners.get(ws.owner_id)
        grouped[ws.id] = [owner] if owner is not None else []
    for workspace_id, uid, email, name, role in rows:
        if any(member.user_id == uid for member in grouped[workspace_id]):
            continue
        grouped[workspace_id].append(
            MemberSnapshot(
                user_id=uid,
                email=email,
                name=name,
                role=cast(WorkspaceRole, role),
            )
        )
    return {workspace_id: tuple(items) for workspace_id, items in grouped.items()}


def _snapshot(
    workspace: Workspace,
    *,
    members: tuple[MemberSnapshot, ...] | None,
    role: WorkspaceRole,
    owner_name: str | None,
) -> WorkspaceSnapshot:
    return WorkspaceSnapshot(
        id=workspace.id,
        name=workspace.name,
        kind="shared",
        quota_bytes=workspace.quota_bytes,
        target=WorkspaceTarget.shared(workspace.id),
        suffix=workspace.suffix,
        owner_id=workspace.owner_id,
        owner_name=owner_name,
        role=role,
        members=members,
    )


async def _available_suffix(
    db: AsyncSession,
    *,
    workspace_id: UUID,
    user_ids: list[UUID],
) -> str:
    suffixes: set[str] = set()
    for uid in set(user_ids):
        rows = (
            await db.scalars(
                select(Workspace.suffix).where(acl.workspace_access_predicate(uid))
            )
        ).all()
        suffixes.update(rows)
    full = workspace_id.hex
    for length in range(8, len(full) + 1):
        candidate = full[:length]
        if candidate not in suffixes:
            return candidate
    raise RuntimeError("UUID suffix collision")


async def _validate_shared_quota(db: AsyncSession, quota_bytes: int) -> None:
    ceiling = await _config_int(
        db,
        "shared_workspace_quota_bytes",
        _SHARED_QUOTA_DEFAULT,
    )
    if quota_bytes > ceiling:
        raise _invalid("Shared workspace quota exceeds the configured ceiling")


async def _config_int(db: AsyncSession, key: str, default: int) -> int:
    value = await db.scalar(select(SystemConfig.value).where(SystemConfig.key == key))
    return default if value is None else int(value)


async def _locked_user(
    db: AsyncSession,
    *,
    user_id: UUID | None = None,
    email: str | None = None,
) -> User | None:
    statement = select(User).with_for_update(read=True)
    if user_id is not None:
        statement = statement.where(User.id == user_id)
    else:
        statement = statement.where(User.email == email)
    return (await db.execute(statement)).scalar_one_or_none()


def _parse_ref(workspace_ref: str) -> tuple[str, str]:
    name, separator, suffix = workspace_ref.rpartition("@")
    if (
        not separator
        or not name
        or len(suffix) < 8
        or any(ch not in "0123456789abcdef" for ch in suffix)
    ):
        raise _not_found()
    return name, suffix


def _validate_name(name: str) -> str:
    try:
        return validate_display_identifier_name(name)
    except ValueError as exc:
        raise _invalid("Workspace name is invalid") from exc


def _invalid(message: str) -> WorkspaceError:
    return WorkspaceError(ErrorCode.WORKSPACE_INVALID_REQUEST, message)


def _permission_denied(message: str) -> WorkspaceError:
    return WorkspaceError(ErrorCode.WORKSPACE_PERMISSION_DENIED, message)


def _not_found() -> WorkspaceError:
    return WorkspaceError(ErrorCode.WORKSPACE_NOT_FOUND, "Workspace not found")
