"""v2 REST routers — mounted under ``/api/v2`` by ``main.py``."""

from fastapi import APIRouter

from ovo_server.api.v2.audit import router as audit_router
from ovo_server.api.v2.auth import router as auth_router
from ovo_server.api.v2.automations import router as automations_router
from ovo_server.api.v2.channels import bind_router as channels_bind_router
from ovo_server.api.v2.channels import ingress_router as channels_ingress_router
from ovo_server.api.v2.channels import router as channels_router
from ovo_server.api.v2.cloud import router as cloud_router
from ovo_server.api.v2.cloud import workspaces_router
from ovo_server.api.v2.devices import me_devices_router
from ovo_server.api.v2.devices import router as devices_router
from ovo_server.api.v2.instance import router as instance_router
from ovo_server.api.v2.mcp import oauth_callback_router as mcp_oauth_callback_router
from ovo_server.api.v2.mcp import router as mcp_router
from ovo_server.api.v2.memory import personal_memory_router
from ovo_server.api.v2.memory import router as memory_router
from ovo_server.api.v2.model_config import router as model_config_router
from ovo_server.api.v2.org_groups import router as org_groups_router
from ovo_server.api.v2.sessions import conversations_router
from ovo_server.api.v2.sessions import router as sessions_router
from ovo_server.api.v2.skills import router as skills_router
from ovo_server.api.v2.teams import router as teams_router
from ovo_server.api.v2.tokens import router as tokens_router
from ovo_server.api.v2.webhooks import ingress_router as webhooks_ingress_router
from ovo_server.api.v2.webhooks import router as webhooks_router
from ovo_server.devices.gateway import router as devices_ws_router

api_router = APIRouter(prefix="/api/v2")
api_router.include_router(auth_router)
api_router.include_router(tokens_router)
api_router.include_router(teams_router)
api_router.include_router(org_groups_router)
api_router.include_router(model_config_router)
api_router.include_router(sessions_router)
api_router.include_router(conversations_router)
api_router.include_router(memory_router)
api_router.include_router(personal_memory_router)
api_router.include_router(instance_router)
api_router.include_router(devices_router)
api_router.include_router(me_devices_router)
api_router.include_router(cloud_router)
api_router.include_router(workspaces_router)
api_router.include_router(automations_router)
api_router.include_router(webhooks_router)
api_router.include_router(channels_router)
api_router.include_router(channels_bind_router)
api_router.include_router(mcp_router)
api_router.include_router(mcp_oauth_callback_router)
# Step 6 enablers: self-service audit read API + built-in skills read API.
api_router.include_router(audit_router)
api_router.include_router(skills_router)
# Public webhook ingress: POST /api/v2/webhooks/in/{hook_id} (HMAC is the credential).
api_router.include_router(webhooks_ingress_router)
# Public channel ingress: POST /api/v2/channels/in/{connection_id}/webhook (pure verify).
api_router.include_router(channels_ingress_router)
# Device WebSocket gateway: /api/v2/devices/ws (token in query or header).
api_router.include_router(devices_ws_router)

__all__ = ["api_router"]
