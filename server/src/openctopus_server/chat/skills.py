"""Load workspace skill sources through the official deferred Skills capability."""

from __future__ import annotations

import hashlib
import posixpath
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import yaml
from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import WorkspaceRef
from pydantic_ai.workspaces import FileEntry, WorkspaceReadOnlyError
from pydantic_ai_harness.skills import Skills
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.chat.prompt import _load_shared_skills, _load_skills
from openctopus_server.chat.scope import active_run
from openctopus_server.services import acl
from openctopus_server.workspace.builtin_skills import get_builtin_skill_library
from openctopus_server.workspace.skills import (
    DEFAULT_SKILL_GROUP,
    MAX_PRELOAD_SKILLS,
    SKILL_COMPACT_GROUP_THRESHOLD,
    SkillCatalogEntry,
    SkillInfo,
    assign_skill_groups,
    parse_skill_manifest,
)

MAX_SKILL_TRANSFER_BYTES = 256 * 1024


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


def skill_identifier(skill: SkillInfo, *, workspace_ref: str | None = None) -> str:
    if skill.origin == "builtin":
        return f"builtin-{skill.name}"
    if skill.origin == "shared":
        assert skill.workspace_id is not None
        return shared_skill_id(skill.workspace_id, skill.name)
    return personal_skill_id(skill.name)


def _skill_harness_description(skill: SkillInfo, *, workspace_ref: str | None) -> str:
    if skill.origin == "builtin":
        return f"{skill.name}: {skill.description}"
    if skill.origin == "shared":
        assert workspace_ref is not None
        return f"[shared:{workspace_ref}] {skill.name}: {skill.description}"
    return f"{skill.name}: {skill.description}"


@dataclass(frozen=True, slots=True)
class SkillCatalog:
    entries: tuple[SkillCatalogEntry, ...]
    files: dict[str, bytes]


@dataclass(frozen=True, slots=True)
class SkillRunState:
    catalog: SkillCatalog
    compact: bool
    include: frozenset[str] | None
    loaded_ids: frozenset[str]
    preloaded_ids: frozenset[str]
    matched_mentions: tuple[tuple[str, str], ...]

    @property
    def entries(self) -> tuple[SkillCatalogEntry, ...]:
        return self.catalog.entries

    @property
    def files(self) -> dict[str, bytes]:
        return self.catalog.files


async def collect_skill_catalog(
    *,
    engine: AsyncEngine | None,
    workspace_service: Any | None,
    skills_cache: Any | None,
    user_id: UUID,
    session_scope: str = "personal",
    channel_binding_id: UUID | None = None,
    allow_personal_resources: bool = True,
) -> SkillCatalog:
    """Collect every conditional (non always-on) skill and build its run snapshot."""
    library = get_builtin_skill_library()
    definitions: list[tuple[SkillInfo, bytes, str | None]] = [
        (
            skill,
            library.read(skill.path.removeprefix("/builtin/"), max_bytes=MAX_SKILL_TRANSFER_BYTES),
            None,
        )
        for skill in library.skills
    ]
    if workspace_service is not None and skills_cache is not None:
        if session_scope != "channel":
            personal = await _load_skills(
                workspace_service, user_id=user_id, cache=skills_cache
            )
            for skill in personal:
                if not skill.always_on:
                    data = await workspace_service.read_personal_for_prompt(
                        user_id=user_id,
                        path=skill.path,
                        length=MAX_SKILL_TRANSFER_BYTES + 1,
                    )
                    if len(data) > MAX_SKILL_TRANSFER_BYTES:
                        raise ValueError("Skill exceeds the 256 KiB loading limit")
                    definitions.append((skill, data, None))

        read_shared = getattr(workspace_service, "read_shared_for_prompt", None)
        if callable(read_shared):
            if engine is None:
                raise RuntimeError("Shared skill loading requires a database engine")
            async with AsyncSession(engine, expire_on_commit=False) as db:
                workspace_pairs = await acl.list_accessible_workspaces(
                    db,
                    user_id=user_id,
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
                    workspace_service,
                    workspace_id=workspace.id,
                    workspace_ref=workspace_ref,
                    cache=skills_cache,
                )
                for skill in shared_skills:
                    if not skill.always_on:
                        data = await read_shared(
                            workspace_id=workspace.id,
                            path=f"skills/{skill.name}/SKILL.md",
                            length=MAX_SKILL_TRANSFER_BYTES + 1,
                        )
                        if len(data) > MAX_SKILL_TRANSFER_BYTES:
                            raise ValueError("Skill exceeds the 256 KiB loading limit")
                        definitions.append((skill, data, workspace_ref))

    grouped_skills = assign_skill_groups([skill for skill, _, _ in definitions])
    result_files: dict[str, bytes] = {}
    entries: list[SkillCatalogEntry] = []
    for (skill, data, source_ref), grouped_skill in zip(
        definitions, grouped_skills, strict=True
    ):
        # OO keeps the explicit source namespace, while Harness skill IDs use
        # the Agent Skills name grammar. Always-on product instructions remain
        # in the host prompt; conditional instructions are owned by Skills.
        name = skill_identifier(grouped_skill, workspace_ref=source_ref)
        description = _skill_harness_description(grouped_skill, workspace_ref=source_ref)
        parsed = parse_skill_manifest(f"skills/{grouped_skill.name}/SKILL.md", data)
        header = yaml.safe_dump({"name": name, "description": description}, allow_unicode=True)
        body = (
            f"Source: {grouped_skill.path}\n"
            "Resolve resource paths against that skill directory.\n\n"
            f"{parsed.body}"
        )
        result_files[f"/skills/{name}/SKILL.md"] = f"---\n{header}---\n{body}".encode()
        entries.append(
            SkillCatalogEntry(
                skill_id=name,
                name=grouped_skill.name,
                description=grouped_skill.description,
                group=grouped_skill.group or DEFAULT_SKILL_GROUP,
                path=grouped_skill.path,
                origin=grouped_skill.origin,
                workspace_id=grouped_skill.workspace_id,
            )
        )
    return SkillCatalog(entries=tuple(entries), files=result_files)


