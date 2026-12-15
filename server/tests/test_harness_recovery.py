"""Shared subprocess helper for crash-recovery acceptance tests."""

from __future__ import annotations

import asyncio
import subprocess
import time
from pathlib import Path

import pytest


async def wait_for_file(path: Path, process: subprocess.Popen[str], log: Path) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        failure = path.parent / "failure"
        if failure.exists():
            pytest.fail(failure.read_text() + "\n" + log.read_text()[-6000:])
        if list(path.parent.glob(path.name)):
            return
        if process.poll() is not None:
            pytest.fail(log.read_text()[-8000:])
        await asyncio.sleep(0.05)
    pytest.fail(f"Timed out waiting for {path.name}:\n{log.read_text()[-8000:]}")
