"""Tests for Team Shared Skills storage, caching, prompt injection, and DBOS step loading."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.chat.prompt import build_system_prompt
from openctopus_server.chat.scope import active_run
from openctopus_server.chat.skills import shared_skill_id, skill_sources
from openctopus_server.db.models import Session, User, Workspace, WorkspaceMember
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import WorkspaceError
from openctopus_server.workspace.fs import DirectoryEntry, DirectoryPage, FileMetadata, WorkspaceFS
from openctopus_server.workspace.service import WorkspaceService
from openctopus_server.workspace.skills import SkillInfo, SkillsCache


@asynccontextmanager
async def _slot():  # type: ignore[no-untyped-def]
    yield


class _DualPromptWorkspace:
    def __init__(
        self,
        *,
        personal: dict[str, bytes] | None = None,
        shared: dict[UUID, dict[str, bytes]] | None = None,
    ) -> None:
        self.personal = personal or {}
        self.shared = shared or {}

    async def read_personal_for_prompt(
        self,
        *,
        user_id: UUID,
        path: str,
        offset: int = 0,
        length: int = 0,
    ) -> bytes:
        del user_id, offset
        if path not in self.personal:
            raise WorkspaceError(ErrorCode.WORKSPACE_NOT_FOUND, "missing")
        data = self.personal[path]
        return data[:length] if length else data

    async def list_personal_for_prompt(
        self,
        *,
        user_id: UUID,
        path: str,
        limit: int,
        offset: int = 0,
        include_noise_directories: bool = False,
        scan_limit: int = 10_000,
    ) -> DirectoryPage:
        del user_id, include_noise_directories, scan_limit
        return _list_skills_map(self.personal, path=path, limit=limit, offset=offset)

    async def read_shared_for_prompt(
        self,
        *,
        workspace_id: UUID,
        path: str,
        offset: int = 0,
        length: int = 0,
    ) -> bytes:
        del offset
        files = self.shared.get(workspace_id, {})
        if path not in files:
            raise WorkspaceError(ErrorCode.WORKSPACE_NOT_FOUND, "missing")
        data = files[path]
        return data[:length] if length else data

    async def list_shared_for_prompt(
        self,
        *,
        workspace_id: UUID,
        path: str,
        limit: int,
        offset: int = 0,
        include_noise_directories: bool = False,
        scan_limit: int = 10_000,
    ) -> DirectoryPage:
        del include_noise_directories, scan_limit
        files = self.shared.get(workspace_id, {})
        return _list_skills_map(files, path=path, limit=limit, offset=offset)


def _list_skills_map(
    files: dict[str, bytes], *, path: str, limit: int, offset: int
) -> DirectoryPage:
    assert path == "skills"
    names = sorted(
        {file_path.split("/")[1] for file_path in files if file_path.startswith("skills/")}
    )
    if not names:
        raise WorkspaceError(ErrorCode.WORKSPACE_NOT_FOUND, "missing")
    entries = [DirectoryEntry(path=f"skills/{name}", is_directory=True, size=None) for name in names]
    items = tuple(entries[offset : offset + limit])
    return DirectoryPage(
        items=items,
        next_offset=offset + limit if len(entries) > offset + limit else None,
        truncated=False,
    )


def test_skills_cache_isolates_personal_and_shared_scopes() -> None:
    cache = SkillsCache()
    user_id = uuid4()
    workspace_id = uuid4()
    personal_skill = SkillInfo(
        name="p",
        description="personal",
        always_on=False,
        body="",
        path="skills/p/SKILL.md",
        origin="personal",
    )
    shared_skill = SkillInfo(
        name="s",
        description="shared",
        always_on=False,
        body="",
        path="/team@12345678/skills/s/SKILL.md",
        origin="shared",
        workspace_id=workspace_id,
    )

    cache.put(user_id, (personal_skill,))
    cache.put(("shared", workspace_id), (shared_skill,))
    assert cache.get(user_id) == (personal_skill,)
    assert cache.get(("personal", user_id)) == (personal_skill,)
    assert cache.get(("shared", workspace_id)) == (shared_skill,)

    cache.invalidate(("shared", workspace_id))
    assert cache.get(user_id) == (personal_skill,)
    assert cache.get(("shared", workspace_id)) is None


@pytest.mark.asyncio
async def test_workspace_service_validates_and_invalidates_shared_skill_writes(
    pg_engine: AsyncEngine,
) -> None:
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        user = User(
            id=uuid4(),
            email=f"skill-owner-{uuid4().hex[:8]}@test.com",
            password_hash="hash",
            name="Owner",
        )
        ws = Workspace(
            id=uuid4(),
            name="team",
            suffix="1234abcd",
            quota_bytes=10_000_000,
            created_by=user.id,
        )
        db.add(user)
        await db.flush()
        db.add(ws)
        await db.flush()
        db.add(WorkspaceMember(workspace_id=ws.id, user_id=user.id))
        await db.commit()

        fs = AsyncMock(spec=WorkspaceFS)
        fs.materialization_slot = Mock(side_effect=_slot)
        fs.file_operation_slot = Mock(side_effect=_slot)
        fs.write_collected_upload = AsyncMock(
            return_value=FileMetadata(
                size=64,
                etag="etag-1",
                created=True,
            )
        )
        cache = SkillsCache()
        service = WorkspaceService(fs, skills_cache=cache)
        cache.put(user.id, ())
        cache.put(("shared", ws.id), ())

        shared_path = "/team@1234abcd/skills/release/SKILL.md"
        with pytest.raises(WorkspaceError) as exc_info:
            await service.write(
                db,
                user_id=user.id,
                path=shared_path,
                data=b"not valid frontmatter",
            )
        assert exc_info.value.code is ErrorCode.WORKSPACE_INVALID_SKILL_FORMAT
        fs.write_collected_upload.assert_not_awaited()

        valid_skill = (
            b"---\n"
            b"name: release\n"
            b"description: Release checklist\n"
            b"always_on: false\n"
            b"---\n"
            b"Run release steps.\n"
        )
        await service.write(db, user_id=user.id, path=shared_path, data=valid_skill)
        fs.write_collected_upload.assert_awaited_once()
        assert cache.get(("shared", ws.id)) is None
        assert cache.get(("personal", user.id)) == ()


@pytest.mark.asyncio
async def test_build_system_prompt_and_skill_sources_include_only_member_shared_skills(
    pg_engine: AsyncEngine,
) -> None:
    user = User(
        id=uuid4(),
        email=f"member-{uuid4().hex[:8]}@test.com",
        password_hash="hash",
        name="Alice",
    )
    member_ws = Workspace(
        id=uuid4(),
        name="alpha",
        suffix="aaaa1111",
        quota_bytes=10_000_000,
        created_by=user.id,
    )
    other_ws = Workspace(
        id=uuid4(),
        name="secret",
        suffix="bbbb2222",
        quota_bytes=10_000_000,
        created_by=None,
    )
    session = Session(
        id=uuid4(),
        user_id=user.id,
        session_key=f"web:{uuid4().hex}",
        channel="web",
        chat_id="web",
        title="Test",
    )

    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        db.add(user)
        await db.flush()
        db.add_all([member_ws, other_ws])
        await db.flush()
        db.add_all(
            [
                WorkspaceMember(workspace_id=member_ws.id, user_id=user.id),
                session,
            ]
        )
        await db.commit()

        workspace_service = _DualPromptWorkspace(
            personal={
                "skills/personal-rule/SKILL.md": (
                    b"---\nname: personal-rule\ndescription: Personal\nalways_on: true\n---\n"
                    b"Personal always-on instructions.\n"
                )
            },
            shared={
                member_ws.id: {
                    "skills/team-always/SKILL.md": (
                        b"---\nname: team-always\ndescription: Team rule\nalways_on: true\n---\n"
                        b"Always follow team conventions.\n"
                    ),
                    "skills/team-deploy/SKILL.md": (
                        b"---\nname: team-deploy\ndescription: Deploy workflow\n"
                        b"always_on: false\n---\n"
                        b"Deploy to staging first.\n"
                    ),
                },
                other_ws.id: {
                    "skills/leaked/SKILL.md": (
                        b"---\nname: leaked\ndescription: Should not load\nalways_on: true\n---\n"
                        b"SECRET_LEAK\n"
                    )
                },
            },
        )
        cache = SkillsCache()
        prompt = await build_system_prompt(
            db,
            session=session,
            user=user,
            workspace_service=workspace_service,
            skills_cache=cache,
        )

    assert "Personal always-on instructions." in prompt
    assert "### team-always (always-on, shared)" in prompt
    assert "Always follow team conventions." in prompt
    assert "team-deploy" not in prompt
    assert "SECRET_LEAK" not in prompt

    fake_run = SimpleNamespace(
        user_id=user.id,
        runtime=SimpleNamespace(
            engine=pg_engine,
            workspace_service=workspace_service,
            skills_cache=cache,
        ),
    )
    token = active_run.set(fake_run)  # type: ignore[arg-type]
    try:
        mounted = await skill_sources()
    finally:
        active_run.reset(token)

    expected_key = f"/skills/{shared_skill_id(member_ws.id, 'team-deploy')}/SKILL.md"
    assert expected_key in mounted
    content = mounted[expected_key].decode("utf-8")
    assert "Source: /alpha@aaaa1111/skills/team-deploy/SKILL.md" in content
    assert "Deploy to staging first." in content
    assert "SECRET_LEAK" not in str(mounted)