def match_skill_mentions(
    entries: Sequence[SkillCatalogEntry],
    mentions: Sequence[str],
    *,
    limit: int = MAX_PRELOAD_SKILLS,
) -> tuple[SkillCatalogEntry, ...]:
    """Match `@skill`, `@skill_id`, or `@group` mentions against catalog entries."""
    mention_set = {mention.strip().casefold() for mention in mentions if mention.strip()}
    if not mention_set:
        return ()
    matched: list[SkillCatalogEntry] = []
    seen: set[str] = set()
    for entry in entries:
        if (
            entry.name.casefold() in mention_set
            or entry.skill_id.casefold() in mention_set
            or entry.group.casefold() in mention_set
        ):
            if entry.skill_id not in seen:
                seen.add(entry.skill_id)
                matched.append(entry)
                if len(matched) >= max(1, limit):
                    break
    return tuple(matched)


def build_skill_run_state(
    catalog: SkillCatalog,
    *,
    loaded_ids: frozenset[str] = frozenset(),
    mentions: Sequence[str] = (),
) -> SkillRunState:
    workspace_entries = [
        entry for entry in catalog.entries if entry.origin != "builtin"
    ]
    compact = len(workspace_entries) > SKILL_COMPACT_GROUP_THRESHOLD
    available_ids = {entry.skill_id for entry in catalog.entries}
    builtin_ids = {
        entry.skill_id for entry in catalog.entries if entry.origin == "builtin"
    }
    valid_loaded = frozenset(
        skill_id for skill_id in loaded_ids if skill_id in available_ids
    )
    matched = match_skill_mentions(catalog.entries, mentions)
    preloaded = frozenset(entry.skill_id for entry in matched)
    include = (
        frozenset(builtin_ids | valid_loaded | preloaded) if compact else None
    )
    return SkillRunState(
        catalog=catalog,
        compact=compact,
        include=include,
        loaded_ids=valid_loaded,
        preloaded_ids=preloaded,
        matched_mentions=tuple((entry.name, entry.skill_id) for entry in matched),
    )


async def skill_sources() -> dict[str, bytes]:
    scope = active_run.get()
    assert scope.user_id is not None
    runtime = scope.runtime
    catalog = await collect_skill_catalog(
        engine=getattr(runtime, "engine", None),
        workspace_service=getattr(runtime, "workspace_service", None),
        skills_cache=getattr(runtime, "skills_cache", None),
        user_id=scope.user_id,
        session_scope=getattr(scope, "session_scope", "personal"),
        channel_binding_id=getattr(scope, "channel_binding_id", None),
        allow_personal_resources=getattr(scope, "allow_personal_resources", True),
    )
    return catalog.files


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
        run = active_run.get()
        snapshot = SkillSnapshot(run.skill_files)
        include = getattr(run, "skill_include", None)
        if include is None:
            capability = Skills[str]("/skills", workspace=snapshot)
        else:
            capability = Skills[str]("/skills", include=include, workspace=snapshot)
        return await capability.for_run(ctx)
