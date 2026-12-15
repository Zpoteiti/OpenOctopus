"""Black-box smoke test for the frozen headless CLI bundle."""

from __future__ import annotations

import json
import os
import queue
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

COMMAND_TIMEOUT_SECONDS = 30.0
POLL_SECONDS = 0.02
_FORBIDDEN_GUI_TOKENS = ("pyside6", "shiboken6", "libqt6")


class SmokeError(RuntimeError):
    pass


@dataclass(frozen=True)
class _RunResult:
    completed: subprocess.CompletedProcess[str]
    seconds: float
    peak_rss_bytes: int
    peak_processes: int


def _psutil() -> Any:
    try:
        import psutil  # type: ignore[import-untyped]
    except ImportError as exc:
        raise SmokeError("psutil is required for frozen headless smoke") from exc
    return psutil


def _required_path(name: str, *, kind: str) -> Path:
    value = os.environ.get(name)
    if not value:
        raise SmokeError(f"{name} must name the {kind}")
    path = Path(value).expanduser().resolve()
    if kind == "frozen headless binary" and (not path.is_file() or not os.access(path, os.X_OK)):
        raise SmokeError(f"{name} is not an executable file: {path}")
    if kind == "document corpus" and not path.is_dir():
        raise SmokeError(f"{name} is not a directory: {path}")
    return path


def _tree_metrics(process: Any, psutil: Any) -> tuple[int, int]:
    if process is None:
        return 0, 0
    try:
        members = [process, *process.children(recursive=True)]
    except (psutil.Error, OSError):
        return 0, 0
    rss = 0
    for member in members:
        try:
            rss += int(member.memory_info().rss)
        except (psutil.Error, OSError):
            continue
    return rss, len(members)


def _kill_tree(process: subprocess.Popen[bytes], monitored: Any, psutil: Any) -> None:
    children = []
    if monitored is not None:
        try:
            children = monitored.children(recursive=True)
        except (psutil.Error, OSError):
            children = []
    for child in reversed(children):
        try:
            child.kill()
        except (psutil.Error, OSError):
            pass
    if process.poll() is None:
        process.kill()
    process.wait(timeout=5)


def _run(
    binary: Path,
    *arguments: str,
    env: Mapping[str, str] | None = None,
    stdin_text: str | None = None,
    psutil: Any,
) -> _RunResult:
    started = time.monotonic()
    with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
        process = subprocess.Popen(
            [str(binary), *arguments],
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=stdout_file,
            stderr=stderr_file,
            env=dict(env) if env is not None else None,
        )
        if stdin_text is not None and process.stdin is not None:
            process.stdin.write(stdin_text.encode("utf-8"))
            process.stdin.flush()
            process.stdin.close()
        try:
            monitored = psutil.Process(process.pid)
        except psutil.Error:
            monitored = None
        peak_rss = 0
        peak_processes = 0
        try:
            while process.poll() is None:
                rss, count = _tree_metrics(monitored, psutil)
                peak_rss = max(peak_rss, rss)
                peak_processes = max(peak_processes, count)
                if time.monotonic() - started > COMMAND_TIMEOUT_SECONDS:
                    _kill_tree(process, monitored, psutil)
                    raise SmokeError(f"artifact timed out: {' '.join(arguments)}")
                time.sleep(POLL_SECONDS)
            process.wait(timeout=1)
        except BaseException:
            if process.poll() is None:
                _kill_tree(process, monitored, psutil)
            raise
        rss, count = _tree_metrics(monitored, psutil)
        peak_rss = max(peak_rss, rss)
        peak_processes = max(peak_processes, count)
        stdout_file.seek(0)
        stderr_file.seek(0)
        stdout = stdout_file.read().decode("utf-8")
        stderr = stderr_file.read().decode("utf-8")
    return _RunResult(
        completed=subprocess.CompletedProcess(
            [str(binary), *arguments], process.returncode, stdout, stderr
        ),
        seconds=time.monotonic() - started,
        peak_rss_bytes=peak_rss,
        peak_processes=peak_processes,
    )


