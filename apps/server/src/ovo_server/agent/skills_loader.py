"""Built-in read-only skills backend & ``@ovo`` self-management tools (Wave 5B Item 12).

- Mounts ``apps/server/src/ovo_server/skills/`` as a read-only route
  (``/ovo-skills/``) inside ``CompositeBackend``, loaded progressively via
  DeepAgents' official ``skills=["/ovo-skills/"]`` parameter (zero idle bloat,
  never copied into user workspaces).
- Exposes compact self-management tools:
  - ``ovo_list_self_config`` (read-only)
  - ``ovo_prepare_secret_form`` (red-line guard: redirects to secure UI form;
    API Keys / Bot Tokens NEVER pass through the chat LLM)
  - ``ovo_share_device`` (HITL-gated write)
  - ``ovo_create_skill_draft`` (HITL-gated write)
"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any

from deepagents.backends.filesystem import FilesystemBackend
from deepagents.backends.protocol import (
    BackendProtocol,
    DeleteResult,
    EditResult,
    FileDownloadResponse,
    FileUploadResponse,
    GlobResult,
    GrepResult,
    LsResult,
    ReadResult,
    WriteResult,
)
from langchain_core.tools import tool
from sqlalchemy import select

from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.models import AutomationJob, ChannelConnection, McpServer, McpTier, User
from ovo_server.services import cloud_workspace
from ovo_server.services.device_service import list_devices_for_invoker, share_device

BUILTIN_SKILLS_DIR = Path(__file__).resolve().parents[1] / "skills"
BUILTIN_SKILLS_ROUTE = "/ovo-skills/"
_READ_ONLY_ERROR = "read_only_builtin_skills"
_SKILL_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")


class ReadOnlySkillsBackend(BackendProtocol):
    """Read-only wrapper over DeepAgents' ``FilesystemBackend`` for built-in skills."""

    def __init__(self, root_dir: Path | None = None) -> None:
        self._root_dir = root_dir or BUILTIN_SKILLS_DIR
        self._inner = FilesystemBackend(root_dir=self._root_dir, virtual_mode=True)

    # -- read ops ----------------------------------------------------------------

    def ls(self, path: str) -> LsResult:
        return self._inner.ls(path)

    async def als(self, path: str) -> LsResult:
        return await self._inner.als(path)

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        return self._inner.read(file_path, offset=offset, limit=limit)

    async def aread(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        return await self._inner.aread(file_path, offset=offset, limit=limit)

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        return self._inner.glob(pattern, path=path)

    async def aglob(self, pattern: str, path: str | None = None) -> GlobResult:
        return await self._inner.aglob(pattern, path=path)

    def grep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,  # noqa: A002 — protocol signature
        *,
        max_count: int | None = None,
        ignore_case: bool = False,
    ) -> GrepResult:
        return self._inner.grep(
            pattern, path=path, glob=glob, max_count=max_count, ignore_case=ignore_case
        )

    async def agrep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,  # noqa: A002 — protocol signature
        *,
        max_count: int | None = None,
        ignore_case: bool = False,
    ) -> GrepResult:
        return await self._inner.agrep(
            pattern, path=path, glob=glob, max_count=max_count, ignore_case=ignore_case
        )

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        return self._inner.download_files(paths)

    async def adownload_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        return await self._inner.adownload_files(paths)

    # -- write ops (strictly denied) ---------------------------------------------

    def write(self, file_path: str, content: str) -> WriteResult:
        return WriteResult(path=file_path, error=_READ_ONLY_ERROR)

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        return WriteResult(path=file_path, error=_READ_ONLY_ERROR)

    def edit(
        self, file_path: str, old_string: str, new_string: str, replace_all: bool = False
    ) -> EditResult:
        return EditResult(path=file_path, error=_READ_ONLY_ERROR, occurrences=0)

    async def aedit(
        self, file_path: str, old_string: str, new_string: str, replace_all: bool = False
    ) -> EditResult:
        return EditResult(path=file_path, error=_READ_ONLY_ERROR, occurrences=0)

    def delete(self, file_path: str) -> DeleteResult:
        return DeleteResult(path=file_path, error=_READ_ONLY_ERROR)

    async def adelete(self, file_path: str) -> DeleteResult:
        return DeleteResult(path=file_path, error=_READ_ONLY_ERROR)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        return [FileUploadResponse(path=p, error=_READ_ONLY_ERROR) for p, _ in files]

    async def aupload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        return [FileUploadResponse(path=p, error=_READ_ONLY_ERROR) for p, _ in files]


