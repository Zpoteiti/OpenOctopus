"""Built-in read-only skills backend & ``@ovo`` self-management tools (Wave 5B Item 12).

- Mounts ``apps/server/src/ovo_server/skills/`` as a read-only route
  (``/ovo-skills/``) inside ``CompositeBackend``, loaded progressively via
  DeepAgents' official ``skills=["/ovo-skills/"]`` parameter (zero idle bloat,
  never copied into user workspaces).
- Exposes compact self-management tools with progressive category disclosure:
  - Always visible: ``ovo_list_self_config``, ``ovo_load_tool_group``
  - Deferred by category (unlocked on demand via ``ovo_load_tool_group``):
    - ``models``: ``ovo_configure_model``, ``ovo_prepare_secret_form``
    - ``mcp``: ``ovo_configure_mcp``, ``ovo_manage_mcp``, ``ovo_prepare_secret_form``
    - ``sharing``: ``ovo_share_device``, ``ovo_share_workspace``, ``ovo_join_org``
    - ``skills``: ``ovo_create_skill_draft``
    - ``channels``: ``ovo_prepare_secret_form``
"""

from __future__ import annotations

import json
import re
import uuid
from decimal import Decimal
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
from sqlalchemy import and_, or_, select

from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.security import decrypt_secret, encrypt_secret, mask_secret
from ovo_server.models import (
    AutomationJob,
    ChannelConnection,
    McpServer,
    McpTier,
    McpTransport,
    ModelConnection,
    TeamRole,
    User,
)
from ovo_server.services import cloud_workspace
from ovo_server.services.audit import record_audit
from ovo_server.services.device_service import list_devices_for_invoker, share_device

BUILTIN_SKILLS_DIR = Path(__file__).resolve().parents[1] / "skills"
BUILTIN_SKILLS_ROUTE = "/ovo-skills/"
_READ_ONLY_ERROR = "read_only_builtin_skills"
_SKILL_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")

