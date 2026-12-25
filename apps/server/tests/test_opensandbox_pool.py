"""Unit tests for P1 OpenSandbox warm pooling, LRU eviction, TTL renewal, and volumes."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from ovo_server.agent.composite import _LIST_REMOTE_WORKSPACE_CMD
from ovo_server.agent.sandbox import (
    SANDBOX_WORKSPACE_DIR,
    OpenSandboxBackend,
    SandboxPool,
    build_workspace_volumes,
    create_sandbox,
    reset_sandbox_pool,
    safe_tenant_subpath,
)
from ovo_server.core.config import Settings


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeRemote:
    def __init__(self, label: str, *, fail_renew: bool = False) -> None:
        self.label = label
        self.fail_renew = fail_renew
        self.killed = False
        self.closed = False
        self.renew_calls: list[timedelta] = []
        self.files = SimpleNamespace(
            create_directories=AsyncMock(),
            write_file=AsyncMock(),
            read_bytes=AsyncMock(return_value=b""),
        )
        self.commands = SimpleNamespace(
            run=AsyncMock(
                return_value=SimpleNamespace(
                    exit_code=0,
                    logs=SimpleNamespace(stdout=[SimpleNamespace(text=f"{label}\n")], stderr=[]),
                    error=None,
                )
            )
        )

    async def renew(self, timeout: timedelta) -> None:
        if self.fail_renew:
            raise RuntimeError("sandbox expired")
        self.renew_calls.append(timeout)

    async def kill(self) -> None:
        self.killed = True

    async def close(self) -> None:
        self.closed = True


def test_safe_tenant_subpath_sanitizes_traversal() -> None:
    assert safe_tenant_subpath("team-123") == "team-123"
    assert safe_tenant_subpath("../../etc/passwd").startswith("etc_passwd-")
    assert safe_tenant_subpath("   ") == "default"
    assert safe_tenant_subpath("team/with spaces").startswith("team_with_spaces-")
    # Distinct raw inputs that sanitize identically must not collide.
    assert safe_tenant_subpath("team/a") != safe_tenant_subpath("team a")


def test_build_workspace_volumes_only_when_root_configured() -> None:
    assert build_workspace_volumes("team-1", Settings(opensandbox_workspace_root="")) is None

    vols = build_workspace_volumes(
        "team-abc",
        Settings(opensandbox_workspace_root="/var/lib/ovo/sandboxes"),
    )
    assert vols is not None and len(vols) == 1
    vol = vols[0]
    assert vol.name == "workspace"
    assert vol.host is not None and vol.host.path == "/var/lib/ovo/sandboxes"
    assert vol.mount_path == SANDBOX_WORKSPACE_DIR
    assert vol.sub_path == "team-abc"


async def test_pool_reuses_warm_container_and_passes_workspace_volume() -> None:
    clock = _FakeClock()
    pool = reset_sandbox_pool(clock=clock)
    settings = Settings(
        opensandbox_domain="sandbox.internal:8080",
        opensandbox_workspace_root="/data/sandboxes",
        opensandbox_ttl_seconds=600,
        opensandbox_max_active=4,
    )
    first_remote = _FakeRemote("sbx-1")

    with patch(
        "ovo_server.agent.sandbox.Sandbox.create",
        new=AsyncMock(return_value=first_remote),
    ) as mock_create:
        run1 = create_sandbox("team-1", settings)
        assert isinstance(run1, OpenSandboxBackend)
        res1 = await run1.aexecute("echo 1")
        assert res1.exit_code == 0
        assert mock_create.await_count == 1
        # Volume was passed to Sandbox.create
        _, kwargs = mock_create.call_args
        assert "volumes" in kwargs and len(kwargs["volumes"]) == 1
        assert kwargs["volumes"][0].sub_path == "team-1"

        # Closing run1 releases the container back to the pool without killing it.
        await run1.aclose()
        assert first_remote.killed is False
        assert pool.size == 1

        # Advance past TTL/3 so reuse triggers a TTL renewal.
        clock.advance(250)
        run2 = create_sandbox("team-1", settings)
        assert isinstance(run2, OpenSandboxBackend)
        res2 = await run2.aexecute("echo 2")
        assert res2.exit_code == 0
        assert mock_create.await_count == 1  # Reused!
        assert first_remote.renew_calls == [timedelta(seconds=600)]
        await run2.aclose()

    await pool.shutdown()
    assert first_remote.killed is True
    assert first_remote.closed is True
    assert pool.size == 0


async def test_pool_recreates_when_idle_ttl_expires_or_renew_fails() -> None:
    clock = _FakeClock()
    pool = SandboxPool(clock=clock)
    settings = Settings(
        opensandbox_domain="sandbox.internal:8080",
        opensandbox_ttl_seconds=120,
        opensandbox_max_active=4,
    )
    r1 = _FakeRemote("sbx-1")
    r2 = _FakeRemote("sbx-2", fail_renew=True)
    r3 = _FakeRemote("sbx-3")

    with patch(
        "ovo_server.agent.sandbox.Sandbox.create",
        new=AsyncMock(side_effect=[r1, r2, r3]),
    ) as mock_create:
        b1 = OpenSandboxBackend(tenant_id="t1", settings=settings, pool=pool)
        await b1.aexecute("echo 1")
        await b1.aclose()

        # Exceed TTL -> r1 should be reaped and r2 created.
        clock.advance(130)
        b2 = OpenSandboxBackend(tenant_id="t1", settings=settings, pool=pool)
        await b2.aexecute("echo 2")
        assert r1.killed is True
        assert mock_create.await_count == 2
        await b2.aclose()

        # Advance past TTL/3 -> r2.renew raises -> r2 evicted and r3 created.
        clock.advance(50)
        b3 = OpenSandboxBackend(tenant_id="t1", settings=settings, pool=pool)
        await b3.aexecute("echo 3")
        assert r2.killed is True
        assert mock_create.await_count == 3
        await b3.aclose()

    await pool.shutdown()


async def test_pool_enforces_max_active_via_lru_eviction_and_capacity_guard() -> None:
    clock = _FakeClock()
    pool = SandboxPool(clock=clock)
    settings = Settings(
        opensandbox_domain="sandbox.internal:8080",
        opensandbox_ttl_seconds=600,
        opensandbox_max_active=2,
    )
    r1, r2, r3 = _FakeRemote("r1"), _FakeRemote("r2"), _FakeRemote("r3")

    with patch(
        "ovo_server.agent.sandbox.Sandbox.create",
        new=AsyncMock(side_effect=[r1, r2, r3]),
    ):
        b1 = OpenSandboxBackend(tenant_id="t1", settings=settings, pool=pool)
        await b1.aexecute("echo 1")
        await b1.aclose()

        clock.advance(10)
        b2 = OpenSandboxBackend(tenant_id="t2", settings=settings, pool=pool)
        await b2.aexecute("echo 2")
        await b2.aclose()

        # Pool is full (2/2). Acquiring t3 evicts LRU idle t1 (r1).
        clock.advance(10)
        b3 = OpenSandboxBackend(tenant_id="t3", settings=settings, pool=pool)
        await b3.aexecute("echo 3")
        assert r1.killed is True
        assert r2.killed is False
        assert pool.size == 2

        # Hold both t2 and t3 active -> t4 hits capacity and gets graceful unavailable message.
        b2_active = OpenSandboxBackend(tenant_id="t2", settings=settings, pool=pool)
        await b2_active.aexecute("echo 2b")

        b4 = OpenSandboxBackend(tenant_id="t4", settings=settings, pool=pool)
        res4 = await b4.aexecute("echo 4")
        assert res4.exit_code == 1
        assert "at capacity" in res4.output

        await b3.aclose()
        await b2_active.aclose()

    await pool.shutdown()


def test_remote_workspace_list_command_skips_cache_and_dep_dirs(tmp_path: Any) -> None:
    """Verify the remote walk script omits node_modules/.venv/__pycache__/.git."""
    import json
    import subprocess

    (tmp_path / "app.py").write_text("print(1)\n")
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "node_modules" / "pkg" / "index.js").write_text("x")
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv" / "bin" / "python").write_text("x")
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "app.cpython-312.pyc").write_text("x")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref")

    cmd = _LIST_REMOTE_WORKSPACE_CMD.replace('root="/workspace"', f'root="{tmp_path}"')
    proc = subprocess.run(cmd, shell=True, check=True, capture_output=True, text=True)
    files = json.loads(proc.stdout.strip())
    assert files == ["app.py"]
