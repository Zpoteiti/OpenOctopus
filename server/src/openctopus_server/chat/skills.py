"""Load workspace skill sources through the official deferred Skills capability."""

from __future__ import annotations

import hashlib
import posixpath
from dataclasses import dataclass
from uuid import UUID

import yaml
from dbos import DBOS
from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import WorkspaceRef
from pydantic_ai.workspaces import FileEntry, WorkspaceReadOnlyError
from pydantic_ai_harness.skills import Skills
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.chat.prompt import _load_shared_skills, _load_skills
from openctopus_server.chat.scope import active_run
from openctopus_server.services import acl
from openctopus_server.workspace.builtin_skills import get_builtin_skill_library
from openctopus_server.workspace.skills import SkillInfo, parse_skill_manifest


def personal_skill_id(name: str) -> str:
    """Map OO display names to distinct, bounded Agent Skills identifiers."""
    slug = "".join(character if character.isalnum() else "-" for character in name.lower())
    slug = "-".join(filter(None, slug.split("-")))[:32].rstrip("-") or "skill"
    digest = hashlib.sha256(name.encode()).hexdigest()[:16]
    return f"personal-{slug}-{digest}"


def shared_skill_id(workspace_id: UUID, name: str) -> str:
    """Map shared workspace skill names to collision-free Agent Skills identifiers."""
    slug = "".join(character if character.isalnum() else "-" for character in name.lower())
    slug = "-".join(filter(None, slug.split("-")))[:24].rstrip("-") or "skill"
    digest = hashlib.sha256(f"{workspace_id}:{name}".encode()).hexdigest()[:16]
    return f"shared-{slug}-{digest}"


@DBOS.step(name="oo.skill_sources")
async def skill_sources() -> dict[str, bytes]:
    scope = active_run.get()
    assert scope.user_id is not None
    library = get_builtin_skill_library()
    definitions: list[tuple[SkillInfo, bytes, str | None]] = [
        (skill, library.read(skill.path.removeprefix("/builtin/"), max_bytes=256 * 1024), None)
        for skill in library.skills
    ]
    service = scope.runtime.workspace_service
    if service is not None:
        session_scope = getattr(scope, "session_scope", "personal")
        channel_binding_id = getattr(scope, "channel_binding_id", None)
        allow_personal_resources = getattr(scope, "allow_personal_resources", True)
        if session_scope != "channel":
            personal = await _load_skills(
                service, user_id=scope.user_id, cache=scope.runtime.skills_cache
            )
            for skill in personal:
                if not skill.always_on:
                    data = await service.read_personal_for_prompt(
                        user_id=scope.user_id, path=skill.path, length=256 * 1024 + 1
                    )
                    if len(data) > 256 * 1024:
                        raise ValueError("Skill exceeds the 256 KiB loading limit")
                    definitions.append((skill, data, None))

        read_shared = getattr(service, "read_shared_for_prompt", None)
        if callable(read_shared):
            async with AsyncSession(scope.runtime.engine, expire_on_commit=False) as db:
                workspace_pairs = await acl.list_accessible_workspaces(
                    db,
                    user_id=scope.user_id,
                    current_channel_binding_id=channel_binding_id,
                    channel_only=not allow_personal_resources,
                )
                workspace_pairs.sort(
                    key=lambda item: (item[0].name, item[0].suffix, item[0].id)
                )
                workspaces = [ws for ws, _ in workspace_pairs]
            for workspace in workspaces:
                workspace_ref = f"{workspace.name}@{workspace.suffix}"
                shared_skills = await _load_shared_skills(
                    service,
                    workspace_id=workspace.id,
                    workspace_ref=workspace_ref,
                    cache=scope.runtime.skills_cache,
                )
                for skill in shared_skills:
                    if not skill.always_on:
                        data = await read_shared(
                            workspace_id=workspace.id,
                            path=f"skills/{skill.name}/SKILL.md",
                            length=256 * 1024 + 1,
                        )
                        if len(data) > 256 * 1024:
                            raise ValueError("Skill exceeds the 256 KiB loading limit")
                        definitions.append((skill, data, workspace_ref))
    result = {}
    for skill, data, source_workspace_ref in definitions:
        # OO keeps the explicit source namespace, while Harness skill IDs use
        # the Agent Skills name grammar. Always-on product instructions remain
        # in the host prompt; conditional instructions are owned by Skills.
        if skill.origin == "builtin":
            name = f"builtin-{skill.name}"
            description = f"{skill.name}: {skill.description}"
        elif skill.origin == "shared":
            assert skill.workspace_id is not None and source_workspace_ref is not None
            name = shared_skill_id(skill.workspace_id, skill.name)
            description = f"[shared:{source_workspace_ref}] {skill.name}: {skill.description}"
        else:
            name = personal_skill_id(skill.name)
            description = f"{skill.name}: {skill.description}"
        parsed = parse_skill_manifest(f"skills/{skill.name}/SKILL.md", data)
        header = yaml.safe_dump({"name": name, "description": description}, allow_unicode=True)
        body = (
            f"Source: {skill.path}\n"
            f"Resolve resource paths against that skill directory.\n\n{parsed.body}"
        )
        result[f"/skills/{name}/SKILL.md"] = f"---\n{header}---\n{body}".encode()
    return result


@dataclass
class SkillSnapshot:
    files: dict[str, bytes]

    @property
    def ref(self) -> WorkspaceRef:
        digest = hashlib.sha256(
            b"".join(path.encode() + data for path, data in sorted(self.files.items()))
        ).hexdigest()
        return WorkspaceRef(provider="openoctopus-skills", id=digest)

    async def working_dir(self) -> str:
        return "/"

    async def read_bytes(self, path: str) -> bytes:
        try:
            return self.files[path]
        except KeyError:
            raise FileNotFoundError(path) from None

    async def stat(self, path: str) -> FileEntry:
        data = self.files.get(path)
        directory = path in {"/", "/skills"} or any(
            key.startswith(path.rstrip("/") + "/") for key in self.files
        )
        if data is None and not directory:
            raise FileNotFoundError(path)
        return FileEntry(
            name=posixpath.basename(path),
            path=path,
            is_dir=directory,
            size=None if directory else len(data or b""),
        )

    async def list_dir(self, path: str) -> list[FileEntry]:
        prefix = path.rstrip("/") + "/"
        children = {
            prefix + key[len(prefix) :].split("/")[0] for key in self.files if key.startswith(prefix)
        }
        return [await self.stat(child) for child in sorted(children)]

    async def exists(self, path: str) -> bool:
        try:
            await self.stat(path)
        except FileNotFoundError:
            return False
        return True

    async def write_bytes(self, path: str, data: bytes) -> None:
        raise WorkspaceReadOnlyError("Skill snapshots are read-only")

    async def make_dir(self, path: str) -> None:
        raise WorkspaceReadOnlyError("Skill snapshots are read-only")

    async def remove(self, path: str) -> None:
        raise WorkspaceReadOnlyError("Skill snapshots are read-only")


class WorkspaceSkills(Skills[str]):
    def __init__(self) -> None:
        super().__init__("/skills", workspace=SkillSnapshot({}))

    async def for_run(self, ctx: RunContext[str]) -> AbstractCapability[str]:
        capability = Skills[str]("/skills", workspace=SkillSnapshot(active_run.get().skill_files))
        return await capability.for_run(ctx)