def _assert_zero_qt_bundle(binary: Path) -> int:
    total_bytes = 0
    for path in binary.parent.rglob("*"):
        if not path.is_file():
            continue
        total_bytes += path.stat().st_size
        lowered = str(path.relative_to(binary.parent)).casefold()
        for token in _FORBIDDEN_GUI_TOKENS:
            if token in lowered:
                raise SmokeError(f"forbidden GUI/Qt file in headless bundle: {path}")
        if "libxcb" in lowered and path.resolve().parent.name != "pillow.libs":
            raise SmokeError(f"forbidden X11/xcb file in headless bundle: {path}")
    return total_bytes


def _run_headless_daemon_smoke(binary: Path, config_path: Path, token: str) -> float:
    started = time.monotonic()
    process = subprocess.Popen(
        [str(binary), "run", "--config", str(config_path), "--log-format", "json"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    stderr_lines: list[str] = []
    stderr_queue: queue.Queue[str | None] = queue.Queue()
    assert process.stdout is not None and process.stderr is not None

    def _drain_stderr() -> None:
        assert process.stderr is not None
        try:
            for line in process.stderr:
                stderr_queue.put(line)
        finally:
            stderr_queue.put(None)

    reader = threading.Thread(target=_drain_stderr, daemon=True)
    reader.start()
    try:
        try:
            first_line = stderr_queue.get(timeout=15)
        except queue.Empty:
            first_line = None
        if first_line is None:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            reader.join(timeout=5)
            stdout = process.stdout.read()
            while not stderr_queue.empty():
                item = stderr_queue.get_nowait()
                if item is not None:
                    stderr_lines.append(item)
            raise SmokeError(
                f"headless run exited or timed out before logging ({process.returncode}): "
                f"stdout={stdout!r} stderr={''.join(stderr_lines)!r}"
            )
        stderr_lines.append(first_line)
        time.sleep(0.2)
        if process.poll() is not None:
            process.wait(timeout=5)
            reader.join(timeout=5)
            stdout = process.stdout.read()
            while not stderr_queue.empty():
                item = stderr_queue.get_nowait()
                if item is not None:
                    stderr_lines.append(item)
            raise SmokeError(
                f"headless run exited early ({process.returncode}) with stdin=DEVNULL: "
                f"stdout={stdout!r} stderr={''.join(stderr_lines)!r}"
            )
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=15)
        reader.join(timeout=5)
        stdout = process.stdout.read()
        while not stderr_queue.empty():
            item = stderr_queue.get_nowait()
            if item is not None:
                stderr_lines.append(item)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)
        raise SmokeError("headless run did not terminate cleanly on SIGTERM") from None
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        reader.join(timeout=2)
        process.stdout.close()
        process.stderr.close()
    stderr = "".join(stderr_lines)
    if process.returncode != 0:
        raise SmokeError(f"headless run exited {process.returncode} on SIGTERM: {stderr!r}")
    if token in stdout or token in stderr:
        raise SmokeError("headless run echoed the device token")
    lines = [line for line in stderr_lines if line.strip()]
    if not lines:
        raise SmokeError("headless run wrote no JSON logs to stderr")
    for line in lines:
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SmokeError(f"headless run wrote non-JSON log line: {line!r}") from exc
        if not isinstance(payload, dict) or "level" not in payload or "message" not in payload:
            raise SmokeError(f"unexpected JSON log shape: {payload!r}")
    return time.monotonic() - started


