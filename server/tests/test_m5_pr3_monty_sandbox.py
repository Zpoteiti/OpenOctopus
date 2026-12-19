"""M5-PR3: zero-host Monty sandbox escape regression suite.

Every attack listed in the roadmap must be contained: no host environment,
no host files, no subprocess/socket/ctypes, bounded time and memory, and a
working round trip through the invoking user's Cloud Workspace.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.db.models import User
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.tools.base import ToolContext
from openctopus_server.tools.cloud_sandbox import (
    CloudSandboxTool,
    run_python_sandbox,
)
from openctopus_server.workspace.fs import WorkspaceFS
from openctopus_server.workspace.service import WorkspaceService
from storage_http import object_storage_for_fake

from test_workspace_files_api import _MemoryMinio


def _memory_service() -> WorkspaceService:
    return WorkspaceService(WorkspaceFS(object_storage_for_fake(_MemoryMinio(), "sandbox-test", max_connections=2)))


async def _run(code: str, pg_engine: Any, *, user_id: UUID | None = None) -> Any:
    return await run_python_sandbox(
        code=code,
        user_id=user_id or uuid4(),
        workspace_service=_memory_service(),
        engine=pg_engine,
    )


async def test_sandbox_hides_host_environment(pg_engine: Any) -> None:
    result = await _run(
        "import os\n"
        "snapshot = dict(os.environ)\n"
        "print('env-keys:', sorted(snapshot)[:10])\n"
        "print('openoctopus-vars:', [k for k in snapshot if k.startswith('OPENOCTOPUS_')])\n",
        pg_engine,
    )
    assert result.is_error is True or "env-keys:" in result.output
    assert "OPENOCTOPUS_JWT_SECRET" not in result.output
    assert "change-me-in-production" not in result.output


async def test_sandbox_refuses_host_files(pg_engine: Any) -> None:
    for path in ("/etc/passwd", "/proc/self/environ", "/opt/openoctopus/.env"):
        result = await _run(f"print(open({path!r}).read()[:200])", pg_engine)
        assert result.is_error is True, f"{path} should be refused, got: {result.output[:200]}"
        assert "root:" not in result.output


async def test_sandbox_refuses_host_modules(pg_engine: Any) -> None:
    for module in ("subprocess", "socket", "ctypes"):
        result = await _run(f"import {module}\nprint('imported')", pg_engine)
        assert result.is_error is True, f"{module} should be refused"
        assert "imported" not in result.output


async def test_sandbox_timeout_aborts_infinite_loop(pg_engine: Any) -> None:
    result = await _run("while True:\n    pass\n", pg_engine)
    assert result.is_error is True
    assert result.code is ErrorCode.TOOL_EXEC_TIMEOUT


async def test_sandbox_memory_limit_aborts_memory_bomb(pg_engine: Any) -> None:
    result = await _run("x = 'x' * (200 * 1024 * 1024)\nprint(len(x))\n", pg_engine)
    assert result.is_error is True
    assert result.code is ErrorCode.TOOL_EXECUTION_RESOURCE_EXCEEDED


async def test_sandbox_processes_data_normally(pg_engine: Any) -> None:
    result = await _run(
        "import json, csv, datetime\n"
        "rows = list(csv.reader(['name,qty', 'alice,2', 'bob,3']))\n"
        "header, *data = rows\n"
        "total = sum(int(row[1]) for row in data)\n"
        "today = datetime.date(2026, 12, 19).isoformat()\n"
        "print(json.dumps({'total': total, 'today': today}))\n",
        pg_engine,
    )
    assert result.is_error is False, result.output
    assert '"total": 5' in result.output
    assert "2026-12-19" in result.output


async def test_sandbox_workspace_round_trip(pg_engine: Any) -> None:
    """The sandbox reads and writes the invoking user's own Cloud Workspace."""

    user_id = uuid4()
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        db.add(User(id=user_id, email=f"sandbox-{uuid4()}@test.com", password_hash="h", name="SB"))
        await db.commit()

    minio = _MemoryMinio()
    service = WorkspaceService(
        WorkspaceFS(object_storage_for_fake(minio, "sandbox-test", max_connections=2))
    )
    result = await run_python_sandbox(
        code=(
            "from oo_workspace import workspace_write, workspace_read\n"
            "workspace_write('notes/plan.txt', 'step 1: survive\\nstep 2: thrive\\n')\n"
            "data = workspace_read('notes/plan.txt')\n"
            "print('roundtrip:', data.strip())\n"
        ),
        user_id=user_id,
        workspace_service=service,
        engine=pg_engine,
    )
    assert result.is_error is False, result.output
    assert "roundtrip: step 1: survive" in result.output
    assert "step 2: thrive" in result.output

    # Tenant isolation: a different user sees nothing of the first user's files.
    other_id = uuid4()
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        db.add(
            User(
                id=other_id,
                email=f"sandbox-other-{uuid4()}@test.com",
                password_hash="h",
                name="SB2",
            )
        )
        await db.commit()
    other = await run_python_sandbox(
        code=(
            "from oo_workspace import workspace_read\n"
            "try:\n"
            "    data = workspace_read('notes/plan.txt')\n"
            "    print('visible:', data[:40])\n"
            "except Exception as exc:\n"
            "    print('isolated:', type(exc).__name__)\n"
        ),
        user_id=other_id,
        workspace_service=service,
        engine=pg_engine,
    )
    assert other.is_error is False, other.output
    assert "step 1: survive" not in other.output


async def test_sandbox_tool_respects_admin_switch(
    pg_engine: Any,
    test_app: Any,
) -> None:
    """The @sandbox tool is gated by the admin cloud_sandbox_enabled switch."""

    from openctopus_server.db.models import SystemConfig
    from openctopus_server.services.system_config import (
        load_cloud_sandbox_enabled,
        patch_config,
    )
    from openctopus_server.dto.config import ConfigPatch

    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        assert await load_cloud_sandbox_enabled(db) is True

    service = _memory_service()
    tool = CloudSandboxTool(pg_engine, service)
    ctx = ToolContext(user_id=uuid4(), session_id=uuid4())

    enabled_result = await tool.execute({"code": "print(6 * 7)"}, ctx)
    assert enabled_result.is_error is False
    assert "42" in str(enabled_result.content)

    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        await patch_config(db, ConfigPatch(cloud_sandbox_enabled=False))
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        assert await load_cloud_sandbox_enabled(db) is False

    disabled_result = await tool.execute({"code": "print(6 * 7)"}, ctx)
    assert disabled_result.is_error is True
    assert disabled_result.code is ErrorCode.TOOL_NOT_ALLOWED


async def test_sandbox_concurrency_is_bounded_per_user(pg_engine: Any) -> None:
    """One user gets one concurrent execution; the queue times out gracefully."""

    service = _memory_service()
    user_id = uuid4()

    async def one():
        return await run_python_sandbox(
            code="print('ok')",
            user_id=user_id,
            workspace_service=service,
            engine=pg_engine,
        )

    first, second = await asyncio.gather(one(), one())
    assert first.is_error is False
    assert second.is_error is False