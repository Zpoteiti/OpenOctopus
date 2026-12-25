"""Shared context, constants, and helpers for ``@ovo`` self-management tools."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode

from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.models import Team, TeamRole

BUILTIN_SKILLS_DIR = Path(__file__).resolve().parents[2] / "skills"

SKILL_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")

ALLOWED_REASONING_EFFORTS: tuple[str, ...] = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
    "ultra",
)

SELF_MGMT_TOOL_GROUPS: dict[str, tuple[str, ...]] = {
    "models": ("ovo_configure_model", "ovo_prepare_secret_form"),
    "mcp": ("ovo_configure_mcp", "ovo_manage_mcp", "ovo_prepare_secret_form"),
    "sharing": ("ovo_share_device", "ovo_share_workspace", "ovo_join_org"),
    "skills": ("ovo_create_skill_draft",),
    "channels": (
        "ovo_configure_channel",
        "ovo_manage_channel",
        "ovo_prepare_secret_form",
    ),
    "browser": ("device_browser_action",),
    "desktop": (
        "device_screen_capture",
        "device_input_elements",
        "device_input_click",
        "device_input_scroll",
        "device_input_type",
        "device_input_hotkey",
        "device_fast_action",
    ),
    "device_mcp": ("device_mcp_list", "device_mcp_call"),
}
DEFERRED_SELF_MGMT_TOOLS: frozenset[str] = frozenset(
    name for group_tools in SELF_MGMT_TOOL_GROUPS.values() for name in group_tools
)


@dataclass(frozen=True, slots=True)
class SelfToolsContext:
    """Scoped runtime context shared across all ``@ovo`` self-management tools."""

    database: Database
    settings: Settings
    team_id: uuid.UUID
    user_id: uuid.UUID
    ephemeral_secrets: dict[str, str] | None = None

    async def match_org(
        self,
        db: AsyncSession,
        org_raw: str,
        *,
        allow_current: bool,
    ) -> tuple[Team | None, str | None, list[Team]]:
        """Resolve an org by UUID, slug, or case-insensitive name."""
        from ovo_server.services.team_service import list_user_teams

        teams = await list_user_teams(db, user_id=self.user_id)
        orgs = [t for t in teams if not t.is_personal]
        needle = (org_raw or "").strip()
        if needle:
            needle_lower = needle.lower()
            matched = [
                t
                for t in orgs
                if str(t.id) == needle
                or t.slug.lower() == needle_lower
                or t.name.casefold() == needle.casefold()
            ]
            if not matched:
                return None, "target_org_not_found", orgs
            if len(matched) > 1:
                return None, "org_ambiguous", matched
            return matched[0], None, orgs
        if allow_current:
            current = next((t for t in orgs if t.id == self.team_id), None)
            if current is not None:
                return current, None, orgs
            if len(orgs) == 1:
                return orgs[0], None, orgs
            return None, "org_required", orgs
        return None, None, orgs

    async def require_org_admin(self, db: AsyncSession, target: Team) -> bool:
        from ovo_server.services.team_service import require_membership

        try:
            await require_membership(
                db,
                team_id=target.id,
                user_id=self.user_id,
                minimum_role=TeamRole.ADMIN,
            )
        except Exception:  # noqa: BLE001 — mapped to denied
            return False
        return True

    def deep_link(self, route: str, params: list[tuple[str, str]]) -> str:
        base = self.settings.public_base_url.rstrip("/")
        query = urlencode(params)
        return f"{base}/#/{route}?{query}" if query else f"{base}/#/{route}"


def list_builtin_skill_names(root_dir: Path | None = None) -> list[str]:
    base = root_dir or BUILTIN_SKILLS_DIR
    if not base.is_dir():
        return []
    return sorted(
        entry.name for entry in base.iterdir() if entry.is_dir() and (entry / "SKILL.md").is_file()
    )