def list_builtin_skill_names(root_dir: Path | None = None) -> list[str]:
    base = root_dir or BUILTIN_SKILLS_DIR
    if not base.is_dir():
        return []
    return sorted(
        entry.name for entry in base.iterdir() if entry.is_dir() and (entry / "SKILL.md").is_file()
    )


def build_self_management_tools(
    database: Database,
    settings: Settings,
    *,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
) -> list[Any]:
    """Assemble ``@ovo`` self-management tools (write tools are HITL-gated)."""

    @tool(
        "ovo_list_self_config",
        description=(
            "List non-secret OpenOctopus configuration for the current user/org. "
            "kind must be one of: channels, mcp, automations, devices, skills, workspaces, orgs."
        ),
    )
    async def ovo_list_self_config(kind: str) -> str:
        normalized = (kind or "").strip().lower()
        if normalized == "skills":
            return json.dumps({"skills": list_builtin_skill_names()})
        async with database.session() as db:
            if normalized == "channels":
                rows = (
                    await db.execute(
                        select(ChannelConnection).where(ChannelConnection.team_id == team_id)
                    )
                ).scalars().all()
                return json.dumps(
                    [
                        {
                            "id": str(r.id),
                            "kind": r.kind,
                            "name": r.name,
                            "group_policy": r.group_policy,
                            "enabled": r.enabled,
                        }
                        for r in rows
                    ]
                )
            if normalized == "mcp":
                servers = (
                    await db.execute(
                        select(McpServer).where(
                            McpServer.team_id == team_id,
                            (McpServer.tier != McpTier.PERSONAL_REMOTE.value)
                            | (McpServer.user_id == user_id),
                        )
                    )
                ).scalars().all()
                return json.dumps(
                    [
                        {
                            "id": str(s.id),
                            "name": s.name,
                            "tier": s.tier,
                            "transport": s.transport,
                            "auth_mode": s.auth_mode,
                            "url": s.url,
                            "enabled": s.enabled,
                        }
                        for s in servers
                    ]
                )
            if normalized == "automations":
                jobs = (
                    await db.execute(
                        select(AutomationJob).where(AutomationJob.team_id == team_id)
                    )
                ).scalars().all()
                return json.dumps(
                    [
                        {
                            "id": str(j.id),
                            "name": j.name,
                            "kind": j.kind,
                            "cron_expression": j.cron_expression,
                            "enabled": j.enabled,
                        }
                        for j in jobs
                    ]
                )
            if normalized == "devices":
                pairs = await list_devices_for_invoker(db, user_id=user_id, team_id=team_id)
                return json.dumps(
                    [
                        {
                            "id": str(dev.id),
                            "name": dev.name,
                            "role": role,
                            "allow_exec": dev.allow_exec,
                            "allow_file_write": dev.allow_file_write,
                        }
                        for dev, role in pairs
                    ]
                )
            if normalized == "workspaces":
                from ovo_server.services import workspace_service

                ws_pairs = await workspace_service.list_workspaces_for_user(db, user_id=user_id)
                return json.dumps(
                    [
                        {
                            "id": str(ws.id),
                            "name": ws.name,
                            "role": role,
                            "is_default": ws.is_default,
                            "org_id": str(ws.org_id) if ws.org_id is not None else None,
                        }
                        for ws, role in ws_pairs
                    ]
                )
            if normalized == "orgs":
                from ovo_server.services.team_service import list_user_teams

                teams = await list_user_teams(db, user_id=user_id)
                return json.dumps(
                    [
                        {"id": str(t.id), "name": t.name, "slug": t.slug}
                        for t in teams
                        if not t.is_personal
                    ]
                )
        return json.dumps(
            {
                "error": "invalid_kind",
                "allowed": [
                    "channels",
                    "mcp",
                    "automations",
                    "devices",
                    "skills",
                    "workspaces",
                    "orgs",
                ],
            }
        )

    @tool(
        "ovo_prepare_secret_form",
        description=(
            "Direct the user to enter API keys, bot tokens, signing secrets, or OAuth "
            "credentials in the secure OpenOctopus UI form instead of pasting secrets "
            "into chat. Never ask for or accept secret values in chat."
        ),
    )
    async def ovo_prepare_secret_form(target: str, fields: list[str] | None = None) -> str:
        tab_map = {
            "channel": "settings?tab=channels",
            "channels": "settings?tab=channels",
            "telegram": "settings?tab=channels",
            "discord": "settings?tab=channels",
            "slack": "settings?tab=channels",
            "wecom": "settings?tab=channels",
            "wechat": "settings?tab=channels",
            "mcp": "mcp",
            "model": "settings?tab=models",
            "provider": "settings?tab=models",
        }
        route = tab_map.get((target or "").strip().lower(), "settings")
        base = settings.public_base_url.rstrip("/")
        return json.dumps(
            {
                "action": "open_secret_form",
                "target": target,
                "required_fields": list(fields or []),
                "settings_url": f"{base}/#/{route}",
                "message": (
                    "For security, please do NOT paste API keys, bot tokens, or signing "
                    "secrets into this chat. Enter them directly in the OpenOctopus UI form."
                ),
            }
        )

    @tool(
        "ovo_share_device",
        description=(
            "Share a device owned by the current user with another OpenOctopus user "
            "(role: 'viewer' or 'editor'). Requires human approval (HITL)."
        ),
    )
    async def ovo_share_device(
        device: str, target_user_email: str, role: str = "viewer"
    ) -> str:
        if role not in ("viewer", "editor"):
            return json.dumps({"error": "invalid_role", "allowed": ["viewer", "editor"]})
        needle = (device or "").strip()
        email = (target_user_email or "").strip().lower()
        async with database.session() as db:
            target = (
                await db.execute(select(User).where(User.email == email))
            ).scalar_one_or_none()
            if target is None:
                return json.dumps({"error": "target_user_not_found"})

            pairs = await list_devices_for_invoker(db, user_id=user_id, team_id=team_id)
            owned = [
                dev
                for dev, effective_role in pairs
                if effective_role == "owner"
                and (str(dev.id) == needle or dev.name == needle)
            ]
            if not owned:
                return json.dumps({"error": "owned_device_not_found"})
            if len(owned) > 1:
                return json.dumps(
                    {
                        "error": "device_ambiguous",
                        "candidates": [{"id": str(d.id), "name": d.name} for d in owned],
                    }
                )
            chosen = owned[0]
            share = await share_device(
                db,
                device=chosen,
                grantee_type="user",
                grantee_id=target.id,
                role=role,
                granted_by=user_id,
            )
            await db.commit()
            return json.dumps(
                {
                    "shared": True,
                    "share_id": str(share.id),
                    "device_id": str(chosen.id),
                    "device_name": chosen.name,
                    "target_email": target.email,
                    "role": share.role,
                }
            )

    @tool(
        "ovo_share_workspace",
        description=(
            "Share a workspace owned by the current user with another OpenOctopus user "
            "(by email or UUID) or organization (by ID, slug, or name). "
            "role: 'viewer' or 'editor'. Requires human approval (HITL)."
        ),
    )
    async def ovo_share_workspace(
        workspace: str,
        target: str,
        grantee_type: str = "user",
        role: str = "viewer",
    ) -> str:
        from ovo_server.services import workspace_service
        from ovo_server.services.team_service import list_user_teams

        if role not in ("viewer", "editor"):
            return json.dumps({"error": "invalid_role", "allowed": ["viewer", "editor"]})
        if grantee_type not in ("user", "org"):
            return json.dumps({"error": "invalid_grantee_type", "allowed": ["user", "org"]})
        needle = (workspace or "").strip()
        target_raw = (target or "").strip()
        if not needle or not target_raw:
            return json.dumps({"error": "workspace_and_target_required"})

        async with database.session() as db:
            ws_pairs = await workspace_service.list_workspaces_for_user(db, user_id=user_id)
            owned = [
                ws
                for ws, eff_role in ws_pairs
                if eff_role == "owner" and (str(ws.id) == needle or ws.name == needle)
            ]
            if not owned:
                return json.dumps({"error": "owned_workspace_not_found"})
            if len(owned) > 1:
                return json.dumps(
                    {
                        "error": "workspace_ambiguous",
                        "candidates": [{"id": str(w.id), "name": w.name} for w in owned],
                    }
                )
            chosen = owned[0]

            target_id: uuid.UUID | None = None
            target_label = target_raw
            if grantee_type == "user":
                parsed_uuid: uuid.UUID | None = None
                try:
                    parsed_uuid = uuid.UUID(target_raw)
                except ValueError:
                    parsed_uuid = None
                if parsed_uuid is not None:
                    target_user = await db.get(User, parsed_uuid)
                else:
                    target_user = (
                        await db.execute(select(User).where(User.email == target_raw.lower()))
                    ).scalar_one_or_none()
                if target_user is None:
                    return json.dumps({"error": "target_user_not_found"})
                target_id = target_user.id
                target_label = target_user.email
            else:
                orgs = [t for t in await list_user_teams(db, user_id=user_id) if not t.is_personal]
                matched_orgs = [
                    t
                    for t in orgs
                    if str(t.id) == target_raw
                    or t.slug == target_raw.lower()
                    or t.name == target_raw
                ]
                if not matched_orgs:
                    return json.dumps({"error": "target_org_not_found"})
                if len(matched_orgs) > 1:
                    return json.dumps(
                        {
                            "error": "org_ambiguous",
                            "candidates": [{"id": str(t.id), "name": t.name} for t in matched_orgs],
                        }
                    )
                target_id = matched_orgs[0].id
                target_label = matched_orgs[0].name

            share = await workspace_service.share_workspace(
                db,
                workspace=chosen,
                grantee_type=grantee_type,
                grantee_id=target_id,
                role=role,
                granted_by=user_id,
            )
            await db.commit()
            return json.dumps(
                {
                    "shared": True,
                    "share_id": str(share.id),
                    "workspace_id": str(chosen.id),
                    "workspace_name": chosen.name,
                    "grantee_type": grantee_type,
                    "target": target_label,
                    "role": share.role,
                }
            )

    @tool(
        "ovo_join_org",
        description=(
            "Join an OpenOctopus organization using an invite code. "
            "Requires human approval (HITL)."
        ),
    )
    async def ovo_join_org(invite_code: str) -> str:
        from ovo_server.services.team_service import InvalidInviteError, redeem_invite

        code = (invite_code or "").strip()
        if not code:
            return json.dumps({"error": "invite_code_required"})
        async with database.session() as db:
            try:
                team = await redeem_invite(db, team_id_hint=None, code=code, user_id=user_id)
            except InvalidInviteError as exc:
                return json.dumps({"error": "invalid_invite", "message": str(exc)})
            await db.commit()
            return json.dumps(
                {
                    "joined": True,
                    "team_id": str(team.id),
                    "name": team.name,
                    "slug": team.slug,
                }
            )

    @tool(
        "ovo_create_skill_draft",
        description=(
            "Save a custom skill draft under /cloud/skills/<name>/SKILL.md. "
            "Requires human approval (HITL)."
        ),
    )
    async def ovo_create_skill_draft(name: str, description: str, instructions: str) -> str:
        slug = (name or "").strip().lower()
        if not _SKILL_SLUG_RE.match(slug):
            return json.dumps({"error": "invalid_skill_name"})
        safe_desc = " ".join((description or "").splitlines()).strip()[:200]
        if not safe_desc:
            return json.dumps({"error": "description_required"})
        body = (
            f"---\nname: {slug}\ndescription: {json.dumps(safe_desc)}\n---\n\n"
            f"{(instructions or '').strip()}\n"
        )
        rel_path = f"skills/{slug}/SKILL.md"
        error = await cloud_workspace.write_file(settings, str(team_id), rel_path, body)
        if error is not None:
            return json.dumps({"error": error})
        return json.dumps({"created": True, "path": f"/cloud/{rel_path}", "name": slug})

    return [
        ovo_list_self_config,
        ovo_prepare_secret_form,
        ovo_share_device,
        ovo_share_workspace,
        ovo_join_org,
        ovo_create_skill_draft,
    ]