def main() -> int:
    try:
        binary = _required_path("OO_HEADLESS_BIN", kind="frozen headless binary")
        bundle_bytes = _assert_zero_qt_bundle(binary)
        psutil = _psutil()

        expected_version = tomllib.loads(
            (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
        )["project"]["version"]
        version = _run(binary, "version", psutil=psutil)
        if version.completed.returncode != 0 or version.completed.stdout not in {
            f"{expected_version}\n",
            f"{expected_version}\r\n",
        }:
            raise SmokeError(
                f"version failed: rc={version.completed.returncode}, "
                f"stdout={version.completed.stdout!r}, stderr={version.completed.stderr!r}"
            )

        exec_backends = _run(binary, "_exec-backend-smoke", psutil=psutil)
        exec_payload = json.loads(exec_backends.completed.stdout)
        if (
            exec_backends.completed.returncode != 0
            or exec_backends.completed.stderr
            or exec_payload.get("ok") is not True
            or exec_payload.get("pipe") is not True
            or exec_payload.get("tty") is not True
        ):
            raise SmokeError("exec backend smoke failed")

        mcp_env = dict(os.environ)
        mcp_env["OPENOCTOPUS_DEVICE_TOKEN"] = "openoctopus_dev_headless_mcp_secret"
        mcp_fixture = Path(__file__).parent / "fixtures" / "fake_mcp_stdio.py"
        mcp = _run(
            binary,
            "_mcp-stdio-smoke",
            sys.executable,
            str(mcp_fixture),
            env=mcp_env,
            psutil=psutil,
        )
        mcp_payload = json.loads(mcp.completed.stdout)
        if (
            mcp.completed.returncode != 0
            or mcp.completed.stderr
            or mcp_payload != {"ok": True, "stdio_mcp": True}
            or mcp.peak_processes < 2
        ):
            raise SmokeError("MCP stdio smoke failed")

        secret_token = "openoctopus_dev_frozen_headless_secret"
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "headless" / "config.json"
            configure = _run(
                binary,
                "configure",
                "--server-url",
                "http://127.0.0.1:1",
                "--token-stdin",
                "--config",
                str(config_path),
                stdin_text=secret_token + "\n",
                psutil=psutil,
            )
            if (
                configure.completed.returncode != 0
                or secret_token in configure.completed.stdout
                or secret_token in configure.completed.stderr
            ):
                raise SmokeError(
                    f"configure failed: rc={configure.completed.returncode}, "
                    f"stderr={configure.completed.stderr!r}"
                )
            if os.name == "posix" and stat.S_IMODE(config_path.stat().st_mode) != 0o600:
                raise SmokeError("configure did not set 0600 permissions on config file")
            daemon_seconds = _run_headless_daemon_smoke(binary, config_path, secret_token)

        systemd = _run(binary, "print-systemd", "--mode", "user", psutil=psutil)
        if systemd.completed.returncode != 0 or "[Service]" not in systemd.completed.stdout:
            raise SmokeError("print-systemd failed")

        conversion_seconds: float | None = None
        if os.environ.get("OO_DOCUMENT_CORPUS"):
            corpus = _required_path("OO_DOCUMENT_CORPUS", kind="document corpus")
            sample_pdf = corpus / "sample.pdf"
            if not sample_pdf.is_file():
                raise SmokeError(f"document corpus is missing {sample_pdf.name}")
            conversion = _run(binary, "_spike-convert", str(sample_pdf), psutil=psutil)
            conversion_payload = json.loads(conversion.completed.stdout)
            if (
                conversion.completed.returncode != 0
                or conversion.completed.stderr
                or conversion_payload.get("ok") is not True
                or conversion.peak_processes < 2
            ):
                raise SmokeError("headless PDF conversion smoke failed")
            conversion_seconds = round(conversion.seconds, 6)

        print(
            json.dumps(
                {
                    "bundle_bytes": bundle_bytes,
                    "conversion_pdf_seconds": conversion_seconds,
                    "daemon_seconds": round(daemon_seconds, 6),
                    "exec_seconds": round(exec_backends.seconds, 6),
                    "mcp_seconds": round(mcp.seconds, 6),
                    "version_seconds": round(version.seconds, 6),
                },
                sort_keys=True,
            )
        )
    except (SmokeError, json.JSONDecodeError) as exc:
        print(f"frozen headless smoke failed: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
