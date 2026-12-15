"""Unit and subprocess tests for the headless Linux CLI Client."""

from __future__ import annotations

import io
import json
import os
import queue
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import IO

import pytest

import openoctopus_client
from openoctopus_client.config import ConfigurationError
from openoctopus_client.headless import (
    default_headless_config_path,
    load_headless_config_file,
    resolve_headless_configuration,
    save_headless_config,
)

CLIENT_ROOT = Path(__file__).parents[1]


def test_default_config_path_honors_override_and_xdg(tmp_path: Path) -> None:
    custom = tmp_path / "custom.json"
    assert default_headless_config_path({"OPENOCTOPUS_CONFIG_FILE": str(custom)}) == custom

    xdg = tmp_path / "xdg"
    assert (
        default_headless_config_path({"XDG_CONFIG_HOME": str(xdg)})
        == xdg / "openoctopus-client-headless" / "config.json"
    )
    assert default_headless_config_path({"XDG_CONFIG_HOME": "relative/path"}) == (
        Path.home() / ".config" / "openoctopus-client-headless" / "config.json"
    )


def test_save_and_load_headless_config_permissions_and_validation(tmp_path: Path) -> None:
    config_path = tmp_path / "nested" / "config.json"
    token = "openoctopus_dev_saved_secret_value"
    saved = save_headless_config(config_path, "https://server.example/", token)
    assert saved.server_url == "https://server.example"
    assert saved.websocket_url == "wss://server.example/ws/device"
    assert saved.token.reveal() == token

    if os.name == "posix":
        assert stat.S_IMODE(config_path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(config_path.stat().st_mode) == 0o600

    loaded_url, loaded_token = load_headless_config_file(config_path)
    assert loaded_url == "https://server.example"
    assert loaded_token == token

    if os.name == "posix":
        config_path.chmod(0o644)
        with pytest.raises(ConfigurationError, match="permissions"):
            load_headless_config_file(config_path)


def test_resolve_configuration_precedence_and_env_pop(tmp_path: Path) -> None:
    config_path = tmp_path / "config.json"
    save_headless_config(config_path, "https://saved.example", "openoctopus_dev_saved_tok")

    token_file = tmp_path / "token.txt"
    token_file.write_text("openoctopus_dev_file_tok\n", encoding="utf-8")

    env = {
        "OPENOCTOPUS_SERVER_URL": "https://saved.example",
        "OPENOCTOPUS_DEVICE_TOKEN": "openoctopus_dev_env_tok",
        "OPENOCTOPUS_DEVICE_TOKEN_FILE": str(token_file),
    }
    resolved = resolve_headless_configuration(
        config_path=config_path,
        server_url_arg=None,
        token_file_arg=None,
        token_stdin=True,
        environment=env,
        stdin_stream=io.StringIO("openoctopus_dev_stdin_tok\n"),
    )
    assert resolved.token.reveal() == "openoctopus_dev_stdin_tok"
    assert "OPENOCTOPUS_DEVICE_TOKEN" not in env

    # Explicit --token-file overrides OPENOCTOPUS_DEVICE_TOKEN_FILE and OPENOCTOPUS_DEVICE_TOKEN.
    cli_token_file = tmp_path / "cli_token.txt"
    cli_token_file.write_text("openoctopus_dev_cli_file_tok\n", encoding="utf-8")
    env2 = {
        "OPENOCTOPUS_DEVICE_TOKEN": "openoctopus_dev_env_tok",
        "OPENOCTOPUS_DEVICE_TOKEN_FILE": str(token_file),
    }
    resolved2 = resolve_headless_configuration(
        config_path=config_path,
        server_url_arg="https://other.example",
        token_file_arg=cli_token_file,
        token_stdin=False,
        environment=env2,
    )
    assert resolved2.server_url == "https://other.example"
    assert resolved2.token.reveal() == "openoctopus_dev_cli_file_tok"
    assert "OPENOCTOPUS_DEVICE_TOKEN" not in env2

    # OPENOCTOPUS_DEVICE_TOKEN_FILE overrides OPENOCTOPUS_DEVICE_TOKEN.
    env3 = {
        "OPENOCTOPUS_DEVICE_TOKEN": "openoctopus_dev_env_tok",
        "OPENOCTOPUS_DEVICE_TOKEN_FILE": str(token_file),
    }
    resolved3 = resolve_headless_configuration(
        config_path=config_path,
        server_url_arg=None,
        token_file_arg=None,
        token_stdin=False,
        environment=env3,
    )
    assert resolved3.token.reveal() == "openoctopus_dev_file_tok"
    assert "OPENOCTOPUS_DEVICE_TOKEN" not in env3

    # OPENOCTOPUS_DEVICE_TOKEN is used if no file/stdin override exists and is still popped.
    env4 = {"OPENOCTOPUS_DEVICE_TOKEN": "openoctopus_dev_env_tok"}
    resolved4 = resolve_headless_configuration(
        config_path=config_path,
        server_url_arg=None,
        token_file_arg=None,
        token_stdin=False,
        environment=env4,
    )
    assert resolved4.token.reveal() == "openoctopus_dev_env_tok"
    assert "OPENOCTOPUS_DEVICE_TOKEN" not in env4


def test_resolve_rejects_mismatched_server_override_and_pops_env_on_error(tmp_path: Path) -> None:
    config_path = tmp_path / "config.json"
    save_headless_config(config_path, "https://saved.example", "openoctopus_dev_saved_tok")

    env = {"OPENOCTOPUS_DEVICE_TOKEN": "openoctopus_dev_leaked_env_tok"}
    with pytest.raises(ConfigurationError, match="combine"):
        resolve_headless_configuration(
            config_path=config_path,
            server_url_arg=None,
            token_file_arg=tmp_path / "t.txt",
            token_stdin=True,
            environment=env,
        )
    assert "OPENOCTOPUS_DEVICE_TOKEN" not in env

    with pytest.raises(ConfigurationError, match="differs from saved config"):
        resolve_headless_configuration(
            config_path=config_path,
            server_url_arg="https://different.example",
            token_file_arg=None,
            token_stdin=False,
            environment={},
        )


def test_subprocess_cli_configure_run_sigterm_json_and_text_logs(tmp_path: Path) -> None:
    config_path = tmp_path / "headless" / "config.json"
    secret = "openoctopus_dev_subprocess_secret"
    env = {**os.environ, "PYTHONPATH": str(CLIENT_ROOT / "src")}

    version = subprocess.run(
        [sys.executable, "-m", "openoctopus_client", "headless", "version"],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    assert version.returncode == 0
    assert version.stdout == f"{openoctopus_client.__version__}\n"

    configured = subprocess.run(
        [
            sys.executable,
            "-m",
            "openoctopus_client.headless",
            "configure",
            "--server-url",
            "http://127.0.0.1:1",
            "--token-stdin",
            "--config",
            str(config_path),
        ],
        input=secret + "\n",
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    assert configured.returncode == 0, configured.stderr
    assert secret not in configured.stdout
    assert secret not in configured.stderr

    creationflags = (
        int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200))
        if sys.platform == "win32"
        else 0
    )
    stop_signal = (
        int(getattr(signal, "CTRL_BREAK_EVENT"))
        if sys.platform == "win32"
        else signal.SIGTERM
    )

    for log_format in ("text", "json"):
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "openoctopus_client.headless",
                "run",
                "--config",
                str(config_path),
                "--log-format",
                log_format,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            creationflags=creationflags,
        )
        stderr_lines: list[str] = []
        stderr_queue: queue.Queue[str | None] = queue.Queue()
        assert process.stdout is not None and process.stderr is not None

        def _drain_stderr(
            stream: IO[str] = process.stderr,
            out: queue.Queue[str | None] = stderr_queue,
        ) -> None:
            try:
                for line in stream:
                    out.put(line)
            finally:
                out.put(None)

        reader = threading.Thread(target=_drain_stderr, daemon=True)
        reader.start()
        try:
            first_line = stderr_queue.get(timeout=15)
            assert first_line is not None, "headless run exited before logging startup"
            stderr_lines.append(first_line)
            time.sleep(0.2)
            assert process.poll() is None
            process.send_signal(stop_signal)
            process.wait(timeout=15)
            reader.join(timeout=5)
            stdout = process.stdout.read()
            while not stderr_queue.empty():
                item = stderr_queue.get_nowait()
                if item is not None:
                    stderr_lines.append(item)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            reader.join(timeout=2)
            process.stdout.close()
            process.stderr.close()
        stderr = "".join(stderr_lines)
        assert process.returncode == 0, stderr
        assert secret not in stdout
        assert secret not in stderr
        if log_format == "json":
            lines = [line for line in stderr_lines if line.strip()]
            assert lines
            for line in lines:
                parsed = json.loads(line)
                assert isinstance(parsed, dict)
                assert "level" in parsed and "message" in parsed


