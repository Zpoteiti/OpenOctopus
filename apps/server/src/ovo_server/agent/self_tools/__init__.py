"""Modular ``@ovo`` self-management tools package."""

from __future__ import annotations

import uuid
from typing import Any

from ovo_server.agent.self_tools.channel_tools import build_channel_tools
from ovo_server.agent.self_tools.common import (
    BUILTIN_SKILLS_DIR,
    DEFERRED_SELF_MGMT_TOOLS,
    SELF_MGMT_TOOL_GROUPS,
    SelfToolsContext,
    list_builtin_skill_names,
)
from ovo_server.agent.self_tools.core_tools import build_core_tools
from ovo_server.agent.self_tools.mcp_tools import build_mcp_tools
from ovo_server.agent.self_tools.model_tools import build_model_tools
from ovo_server.agent.self_tools.sharing_tools import build_sharing_tools
from ovo_server.agent.self_tools.skill_draft_tools import build_skill_draft_tools
from ovo_server.core.config import Settings
from ovo_server.core.db import Database


def build_self_management_tools(
    database: Database,
    settings: Settings,
    *,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
    ephemeral_secrets: dict[str, str] | None = None,
) -> list[Any]:
    """Assemble ``@ovo`` self-management tools (write tools are HITL-gated).

    ``ephemeral_secrets`` carries password-field values submitted via the HITL
    approval card strictly in memory (never written to LLM context, LangGraph
    checkpoints, NATS events, or audit logs).
    """
    ctx = SelfToolsContext(
        database=database,
        settings=settings,
        team_id=team_id,
        user_id=user_id,
        ephemeral_secrets=ephemeral_secrets,
    )
    return [
        *build_core_tools(ctx),
        *build_sharing_tools(ctx),
        *build_mcp_tools(ctx),
        *build_model_tools(ctx),
        *build_channel_tools(ctx),
        *build_skill_draft_tools(ctx),
    ]


__all__ = [
    "BUILTIN_SKILLS_DIR",
    "DEFERRED_SELF_MGMT_TOOLS",
    "SELF_MGMT_TOOL_GROUPS",
    "SelfToolsContext",
    "build_self_management_tools",
    "list_builtin_skill_names",
]
