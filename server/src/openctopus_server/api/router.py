from fastapi import APIRouter

from openctopus_server.api import (
    audit,
    auth,
    capabilities,
    channel_bindings,
    channels,
    cron,
    device_transfers,
    device_ws,
    devices,
    dream,
    health,
    identities,
    install,
    mcp_connections,
    me,
    memory,
    plugins,
    sessions,
    skills,
    tokens,
    wechat,
    workspace_files,
    workspaces,
)
from openctopus_server.api.admin import config as admin_config
from openctopus_server.api.admin import metrics as admin_metrics
from openctopus_server.api.admin import users as admin_users

router = APIRouter()
router.include_router(health.router)
router.include_router(install.router)
router.include_router(auth.router)
router.include_router(channels.router)
router.include_router(wechat.router)
router.include_router(identities.router)
router.include_router(channel_bindings.router)
router.include_router(me.router)
router.include_router(tokens.router)
router.include_router(audit.router)
router.include_router(cron.router)
router.include_router(dream.router)
router.include_router(memory.router)
router.include_router(sessions.collection_router)
router.include_router(sessions.router)
router.include_router(sessions.control_router)
router.include_router(admin_config.router)
router.include_router(admin_metrics.router)
router.include_router(mcp_connections.router)
router.include_router(plugins.router)
router.include_router(skills.router)
router.include_router(capabilities.router)
router.include_router(admin_users.router)
router.include_router(devices.router)
router.include_router(device_transfers.router)
router.include_router(device_ws.router)
router.include_router(workspaces.router)
router.include_router(workspace_files.router)