def test_subprocess_invalid_config_exits_78_and_print_systemd(tmp_path: Path) -> None:
    env = {**os.environ, "PYTHONPATH": str(CLIENT_ROOT / "src")}
    missing = tmp_path / "missing.json"
    bad = subprocess.run(
        [
            sys.executable,
            "-m",
            "openoctopus_client.headless",
            "run",
            "--config",
            str(missing),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    assert bad.returncode == 78

    for mode, expected_target in (("user", "default.target"), ("system", "multi-user.target")):
        unit = subprocess.run(
            [
                sys.executable,
                "-m",
                "openoctopus_client.headless",
                "print-systemd",
                "--mode",
                mode,
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
        )
        assert unit.returncode == 0
        assert f"WantedBy={expected_target}" in unit.stdout
        assert "RestartPreventExitStatus=1 78" in unit.stdout


def test_headless_does_not_import_qt_or_gui() -> None:
    env = {**os.environ, "PYTHONPATH": str(CLIENT_ROOT / "src")}
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "from openoctopus_client.headless import main; "
                "assert main(['version']) == 0; "
                "assert 'PySide6' not in sys.modules; "
                "assert 'openoctopus_client.gui' not in sys.modules; "
                "assert 'openoctopus_client.gui.app' not in sys.modules"
            ),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