_ALLOWED_REASONING_EFFORTS: tuple[str, ...] = (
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
    "channels": ("ovo_prepare_secret_form",),
}
DEFERRED_SELF_MGMT_TOOLS: frozenset[str] = frozenset(
    name for group_tools in SELF_MGMT_TOOL_GROUPS.values() for name in group_tools
)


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
    ephemeral_secrets: dict[str, str] | None = None,
) -> list[Any]:
    """Assemble ``@ovo`` self-management tools (write tools are HITL-gated).

    ``ephemeral_secrets`` carries password-field values submitted via the HITL
    approval card strictly in memory (never written to LLM context, LangGraph
    checkpoints, NATS events, or audit logs).
    """

    @tool(
        "ovo_load_tool_group",
        description=(
            "Unlock OpenOctopus self-management tools for a functional category on demand. "
            "group must be one of: models, mcp, sharing, skills, channels."
        ),
    )
    async def ovo_load_tool_group(group: str) -> str:
        clean_group = (group or "").strip().lower()
        if clean_group not in SELF_MGMT_TOOL_GROUPS:
            return json.dumps(
                {"error": "invalid_group", "allowed": sorted(SELF_MGMT_TOOL_GROUPS)}
            )
        return json.dumps(
            {
                "loaded": True,
                "group": clean_group,
                "tools": list(SELF_MGMT_TOOL_GROUPS[clean_group]),
            }
        )

    @tool(
        "ovo_list_self_config",
        description=(
            "List non-secret OpenOctopus configuration for the current user/org. "
            "kind must be one of: channels, mcp, models, automations, devices, "
            "skills, workspaces, orgs."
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
                from ovo_server.services.team_service import list_user_teams

                user_teams = await list_user_teams(db, user_id=user_id)
                team_by_id = {t.id: t for t in user_teams}
                member_team_ids = set(team_by_id.keys()) | {team_id}
                personal_team_ids = {t.id for t in user_teams if t.is_personal} | {team_id}
                servers = (
                    await db.execute(
                        select(McpServer)
                        .where(
                            or_(
                                and_(
                                    McpServer.tier == McpTier.SERVER.value,
                                    McpServer.team_id.in_(member_team_ids),
                                ),
                                and_(
                                    McpServer.tier == McpTier.PERSONAL_REMOTE.value,
                                    McpServer.team_id.in_(personal_team_ids),
                                    McpServer.user_id == user_id,
                                ),
                                and_(
                                    McpServer.tier == McpTier.DEVICE.value,
                                    McpServer.team_id.in_(member_team_ids),
                                ),
                            )
                        )
                        .order_by(McpServer.created_at.desc())
                    )
                ).scalars().all()
                return json.dumps(
                    [
                        {
                            "id": str(s.id),
                            "team_id": str(s.team_id),
                            "org_name": (
                                team_by_id[s.team_id].name
                                if s.team_id in team_by_id and not team_by_id[s.team_id].is_personal
                                else None
                            ),
                            "name": s.name,
                            "tier": s.tier,
                            "transport": s.transport,
                            "auth_mode": s.auth_mode,
                            "url": s.url,
                            "device_id": str(s.device_id) if s.device_id is not None else None,
                            "credentials_set": bool(s.credentials),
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
            if normalized == "models":
                from ovo_server.services.team_service import list_user_teams

                user_teams = await list_user_teams(db, user_id=user_id)
                org_by_id = {t.id: t for t in user_teams if not t.is_personal}
                filters = [
                    and_(
                        ModelConnection.owner_type == "user",
                        ModelConnection.owner_id == user_id,
                    )
                ]
                if org_by_id:
                    filters.append(
                        and_(
                            ModelConnection.owner_type == "org",
                            ModelConnection.owner_id.in_(set(org_by_id.keys())),
                        )
                    )
                conns = (
                    await db.execute(
                        select(ModelConnection)
                        .where(or_(*filters))
                        .order_by(ModelConnection.created_at.desc())
                    )
                ).scalars().all()
                out_models: list[dict[str, Any]] = []
                for conn in conns:
                    key_masked = ""
                    if conn.api_key:
                        try:
                            key_masked = mask_secret(decrypt_secret(conn.api_key, settings))
                        except Exception:  # noqa: BLE001 — unparseable/rotated key
                            key_masked = "••••"
                    out_models.append(
                        {
                            "id": str(conn.id),
                            "scope": "org" if conn.owner_type == "org" else "personal",
                            "org_name": (
                                org_by_id[conn.owner_id].name
                                if conn.owner_type == "org" and conn.owner_id in org_by_id
                                else None
                            ),
                            "name": conn.name,
                            "provider": conn.provider,
                            "base_url": conn.base_url,
                            "default_model": conn.default_model,
                            "api_key_set": bool(conn.api_key),
                            "api_key_masked": key_masked,
                            "is_default": conn.is_default,
                            "enabled": conn.enabled,
                        }
                    )
                return json.dumps(out_models)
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
                    "models",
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
            "org_mcp": "organizations",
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
        "ovo_configure_mcp",
        description=(
            "Register a new MCP server. scope must be 'personal' (personal remote HTTP/SSE), "
            "'device' (bound to a paired device), or 'org' (org-shared HTTP/SSE; requires "
            "admin/owner role). NEVER pass API keys or bearer tokens — for auth_mode='bearer', "
            "this creates the shell and returns the secure UI URL. For auth_mode='oauth', it "
            "returns the browser authorization_url. Requires human approval (HITL)."
        ),
    )
    async def ovo_configure_mcp(
        name: str,
        scope: str = "personal",
        url: str = "",
        transport: str = "http",
        auth_mode: str = "none",
        device: str = "",
        org: str = "",
    ) -> str:
        from ovo_server.services.mcp_oauth import McpOAuthError, start_oauth_flow
        from ovo_server.services.ssrf import SsrfRefusedError, validate_mcp_url
        from ovo_server.services.team_service import (
            list_user_teams,
            require_membership,
        )

        clean_name = (name or "").strip()
        if not clean_name:
            return json.dumps({"error": "name_required"})
        if len(clean_name) > 128:
            return json.dumps({"error": "name_too_long"})

        clean_scope = (scope or "").strip().lower()
        if clean_scope not in ("personal", "device", "org"):
            return json.dumps(
                {"error": "invalid_scope", "allowed": ["personal", "device", "org"]}
            )

        clean_transport = (transport or "").strip().lower()
        clean_auth = (auth_mode or "none").strip().lower()
        clean_url = (url or "").strip()
        base = settings.public_base_url.rstrip("/")

        if clean_scope in ("personal", "org"):
            if clean_transport == "stdio":
                return json.dumps({"error": "stdio_transport_forbidden"})
            if clean_transport not in (McpTransport.HTTP.value, McpTransport.SSE.value):
                return json.dumps(
                    {"error": "invalid_transport", "allowed": ["http", "sse"]}
                )
            if clean_auth not in ("none", "oauth", "bearer"):
                return json.dumps(
                    {"error": "invalid_auth_mode", "allowed": ["none", "oauth", "bearer"]}
                )
            if not clean_url:
                return json.dumps({"error": "url_required"})
            try:
                validate_mcp_url(clean_url, allow_private=settings.mcp_allow_private_urls)
            except SsrfRefusedError as exc:
                return json.dumps({"error": "ssrf_refused", "reason": exc.reason})

        created_id: uuid.UUID
        target_team_id: uuid.UUID
        target_org_name: str | None = None
        bound_device_id: uuid.UUID | None = None
        bound_device_name: str | None = None
        tier_value: str
        stored_transport: str
        stored_auth: str

        async with database.session() as db:
            user_teams = await list_user_teams(db, user_id=user_id)
            if clean_scope == "personal":
                personal_team = next((t for t in user_teams if t.is_personal), None)
                target_team_id = personal_team.id if personal_team is not None else team_id
                tier_value = McpTier.PERSONAL_REMOTE.value
                stored_transport = clean_transport
                stored_auth = clean_auth
                owner_user_id: uuid.UUID | None = user_id
                url_value: str | None = clean_url
            elif clean_scope == "device":
                needle = (device or "").strip()
                if not needle:
                    return json.dumps({"error": "device_required"})
                pairs = await list_devices_for_invoker(db, user_id=user_id, team_id=team_id)
                matches = [
                    (dev, role)
                    for dev, role in pairs
                    if str(dev.id) == needle or dev.name == needle
                ]
                if not matches:
                    return json.dumps({"error": "device_not_found"})
                if len(matches) > 1:
                    return json.dumps(
                        {
                            "error": "device_ambiguous",
                            "candidates": [{"id": str(d.id), "name": d.name} for d, _ in matches],
                        }
                    )
                chosen_dev, eff_role = matches[0]
                is_allowed = eff_role == "owner"
                if not is_allowed:
                    try:
                        await require_membership(
                            db,
                            team_id=chosen_dev.team_id,
                            user_id=user_id,
                            minimum_role=TeamRole.ADMIN,
                        )
                        is_allowed = True
                    except Exception:  # noqa: BLE001 — mapped to denied
                        is_allowed = False
                if not is_allowed:
                    return json.dumps({"error": "device_permission_denied"})
                target_team_id = chosen_dev.team_id
                bound_device_id = chosen_dev.id
                bound_device_name = chosen_dev.name
                tier_value = McpTier.DEVICE.value
                stored_transport = McpTransport.DEVICE.value
                stored_auth = "static"
                owner_user_id = None
                url_value = None
            else:
                org_needle = (org or "").strip()
                if not org_needle:
                    return json.dumps({"error": "org_required"})
                orgs = [t for t in user_teams if not t.is_personal]
                matched_orgs = [
                    t
                    for t in orgs
                    if str(t.id) == org_needle
                    or t.slug == org_needle.lower()
                    or t.name == org_needle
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
                target_org = matched_orgs[0]
                try:
                    await require_membership(
                        db,
                        team_id=target_org.id,
                        user_id=user_id,
                        minimum_role=TeamRole.ADMIN,
                    )
                except Exception:  # noqa: BLE001 — non-admin denied
                    return json.dumps({"error": "admin_role_required"})
                target_team_id = target_org.id
                target_org_name = target_org.name
                tier_value = McpTier.SERVER.value
                stored_transport = clean_transport
                stored_auth = clean_auth
                owner_user_id = None
                url_value = clean_url

            existing = (
                await db.execute(
                    select(McpServer.id).where(
                        McpServer.team_id == target_team_id,
                        McpServer.name == clean_name,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                return json.dumps({"error": "mcp_server_name_exists"})

            raw_bearer = (
                ((ephemeral_secrets or {}).pop("bearer_token", None) or "").strip() or None
                if clean_scope in ("personal", "org") and clean_auth == "bearer"
                else None
            )
            credentials_blob = (
                encrypt_secret(
                    json.dumps({"headers": {"Authorization": f"Bearer {raw_bearer}"}}),
                    settings,
                )
                if raw_bearer
                else None
            )

            server = McpServer(
                team_id=target_team_id,
                user_id=owner_user_id,
                tier=tier_value,
                name=clean_name,
                transport=stored_transport,
                url=url_value,
                device_id=bound_device_id,
                credentials=credentials_blob,
                auth_mode=stored_auth,
                created_by=user_id,
            )
            db.add(server)
            await db.flush()
            await record_audit(
                db,
                action="mcp.servers.create",
                resource=f"mcp_servers/{server.id}",
                user_id=user_id,
                team_id=target_team_id,
                detail={
                    "tier": server.tier,
                    "name": server.name,
                    "transport": server.transport,
                    "via": "agent_self_mgmt",
                },
            )
            await db.commit()
            created_id = server.id

        ui_route = "organizations" if clean_scope == "org" else "mcp"
        ui_url = f"{base}/#/{ui_route}"
        payload_out: dict[str, Any] = {
            "configured": True,
            "id": str(created_id),
            "team_id": str(target_team_id),
            "name": clean_name,
            "scope": clean_scope,
            "tier": tier_value,
            "transport": stored_transport,
            "auth_mode": stored_auth,
            "enabled": True,
            "settings_url": ui_url,
        }
        if target_org_name is not None:
            payload_out["org_name"] = target_org_name
        if bound_device_id is not None:
            payload_out["device_id"] = str(bound_device_id)
            payload_out["device_name"] = bound_device_name
        if clean_scope in ("personal", "org"):
            payload_out["url"] = clean_url
            if clean_auth == "oauth":
                # External OAuth discovery / DCR MUST run outside any DB session.
                try:
                    oauth_res = await start_oauth_flow(
                        database,
                        settings,
                        server_id=created_id,
                        user_id=user_id,
                        server_url=clean_url,
                        redirect_uri=f"{base}/api/v2/mcp/oauth/callback",
                    )
                    payload_out["authorization_url"] = oauth_res["authorization_url"]
                    payload_out["next_step"] = "open_authorization_url_in_browser"
                except (SsrfRefusedError, McpOAuthError) as exc:
                    payload_out["oauth_start_error"] = str(exc)
                    payload_out["next_step"] = "authorize_in_ui"
            elif clean_auth == "bearer":
                payload_out["credentials_set"] = bool(raw_bearer)
                if not raw_bearer:
                    payload_out["next_step"] = "enter_bearer_token_in_ui"
                    payload_out["message"] = (
                        "For security, never paste bearer tokens into chat. "
                        "Enter the token in the HITL approval dialog or open the UI link."
                    )
        return json.dumps(payload_out)

    @tool(
        "ovo_manage_mcp",
        description=(
            "Enable, disable, or delete an accessible MCP server by ID or name. "
            "action must be one of: enable, disable, delete. "
            "Org-shared and device MCPs require org admin/owner role. "
            "Requires human approval (HITL)."
        ),
    )
    async def ovo_manage_mcp(server: str, action: str) -> str:
        from ovo_server.services.team_service import list_user_teams, require_membership

        needle = (server or "").strip()
        op = (action or "").strip().lower()
        if not needle:
            return json.dumps({"error": "server_required"})
        if op not in ("enable", "disable", "delete"):
            return json.dumps(
                {"error": "invalid_action", "allowed": ["enable", "disable", "delete"]}
            )

        async with database.session() as db:
            user_teams = await list_user_teams(db, user_id=user_id)
            member_team_ids = {t.id for t in user_teams} | {team_id}
            personal_team_ids = {t.id for t in user_teams if t.is_personal} | {team_id}
            rows = (
                await db.execute(
                    select(McpServer).where(
                        or_(
                            and_(
                                McpServer.tier == McpTier.SERVER.value,
                                McpServer.team_id.in_(member_team_ids),
                            ),
                            and_(
                                McpServer.tier == McpTier.PERSONAL_REMOTE.value,
                                McpServer.team_id.in_(personal_team_ids),
                                McpServer.user_id == user_id,
                            ),
                            and_(
                                McpServer.tier == McpTier.DEVICE.value,
                                McpServer.team_id.in_(member_team_ids),
                            ),
                        )
                    )
                )
            ).scalars().all()
            matches = [r for r in rows if str(r.id) == needle or r.name == needle]
            if not matches:
                return json.dumps({"error": "mcp_server_not_found"})
            if len(matches) > 1:
                return json.dumps(
                    {
                        "error": "mcp_server_ambiguous",
                        "candidates": [
                            {"id": str(r.id), "name": r.name, "tier": r.tier} for r in matches
                        ],
                    }
                )
            target = matches[0]
            if target.tier == McpTier.PERSONAL_REMOTE.value:
                if target.user_id != user_id:
                    return json.dumps({"error": "permission_denied"})
            else:
                try:
                    await require_membership(
                        db,
                        team_id=target.team_id,
                        user_id=user_id,
                        minimum_role=TeamRole.ADMIN,
                    )
                except Exception:  # noqa: BLE001 — non-admin denied
                    return json.dumps({"error": "admin_role_required"})

            server_id_str = str(target.id)
            server_name = target.name
            if op == "enable":
                target.enabled = True
                audit_action = "mcp.servers.update"
                detail: dict[str, Any] = {"changed": {"enabled": True}, "via": "agent_self_mgmt"}
            elif op == "disable":
                target.enabled = False
                audit_action = "mcp.servers.update"
                detail = {"changed": {"enabled": False}, "via": "agent_self_mgmt"}
            else:
                audit_action = "mcp.servers.delete"
                detail = {"name": target.name, "via": "agent_self_mgmt"}
                await db.delete(target)

            await record_audit(
                db,
                action=audit_action,
                resource=f"mcp_servers/{server_id_str}",
                user_id=user_id,
                team_id=target.team_id,
                detail=detail,
            )
            await db.commit()
            return json.dumps(
                {
                    "ok": True,
                    "action": op,
                    "id": server_id_str,
                    "name": server_name,
                    "enabled": None if op == "delete" else (op == "enable"),
                }
            )

    @tool(
        "ovo_configure_model",
        description=(
            "Create a personal or org model provider connection. NEVER accept API keys "
            "in chat or tool arguments — the HITL approval dialog prompts the user "
            "securely for api_key (optional for openai_compatible local endpoints). "
            "scope='org' requires org admin/owner role. Always requires human approval (HITL)."
        ),
    )
    async def ovo_configure_model(
        provider: str,
        scope: str = "personal",
        org: str = "",
        name: str = "",
        base_url: str = "",
        default_model: str = "",
        context_window: int | None = None,
        reasoning_effort_levels: list[str] | None = None,
        cost_input_per_1m: float | None = None,
        cost_output_per_1m: float | None = None,
        cost_cache_read_per_1m: float | None = None,
        cost_cache_write_per_1m: float | None = None,
        is_default: bool = False,
    ) -> str:
        from ovo_server.services.team_service import list_user_teams, require_membership

        clean_provider = (provider or "").strip().lower()
        if not clean_provider:
            return json.dumps({"error": "provider_required"})
        if clean_provider == "custom":
            clean_provider = "openai_compatible"

        clean_scope = (scope or "personal").strip().lower()
        if clean_scope not in ("personal", "org"):
            return json.dumps({"error": "invalid_scope", "allowed": ["personal", "org"]})

        clean_name = (name or "").strip()
        clean_base_url = (base_url or "").strip()
        clean_default_model = (default_model or "").strip()
        base = settings.public_base_url.rstrip("/")
        ui_url = f"{base}/#/{'organizations' if clean_scope == 'org' else 'settings?tab=models'}"

        raw_api_key = ((ephemeral_secrets or {}).pop("api_key", None) or "").strip() or None
        if clean_provider == "openai_compatible":
            if not clean_base_url:
                return json.dumps({"error": "base_url_required"})
            if not clean_default_model:
                return json.dumps({"error": "default_model_required"})
        elif not raw_api_key:
            return json.dumps(
                {
                    "error": "api_key_required",
                    "message": (
                        "Enter the API key in the HITL approval dialog or configure it in Settings."
                    ),
                    "settings_url": ui_url,
                }
            )

        norm_efforts: list[str] | None = None
        supports_reasoning: bool | None = None
        if reasoning_effort_levels is not None:
            wanted = {str(item).strip().lower() for item in reasoning_effort_levels}
            norm_efforts = [lvl for lvl in _ALLOWED_REASONING_EFFORTS if lvl in wanted]
            supports_reasoning = bool(norm_efforts)

        def _dec(val: float | None) -> Decimal | None:
            return Decimal(str(val)) if val is not None else None

        async with database.session() as db:
            target_org_name: str | None = None
            if clean_scope == "org":
                org_needle = (org or "").strip()
                if not org_needle:
                    return json.dumps({"error": "org_required"})
                orgs = [t for t in await list_user_teams(db, user_id=user_id) if not t.is_personal]
                matched_orgs = [
                    t
                    for t in orgs
                    if str(t.id) == org_needle
                    or t.slug == org_needle.lower()
                    or t.name == org_needle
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
                target_org = matched_orgs[0]
                try:
                    await require_membership(
                        db,
                        team_id=target_org.id,
                        user_id=user_id,
                        minimum_role=TeamRole.ADMIN,
                    )
                except Exception:  # noqa: BLE001 — non-admin denied
                    return json.dumps({"error": "admin_role_required"})
                owner_type = "org"
                owner_id = target_org.id
                audit_team_id = target_org.id
                target_org_name = target_org.name
            else:
                owner_type = "user"
                owner_id = user_id
                audit_team_id = team_id

            if is_default:
                existing_defaults = (
                    await db.execute(
                        select(ModelConnection).where(
                            ModelConnection.owner_type == owner_type,
                            ModelConnection.owner_id == owner_id,
                            ModelConnection.is_default.is_(True),
                        )
                    )
                ).scalars().all()
                for row in existing_defaults:
                    row.is_default = False

            conn = ModelConnection(
                owner_type=owner_type,
                owner_id=owner_id,
                name=clean_name or clean_provider,
                provider=clean_provider,
                api_key=encrypt_secret(raw_api_key, settings) if raw_api_key else None,
                base_url=clean_base_url or None,
                default_model=clean_default_model or None,
                is_default=is_default,
                created_by=user_id,
                context_window=context_window,
                supports_reasoning=supports_reasoning,
                reasoning_effort_levels=norm_efforts,
                cost_input_per_1m=_dec(cost_input_per_1m),
                cost_output_per_1m=_dec(cost_output_per_1m),
                cost_cache_read_per_1m=_dec(cost_cache_read_per_1m),
                cost_cache_write_per_1m=_dec(cost_cache_write_per_1m),
            )
            db.add(conn)
            await db.flush()
            await record_audit(
                db,
                action="model_connections.create",
                resource=f"model_connections/{conn.id}",
                user_id=user_id,
                team_id=audit_team_id,
                detail={
                    "scope": clean_scope,
                    "provider": clean_provider,
                    "name": conn.name,
                    "via": "agent_self_mgmt",
                },
            )
            await db.commit()
            return json.dumps(
                {
                    "configured": True,
                    "id": str(conn.id),
                    "scope": clean_scope,
                    "org_name": target_org_name,
                    "name": conn.name,
                    "provider": conn.provider,
                    "base_url": conn.base_url,
                    "default_model": conn.default_model,
                    "api_key_set": bool(raw_api_key),
                    "api_key_masked": mask_secret(raw_api_key) if raw_api_key else "",
                    "settings_url": ui_url,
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
        ovo_load_tool_group,
        ovo_prepare_secret_form,
        ovo_share_device,
        ovo_share_workspace,
        ovo_join_org,
        ovo_configure_mcp,
        ovo_manage_mcp,
        ovo_configure_model,
        ovo_create_skill_draft,
    ]
