"""Custom skill draft ``@ovo`` self-management tool."""

from __future__ import annotations

import json
from typing import Any

from langchain_core.tools import tool

from ovo_server.agent.self_tools.common import SKILL_SLUG_RE, SelfToolsContext
from ovo_server.services import cloud_workspace


def build_skill_draft_tools(ctx: SelfToolsContext) -> list[Any]:
    @tool(
        "ovo_create_skill_draft",
        description=(
            "Save a custom skill draft under /workspace/skills/<name>/SKILL.md. "
            "Requires human approval (HITL)."
        ),
    )
    async def ovo_create_skill_draft(name: str, description: str, instructions: str) -> str:
        slug = (name or "").strip().lower()
        if not SKILL_SLUG_RE.match(slug):
            return json.dumps({"error": "invalid_skill_name"})
        safe_desc = " ".join((description or "").splitlines()).strip()[:200]
        if not safe_desc:
            return json.dumps({"error": "description_required"})
        body = (
            f"---\nname: {slug}\ndescription: {json.dumps(safe_desc)}\n---\n\n"
            f"{(instructions or '').strip()}\n"
        )
        rel_path = f"skills/{slug}/SKILL.md"
        error = await cloud_workspace.write_file(ctx.settings, str(ctx.team_id), rel_path, body)
        if error is not None:
            return json.dumps({"error": error})
        return json.dumps({"created": True, "path": f"/workspace/{rel_path}", "name": slug})

    return [ovo_create_skill_draft]
