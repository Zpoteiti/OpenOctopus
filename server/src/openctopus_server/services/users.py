import asyncio
import hmac
import uuid
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.async_utils import await_future_cancellation_safe
from openctopus_server.auth.password import hash_password
from openctopus_server.automations.schedule import (
    InvalidTimezoneError,
    validate_timezone_name,
)
from openctopus_server.config import get_settings
from openctopus_server.db.advisory import lock_uuid_identity
from openctopus_server.db.models import (
    CronJob,
    Device,
    DeviceGrant,
    McpConnectionGrant,
    Session,
    User,
    Workspace,
    WorkspaceGrant,
)
from openctopus_server.devices.registry import DeviceRegistry
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import AuthError, OpenOctopusError
from openctopus_server.services.workspace_deletions import (
    WorkspaceLifecycle,
    reactivate_if_deletion_rolled_back,
    retire_workspace_targets,
    try_finalize_workspace_deletions,
)
from openctopus_server.workspace.fs import WorkspaceTarget

if TYPE_CHECKING:
    from openctopus_server.chat.runner import ChatRuntime


async def create_user(
    db: AsyncSession,
    email: str,
    password: str,
    name: str,
    *,
    admin_token: str | None = None,
) -> User:
    existing = await db.execute(select(User).where(User.email == email))
    if existing.scalar_one_or_none() is not None:
        raise AuthError(ErrorCode.AUTH_EMAIL_TAKEN, "Email already in use")

    is_admin = False
    if admin_token is not None:
        settings = get_settings()
        is_admin = hmac.compare_digest(admin_token, settings.admin_token)

    user_id = uuid.uuid4()
    await lock_uuid_identity(db, user_id)
    collision = await db.scalar(
        select(Session.id)
        .where(Session.id == user_id)
        .union_all(select(CronJob.id).where(CronJob.id == user_id))
        .limit(1)
    )
    if collision is not None:
        raise RuntimeError("Generated user identity is already reserved")

    user = User(
        id=user_id,
        email=email,
        password_hash=hash_password(password),
        name=name,
        is_admin=is_admin,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def get_user_by_id(db: AsyncSession, user_id: UUID) -> User | None:
    result = await db.execute(select(User).where(User.id == user_id))
    return result.scalar_one_or_none()


async def get_user_by_email(db: AsyncSession, email: str) -> User | None:
    result = await db.execute(select(User).where(User.email == email))
    return result.scalar_one_or_none()


async def list_users(db: AsyncSession, limit: int, offset: int) -> list[User]:
    result = await db.execute(
        select(User).order_by(User.created_at, User.id).limit(limit).offset(offset)
    )
    return list(result.scalars().all())


async def update_user(
    db: AsyncSession,
    user: User,
    *,
    name: str | None = None,
    email: str | None = None,
    password: str | None = None,
    timezone: str | None = None,
) -> User:
    if timezone is not None:
        try:
            timezone = validate_timezone_name(timezone)
        except InvalidTimezoneError as exc:
            raise OpenOctopusError(
                ErrorCode.TIMEZONE_INVALID,
                "Timezone must be a valid IANA name",
            ) from exc
    if email is not None and email != user.email:
        existing = await db.execute(select(User).where(User.email == email))
        if existing.scalar_one_or_none() is not None:
            raise AuthError(ErrorCode.AUTH_EMAIL_TAKEN, "Email already in use")
        user.email = email
    if name is not None:
        user.name = name
    if password is not None:
        user.password_hash = hash_password(password)
    if timezone is not None:
        user.timezone = timezone
    await db.commit()
    await db.refresh(user)
    return user


async def delete_user(
    db: AsyncSession,
    user: User,
    *,
    workspace_fs: WorkspaceLifecycle,
    device_registry: DeviceRegistry,
    runtime: "ChatRuntime | None" = None,
) -> None:
    if user.is_admin:
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended('openoctopus:admin_deletion', 0))")
        )
        await assert_not_last_admin(db, user)

    locked_user = await db.scalar(select(User).where(User.id == user.id).with_for_update())
    if locked_user is None:
        return
    user = locked_user

    session_ids = tuple(
        (await db.scalars(select(Session.id).where(Session.user_id == user.id))).all()
    )

    owned_devices = list(
        (
            await db.scalars(
                select(Device)
                .where(Device.user_id == user.id)
                .order_by(Device.id)
                .with_for_update()
            )
        ).all()
    )
    disconnect_device_ids: list[UUID] = []
    for owned_device in owned_devices:
        successor_grant = await db.scalar(
            select(DeviceGrant)
            .where(
                DeviceGrant.device_id == owned_device.id,
                DeviceGrant.subject_kind == "user",
                DeviceGrant.subject_id != user.id,
                DeviceGrant.role == "editor",
            )
            .order_by(DeviceGrant.created_at, DeviceGrant.subject_id)
            .limit(1)
        )
        if successor_grant is not None:
            new_owner_id = successor_grant.subject_id
            conflict = await db.scalar(
                select(Device.id).where(
                    Device.user_id == new_owner_id,
                    Device.name == owned_device.name,
                )
            )
            if conflict is not None:
                owned_device.name = f"{owned_device.name[:54]}-{str(owned_device.id)[:8]}"
            owned_device.user_id = new_owner_id
            await db.delete(successor_grant)
        else:
            disconnect_device_ids.append(owned_device.id)
    device_ids = tuple(disconnect_device_ids)

    owned_workspaces = list(
        (
            await db.scalars(
                select(Workspace)
                .where(Workspace.owner_id == user.id)
                .order_by(Workspace.id)
                .with_for_update()
            )
        ).all()
    )
    orphaned_workspace_ids: list[UUID] = []
    for workspace in owned_workspaces:
        successor_grant = await db.scalar(
            select(WorkspaceGrant)
            .where(
                WorkspaceGrant.workspace_id == workspace.id,
                WorkspaceGrant.subject_kind == "user",
                WorkspaceGrant.subject_id != user.id,
                WorkspaceGrant.role == "editor",
            )
            .order_by(WorkspaceGrant.created_at, WorkspaceGrant.subject_id)
            .limit(1)
        )
        if successor_grant is not None:
            workspace.owner_id = successor_grant.subject_id
            await db.delete(successor_grant)
        else:
            orphaned_workspace_ids.append(workspace.id)

    await db.execute(
        delete(DeviceGrant).where(
            DeviceGrant.subject_kind == "user",
            DeviceGrant.subject_id == user.id,
        )
    )
    await db.execute(
        delete(WorkspaceGrant).where(
            WorkspaceGrant.subject_kind == "user",
            WorkspaceGrant.subject_id == user.id,
        )
    )
    await db.execute(
        delete(McpConnectionGrant).where(
            McpConnectionGrant.subject_kind == "user",
            McpConnectionGrant.subject_id == user.id,
        )
    )
    await db.flush()

    targets = [
        WorkspaceTarget.personal(user.id),
        *(WorkspaceTarget.shared(workspace_id) for workspace_id in orphaned_workspace_ids),
    ]
    retired_targets: list[WorkspaceTarget] = []
    try:
        retired_targets = await retire_workspace_targets(db, targets, workspace_fs)
        for orphaned_workspace_id in orphaned_workspace_ids:
            orphaned_workspace = await db.get(Workspace, orphaned_workspace_id)
            if orphaned_workspace is not None:
                await db.delete(orphaned_workspace)
        from openctopus_server.chat.cancellation import record_session_cancellation
        for session_id in session_ids:
            await record_session_cancellation(db, session_id)
        from openctopus_server.chat.durable import enqueue_transaction
        await enqueue_transaction(db, {"workflow_name": "oo.cleanup_memory", "workflow_id": f"memory-delete:{user.id}",
                                       "queue_name": "oo-maintenance", "app_version": "oo-harness-1"}, user.id)
        await db.delete(user)
    except BaseException:
        for target in retired_targets:
            await workspace_fs.reactivate_workspace(target)
        await db.rollback()
        raise

    async def commit_release_and_invalidate_devices() -> None:
        try:
            await db.commit()
        except BaseException:
            await db.rollback()
            await reactivate_if_deletion_rolled_back(db, retired_targets, workspace_fs)
            raise
        try:
            await db.close()
        finally:
            try:
                if runtime is not None:
                    for session_id in session_ids:
                        async with runtime.session_operation(session_id):
                            await runtime.terminate_session(session_id)
            finally:
                try:
                    await device_registry.remove_devices(device_ids)
                finally:
                    if runtime is not None:
                        if runtime.durable.started:
                            await runtime.durable.apply_cancellations()
                        await runtime.memory.purge(user.id)
                        await runtime.forget_mcp_user(user_id=user.id)

    invalidation = asyncio.create_task(commit_release_and_invalidate_devices())
    await await_future_cancellation_safe(invalidation)
    await try_finalize_workspace_deletions(db, retired_targets, workspace_fs)


async def count_admins(db: AsyncSession) -> int:
    result = await db.execute(select(func.count()).select_from(User).where(User.is_admin.is_(True)))
    return result.scalar_one()


async def assert_not_last_admin(db: AsyncSession, user: User) -> None:
    if user.is_admin and await count_admins(db) == 1:
        raise AuthError(
            ErrorCode.AUTH_LAST_ADMIN_REQUIRED,
            "Cannot delete the last remaining admin",
        )
