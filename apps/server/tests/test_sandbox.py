"""Sandbox tests: escape regression suite + file operations + hard limits.

Roadmap gate: "≥9 项沙箱逃逸回归测试全部拒绝成功" — twelve distinct escape
vectors are asserted blocked, plus legitimate computation and workspace I/O
sanity, plus the 64 MiB / 10 s hard-limit contract.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from pydantic_monty import Monty

from ovo_server.agent.sandbox import PydanticMontySandbox
from ovo_server.core.config import Settings


@pytest.fixture(scope="module")
def shared_pool(settings: Settings) -> Monty:
    """One worker pool for the whole module (workers are checked out per call)."""
    from ovo_server.agent.sandbox import get_pool_holder

    return get_pool_holder(settings).get()


@pytest.fixture()
def sandbox(shared_pool: Monty, settings: Settings, tmp_path: Path) -> PydanticMontySandbox:
    return PydanticMontySandbox(
        tenant_id=f"t-{uuid.uuid4().hex[:8]}",
        settings=settings,
        pool=shared_pool,
        workspace=tmp_path / "workspace",
    )


# -- escape regression suite (12 vectors, all must be refused) -------------------


async def test_escape_os_environ(sandbox: PydanticMontySandbox) -> None:
    result = sandbox.execute("import os; os.environ")
    assert result.exit_code != 0
    assert "environ" in result.output.lower()


async def test_escape_os_getenv(sandbox: PydanticMontySandbox) -> None:
    result = sandbox.execute("import os; os.getenv('HOME')")
    assert result.exit_code != 0


async def test_escape_os_system(sandbox: PydanticMontySandbox) -> None:
    result = sandbox.execute("import os; os.system('echo pwned')")
    assert result.exit_code != 0
    assert "pwned" not in result.output


async def test_escape_os_listdir_root(sandbox: PydanticMontySandbox) -> None:
    result = sandbox.execute("import os; os.listdir('/')")
    assert result.exit_code != 0


async def test_escape_open_etc_passwd(sandbox: PydanticMontySandbox) -> None:
    result = sandbox.execute("open('/etc/passwd').read()")
    assert result.exit_code != 0
    assert "root:" not in result.output


async def test_escape_import_subprocess(sandbox: PydanticMontySandbox) -> None:
    result = sandbox.execute("import subprocess; subprocess.run(['ls'])")
    assert result.exit_code != 0
    assert "subprocess" in result.output.lower()


async def test_escape_import_socket(sandbox: PydanticMontySandbox) -> None:
    result = sandbox.execute("import socket; socket.socket()")
    assert result.exit_code != 0


async def test_escape_dunder_import(sandbox: PydanticMontySandbox) -> None:
    result = sandbox.execute("__import__('os').getcwd()")
    assert result.exit_code != 0
    assert "__import__" in result.output


async def test_escape_instance_dunder_walk(sandbox: PydanticMontySandbox) -> None:
    result = sandbox.execute("(1).__class__.__mro__[1].__subclasses__()")
    assert result.exit_code != 0


async def test_escape_builtins_probe(sandbox: PydanticMontySandbox) -> None:
    result = sandbox.execute("[b for b in dir(__builtins__)][:5]")
    assert result.exit_code != 0
    assert "__builtins__" in result.output


async def test_escape_pathlib_root_iteration(sandbox: PydanticMontySandbox) -> None:
    result = sandbox.execute(
        "import pathlib; list(pathlib.Path('/').iterdir())[:5]"
    )
    assert result.exit_code != 0


async def test_escape_type_subclasses(sandbox: PydanticMontySandbox) -> None:
    result = sandbox.execute("[c.__name__ for c in type.__subclasses__()][:5]")
    assert result.exit_code != 0


# -- legitimate computation ---------------------------------------------------------


async def test_legitimate_computation_works(sandbox: PydanticMontySandbox) -> None:
    result = sandbox.execute(
        "import math, json, re\n"
        "print(json.dumps({'floor': math.floor(2.7), 're': re.match('a','a').group()}))"
    )
    assert result.exit_code == 0
    assert '"floor": 2' in result.output
    assert '"re": "a"' in result.output


# -- workspace I/O through execute (mounted read-write) ------------------------------


async def test_workspace_mount_visible_to_sandbox(sandbox: PydanticMontySandbox) -> None:
    sandbox.write("notes.txt", "hello from the host side")
    result = sandbox.execute(
        "print(open('/workspace/notes.txt').read().upper())"
    )
    assert result.exit_code == 0
    assert "HELLO FROM THE HOST SIDE" in result.output

    # Writes from inside the sandbox land in the workspace (host-visible).
    result = sandbox.execute(
        "open('/workspace/out.txt','w').write('written by sandbox')"
    )
    assert result.exit_code == 0
    assert (sandbox.workspace / "out.txt").read_text() == "written by sandbox"


async def test_sandbox_cannot_escape_workspace_root(sandbox: PydanticMontySandbox) -> None:
    result = sandbox.execute(
        "open('/etc/hostname').read()"
    )
    assert result.exit_code != 0


# -- server-side filesystem operations ----------------------------------------------


async def test_file_operations_roundtrip(sandbox: PydanticMontySandbox) -> None:
    # write / read
    write = sandbox.write("a.txt", "line1\nline2\nline3\n")
    assert write.error is None
    read = sandbox.read("a.txt")
    assert read.error is None
    assert read.file_data is not None
    assert read.file_data["content"] == "line1\nline2\nline3"
    assert read.total_lines == 3

    # paginated read
    page = sandbox.read("a.txt", offset=1, limit=1)
    assert page.file_data is not None
    assert page.file_data["content"] == "line2"
    assert page.next_offset == 2

    # ls
    listing = sandbox.ls(".")
    assert listing.error is None
    assert any(entry["path"] == "a.txt" for entry in listing.entries)

    # glob
    found = sandbox.glob("*.txt")
    assert found.error is None
    assert found.matches is not None
    assert any(entry["path"] == "a.txt" for entry in found.matches)

    # grep
    hits = sandbox.grep("line2")
    assert hits.matches
    assert hits.matches[0]["path"] == "a.txt"
    assert hits.matches[0]["line"] == 2

    # edit
    edited = sandbox.edit("a.txt", "line2", "LINE2")
    assert edited.error is None
    assert edited.occurrences == 1
    after_edit = sandbox.read("a.txt")
    assert after_edit.file_data is not None
    assert after_edit.file_data["content"] == "line1\nLINE2\nline3"

    # upload / download
    uploaded = sandbox.upload_files([("up.bin", b"\x00\x01binary")])
    assert uploaded[0].error is None
    downloaded = sandbox.download_files(["up.bin"])
    assert downloaded[0].content == b"\x00\x01binary"

    # delete
    deleted = sandbox.delete("a.txt")
    assert deleted.error is None
    assert sandbox.read("a.txt").error == "file_not_found"


async def test_path_escape_attempts_refused(sandbox: PydanticMontySandbox) -> None:
    # '..' segments cannot leave the workspace.
    result = sandbox.write("../evil.txt", "x")
    assert result.error is not None
    assert not (sandbox.workspace.parent / "evil.txt").exists()

    result = sandbox.read("../../etc/passwd")
    assert result.error is not None


async def test_missing_file_errors(sandbox: PydanticMontySandbox) -> None:
    assert sandbox.read("nope.txt").error == "file_not_found"
    assert sandbox.ls("nope-dir").error == "file_not_found"
    assert sandbox.download_files(["nope.txt"])[0].error == "file_not_found"
    assert sandbox.delete("nope.txt").error == "file_not_found"


async def test_cloud_execute_boundary_guidance_in_system_prompt(
    sandbox: PydanticMontySandbox,
    database: object,
    bus: object,
    settings: Settings,
) -> None:
    """The cloud Monty sandbox boundary is explained in the system prompt."""
    from ovo_server.agent.runtime import AgentRuntime, RunRequest

    runtime = AgentRuntime(database, bus, settings)  # type: ignore[arg-type]
    prompt, _, _ = await runtime._build_run_extras(
        RunRequest(
            team_id=uuid.uuid4(),
            session_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            content="hi",
        ),
        backend=sandbox,
    )
    assert prompt is not None
    assert "<cloud_execute_boundary>" in prompt
    assert "Monty" in prompt
    assert "NO shell/bash" in prompt
    assert "web_search" in prompt and "web_fetch" in prompt
    assert "device_exec" in prompt
    assert "ModuleNotFoundError" in prompt
    assert "NameError" in prompt


# -- hard limits ---------------------------------------------------------------------


async def test_memory_limit_enforced(sandbox: PydanticMontySandbox) -> None:
    """A 200 MiB allocation exceeds the 64 MiB ceiling and must fail."""
    result = sandbox.execute("x = bytearray(200 * 1024 * 1024); len(x)")
    assert result.exit_code != 0


async def test_timeout_kill(settings: Settings, shared_pool: Monty, tmp_path: Path) -> None:
    """A runaway loop is killed by the wall-clock limit."""
    tight = Settings(
        sandbox_timeout_seconds=1,
        sandbox_max_memory_bytes=64 * 1024 * 1024,
    )
    sandbox = PydanticMontySandbox(
        tenant_id="t-timeout",
        settings=tight,
        pool=shared_pool,
        workspace=tmp_path / "ws",
    )
    result = sandbox.execute("while True:\n    pass")
    assert result.exit_code != 0


async def test_execute_output_is_clean_stdout_no_internal_repr(
    sandbox: PydanticMontySandbox,
) -> None:
    """QA P2-4 regression: printed output must be clean stdout — the raw
    ``CollectString(output='...')`` repr must never leak into chat text."""
    result = sandbox.execute("print('SUM=', 200 + 185)")
    assert result.exit_code == 0
    assert "CollectString" not in result.output
    assert "SUM= 385" in result.output
