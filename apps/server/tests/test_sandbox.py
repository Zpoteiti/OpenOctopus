"""Unit tests for the OpenSandbox ``BaseSandbox`` adapter and S3 cloud sync."""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from ovo_server.agent.composite import CloudBackend
from ovo_server.agent.sandbox import (
    SANDBOX_WORKSPACE_DIR,
    OpenSandboxBackend,
    create_sandbox,
    resolve_sandbox_path,
)
from ovo_server.core.config import Settings


class _FakeFiles:
    def __init__(self) -> None:
        self.dirs: list[str] = []
        self.store: dict[str, bytes] = {}

    async def create_directories(self, entries: list[Any]) -> None:
        for entry in entries:
            self.dirs.append(str(entry.path))

    async def write_file(self, path: str, data: bytes | str) -> None:
        self.store[path] = data if isinstance(data, bytes) else data.encode("utf-8")

    async def read_bytes(self, path: str) -> bytes:
        if path not in self.store:
            raise FileNotFoundError(f"file not found: {path}")
        return self.store[path]


class _FakeCommands:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.next_result: Any = SimpleNamespace(
            exit_code=0,
            logs=SimpleNamespace(stdout=[SimpleNamespace(text="ok\n")], stderr=[]),
            error=None,
        )

    async def run(self, command: str, *, opts: Any = None) -> Any:
        self.calls.append((command, opts))
        return self.next_result


class _FakeRemoteSandbox:
    def __init__(self) -> None:
        self.files = _FakeFiles()
        self.commands = _FakeCommands()
        self.killed = False
        self.closed = False

    async def kill(self) -> None:
        self.killed = True

    async def close(self) -> None:
        self.closed = True


def test_create_sandbox_returns_none_when_domain_unset() -> None:
    settings = Settings(opensandbox_domain="")
    assert create_sandbox("tenant-1", settings) is None


def test_create_sandbox_returns_backend_when_domain_set() -> None:
    settings = Settings(
        opensandbox_domain="sandbox.internal:8080",
        opensandbox_api_key="secret-key",
    )
    sbx = create_sandbox("tenant-1", settings)
    assert isinstance(sbx, OpenSandboxBackend)
    assert sbx.id.startswith("opensandbox-tenant-1-")


def test_connection_config_sets_proxy_and_api_key_header() -> None:
    settings = Settings(
        opensandbox_domain="10.0.0.5:8080",
        opensandbox_api_key="my-sandbox-key",
        opensandbox_protocol="https",
        opensandbox_use_server_proxy=True,
        sandbox_timeout_seconds=45,
    )
    sbx = OpenSandboxBackend(tenant_id="tenant-1", settings=settings)
    cfg = sbx._build_connection_config()
    assert cfg.domain == "10.0.0.5:8080"
    assert cfg.protocol == "https"
    assert cfg.api_key == "my-sandbox-key"
    assert cfg.use_server_proxy is True
    assert cfg.headers.get("OPEN-SANDBOX-API-KEY") == "my-sandbox-key"
    assert cfg.request_timeout == timedelta(seconds=55)


def test_resolve_sandbox_path_stays_inside_workspace() -> None:
    assert resolve_sandbox_path("") == SANDBOX_WORKSPACE_DIR
    assert resolve_sandbox_path("/workspace") == "/workspace"
    assert resolve_sandbox_path("/workspace/foo/bar.py") == "/workspace/foo/bar.py"
    assert resolve_sandbox_path("foo/bar.py") == "/workspace/foo/bar.py"
    assert resolve_sandbox_path("/foo/bar.py") == "/workspace/foo/bar.py"

    with pytest.raises(ValueError, match="escapes the workspace"):
        resolve_sandbox_path("/workspace/../etc/passwd")
    with pytest.raises(ValueError, match="escapes the workspace"):
        resolve_sandbox_path("../../etc/passwd")


async def test_lazy_create_execute_and_aclose() -> None:
    fake = _FakeRemoteSandbox()
    fake.commands.next_result = SimpleNamespace(
        exit_code=0,
        logs=SimpleNamespace(
            stdout=[SimpleNamespace(text="hello world\n")],
            stderr=[SimpleNamespace(text="warn\n")],
        ),
        error=None,
    )
    settings = Settings(
        opensandbox_domain="127.0.0.1:8080",
        opensandbox_image="python:3.12-slim",
        opensandbox_ttl_seconds=300,
        sandbox_timeout_seconds=30,
    )
    sbx = OpenSandboxBackend(tenant_id="tenant-abc", settings=settings)

    with patch(
        "ovo_server.agent.sandbox.Sandbox.create", new=AsyncMock(return_value=fake)
    ) as mock_create:
        res = await sbx.aexecute("python3 hello.py", timeout=15)
        assert mock_create.await_count == 1
        assert "/workspace" in fake.files.dirs
        assert res.exit_code == 0
        assert "hello world" in res.output
        assert "warn" in res.output

        cmd, opts = fake.commands.calls[0]
        assert cmd == "python3 hello.py"
        assert opts.working_directory == "/workspace"
        assert opts.timeout == timedelta(seconds=15)

        # Second call reuses the same container instead of creating a new one.
        await sbx.aexecute("echo second")
        assert mock_create.await_count == 1

    await sbx.aclose()
    assert fake.killed is True
    assert fake.closed is True


