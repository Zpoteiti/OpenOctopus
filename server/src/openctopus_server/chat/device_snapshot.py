from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.devices.mcp_models import PersistedMcpCatalog
from openctopus_server.services import devices
from openctopus_server.services.devices import DeviceRole, parse_stored_mcp_catalog


@dataclass(frozen=True, slots=True)
class OwnerDeviceSnapshot:
    id: UUID
    owner_id: UUID
    name: str
    canonical_name: str
    role: DeviceRole
    workspace_path: str
    restrict_to_workspace: bool
    shell_timeout_max: int
    config_revision: int
    mcp_catalog: PersistedMcpCatalog
    allow_exec: bool = True
    allow_file_write: bool = True
    allow_web_fetch: bool = True


async def load_owner_device_snapshot(
    db: AsyncSession,
    *,
    user_id: UUID,
    current_channel_binding_id: UUID | None = None,
    allow_personal_resources: bool = True,
) -> tuple[OwnerDeviceSnapshot, ...]:
    items = await devices.list_accessible(
        db,
        user_id=user_id,
        current_channel_binding_id=current_channel_binding_id,
        allow_personal_resources=allow_personal_resources,
    )
    return tuple(
        OwnerDeviceSnapshot(
            id=item.id,
            owner_id=item.owner_id,
            name=item.routing_name,
            canonical_name=item.snapshot.name,
            role=item.role,
            workspace_path=item.snapshot.workspace_path,
            restrict_to_workspace=item.snapshot.restrict_to_workspace,
            shell_timeout_max=item.snapshot.shell_timeout_max,
            config_revision=item.snapshot.config_revision,
            mcp_catalog=parse_stored_mcp_catalog(item.snapshot.mcp_catalog),
            allow_exec=item.snapshot.allow_exec,
            allow_file_write=item.snapshot.allow_file_write,
            allow_web_fetch=item.snapshot.allow_web_fetch,
        )
        for item in items
    )