async def test_execute_caps_timeout_and_formats_errors() -> None:
    fake = _FakeRemoteSandbox()
    fake.commands.next_result = SimpleNamespace(
        exit_code=None,
        logs=SimpleNamespace(stdout=[], stderr=[]),
        error=SimpleNamespace(
            name="TimeoutError", value="command timed out", traceback=[], exit_code=124
        ),
    )
    settings = Settings(opensandbox_domain="127.0.0.1:8080", sandbox_timeout_seconds=20)
    sbx = OpenSandboxBackend(tenant_id="tenant-abc", settings=settings, sandbox=fake)

    res = await sbx.aexecute("sleep 999", timeout=999)
    assert res.exit_code == 124
    assert "TimeoutError: command timed out" in res.output
    _, opts = fake.commands.calls[0]
    assert opts.timeout == timedelta(seconds=20)


async def test_upload_and_download_roundtrip_and_errors() -> None:
    fake = _FakeRemoteSandbox()
    settings = Settings(opensandbox_domain="127.0.0.1:8080")
    sbx = OpenSandboxBackend(tenant_id="tenant-abc", settings=settings, sandbox=fake)

    up = await sbx.aupload_files(
        [
            ("/workspace/sub/hello.py", b"print('hi')\n"),
            ("../../escape.txt", b"nope"),
        ]
    )
    assert up[0].error is None
    assert up[1].error is not None and "escapes" in up[1].error
    assert "/workspace/sub" in fake.files.dirs
    assert fake.files.store["/workspace/sub/hello.py"] == b"print('hi')\n"

    dl = await sbx.adownload_files(
        ["/workspace/sub/hello.py", "/workspace/missing.txt", "../escape.txt"]
    )
    assert dl[0].error is None
    assert dl[0].content == b"print('hi')\n"
    assert dl[1].content is None
    assert dl[1].error == "file_not_found"
    assert dl[2].content is None
    assert dl[2].error is not None and "escapes" in dl[2].error


async def test_cloud_backend_gracefully_disables_execute_when_unconfigured() -> None:
    settings = Settings(opensandbox_domain="")
    backend = CloudBackend(team_id=uuid.uuid4(), settings=settings, sandbox=None)
    res = await backend.aexecute("echo hi")
    assert res.exit_code == 1
    assert "OVO_OPENSANDBOX_DOMAIN" in res.output
    await backend.aclose()


async def test_unreachable_sandbox_returns_clear_no_retry_hint_and_short_circuits() -> None:
    settings = Settings(opensandbox_domain="sandbox.helloovo.com", opensandbox_protocol="https")
    sbx = OpenSandboxBackend(tenant_id="tenant-abc", settings=settings)

    with patch(
        "ovo_server.agent.sandbox.Sandbox.create",
        new=AsyncMock(side_effect=ConnectionError("502 Bad Gateway")),
    ) as mock_create:
        first = await sbx.aexecute("python3 -V")
        assert first.exit_code == 1
        assert "temporarily unavailable" in first.output
        assert "Do NOT retry cloud `execute`" in first.output
        assert sbx.is_unavailable is True
        assert mock_create.await_count == 1

        # Second call in the same run short-circuits immediately without hitting network again.
        second = await sbx.aexecute("echo hi")
        assert second.exit_code == 1
        assert "temporarily unavailable" in second.output
        assert mock_create.await_count == 1


async def test_cloud_backend_short_circuits_s3_sync_when_sandbox_offline() -> None:
    settings = Settings(opensandbox_domain="sandbox.helloovo.com", opensandbox_protocol="https")
    sbx = OpenSandboxBackend(tenant_id="tenant-abc", settings=settings)
    backend = CloudBackend(team_id=uuid.uuid4(), settings=settings, sandbox=sbx)

    with (
        patch(
            "ovo_server.agent.sandbox.Sandbox.create",
            new=AsyncMock(side_effect=TimeoutError("host offline")),
        ),
        patch(
            "ovo_server.services.cloud_workspace.hydrate_workspace_from_s3",
            new=AsyncMock(),
        ) as mock_hydrate,
    ):
        res = await backend.aexecute("ls -la")
        assert res.exit_code == 1
        assert "temporarily unavailable" in res.output
        assert "Do NOT retry cloud `execute`" in res.output
        assert mock_hydrate.await_count == 0
