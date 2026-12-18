"""Headless CLI entry point for Linux servers without a desktop session."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import json
import logging
import os
import shutil
import stat
import sys
import tempfile
from collections.abc import Mapping, MutableMapping
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from openoctopus_client import __version__
from openoctopus_client.config import (
    ClientConfiguration,
    ConfigurationError,
    configuration_from_startup,
    validate_server_url,
)
from openoctopus_client.connection import ClientRuntime
from openoctopus_client.core_channel import CoreState, StatusEventMessage
from openoctopus_client.launch import configure_utf8_stdio, dispatch_worker_mode
from openoctopus_client.logging_setup import attach_rotating_file_handler
from openoctopus_client.pairing import PairingError, exchange_pairing_code, resolve_pairing_inputs
from openoctopus_client.process import PtyUnavailableError, validate_pty_backend

LOGGER = logging.getLogger("openoctopus_client.headless")


def default_headless_config_path(environment: Mapping[str, str] | None = None) -> Path:
    """Return the default JSON config path for the headless CLI."""

    env = os.environ if environment is None else environment
    configured = env.get("OPENOCTOPUS_CONFIG_FILE")
    if configured is not None and configured.strip():
        return Path(configured.strip()).expanduser()
    xdg = env.get("XDG_CONFIG_HOME")
    if xdg is not None and xdg.strip():
        xdg_path = Path(xdg.strip()).expanduser()
        if xdg_path.is_absolute():
            return xdg_path / "openoctopus-client-headless" / "config.json"
    return Path.home() / ".config" / "openoctopus-client-headless" / "config.json"


def save_headless_config(path: Path, server_url: str, token: str) -> ClientConfiguration:
    """Validate and atomically persist server URL and device token with 0600 permissions."""

    config = configuration_from_startup(server_url, token)
    parent_existed = path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not parent_existed and os.name == "posix":
        with contextlib.suppress(OSError):
            os.chmod(path.parent, 0o700)
    payload = json.dumps({"server_url": config.server_url, "token": token}, indent=2) + "\n"
    fd, raw_temp = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=str(path.parent))
    temp_path = Path(raw_temp)
    try:
        if sys.platform != "win32":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        if os.name == "posix":
            os.chmod(path, 0o600)
    except BaseException:
        with contextlib.suppress(OSError):
            temp_path.unlink()
        raise
    return config


def load_headless_config_file(path: Path) -> tuple[str, str]:
    """Read and validate permissions and JSON structure of a headless config file."""

    try:
        file_stat = path.stat()
    except OSError as exc:
        raise ConfigurationError(f"config file could not be read: {path}") from exc
    if os.name == "posix" and (stat.S_IMODE(file_stat.st_mode) & 0o077) != 0:
        raise ConfigurationError(f"config file permissions are too open: {path} (run chmod 600)")
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConfigurationError(f"config file is invalid JSON: {path}") from exc
    if not isinstance(data, dict):
        raise ConfigurationError(f"config file must contain a JSON object: {path}")
    server_url = data.get("server_url")
    token = data.get("token")
    if not isinstance(server_url, str) or not server_url.strip():
        raise ConfigurationError(f"config file is missing server_url: {path}")
    if not isinstance(token, str) or not token.strip():
        raise ConfigurationError(f"config file is missing token: {path}")
    return server_url.strip(), token.strip()


def _read_token_from_file(path: Path) -> str:
    try:
        token = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigurationError(f"token file could not be read: {path}") from exc
    if not token:
        raise ConfigurationError(f"token file is empty: {path}")
    return token


def _read_token_from_stdin(stdin_stream: TextIO) -> str:
    line = stdin_stream.readline()
    token = line.strip()
    if not token:
        raise ConfigurationError("device token on stdin is empty")
    return token


def resolve_headless_configuration(
    *,
    config_path: Path | None,
    server_url_arg: str | None,
    token_file_arg: Path | None,
    token_stdin: bool,
    environment: MutableMapping[str, str] | None = None,
    stdin_stream: TextIO | None = None,
) -> ClientConfiguration:
    """Resolve and validate headless configuration from flags, env, and saved file."""

    env = os.environ if environment is None else environment
    stream = sys.stdin if stdin_stream is None else stdin_stream
    try:
        env_token = env.pop("OPENOCTOPUS_DEVICE_TOKEN", None)
        if token_stdin and token_file_arg is not None:
            raise ConfigurationError("cannot combine --token-stdin and --token-file")

        saved_url: str | None = None
        saved_token: str | None = None
        if config_path is not None:
            saved_url, saved_token = load_headless_config_file(config_path)
        else:
            default_path = default_headless_config_path(env)
            if default_path.exists():
                saved_url, saved_token = load_headless_config_file(default_path)

        explicit_server_url: str | None = None
        if server_url_arg is not None and server_url_arg.strip():
            explicit_server_url = server_url_arg.strip()
        elif (env_url := env.get("OPENOCTOPUS_SERVER_URL")) is not None and env_url.strip():
            explicit_server_url = env_url.strip()

        server_url = explicit_server_url if explicit_server_url is not None else saved_url
        if server_url is None:
            raise ConfigurationError("server URL is required")

        token: str | None = None
        if token_stdin:
            token = _read_token_from_stdin(stream)
        elif token_file_arg is not None:
            token = _read_token_from_file(token_file_arg)
        elif (
            token_file_env := env.get("OPENOCTOPUS_DEVICE_TOKEN_FILE")
        ) is not None and token_file_env.strip():
            token = _read_token_from_file(Path(token_file_env.strip()).expanduser())
        elif env_token is not None and env_token.strip():
            token = env_token.strip()
        else:
            if explicit_server_url is not None and saved_url is not None:
                if validate_server_url(explicit_server_url) != validate_server_url(saved_url):
                    raise ConfigurationError(
                        "server URL differs from saved config; provide a token for the new server"
                    )
            token = saved_token

        if token is None:
            raise ConfigurationError("device token is required")

        return configuration_from_startup(server_url, token)
    finally:
        env.pop("OPENOCTOPUS_DEVICE_TOKEN", None)


class _JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        return json.dumps(payload, ensure_ascii=False)


def _configure_logging(level_name: str, log_format: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    handler = logging.StreamHandler(sys.stderr)
    if log_format == "json":
        formatter: logging.Formatter = _JsonLogFormatter()
    else:
        formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    handler.setFormatter(formatter)
    logging.basicConfig(level=level, handlers=[handler], force=True)
    attach_rotating_file_handler(level=level, formatter=formatter)


def _log_status(event: StatusEventMessage) -> None:
    if event.state == CoreState.ONLINE:
        LOGGER.info("Device online as %s", event.device_name or "<unknown>")
    elif event.state == CoreState.CONNECTING:
        LOGGER.info("Connecting to server (attempt %s)", event.attempt or 1)
    elif event.state == CoreState.RECONNECTING:
        LOGGER.warning(
            "Reconnecting in %.1fs (attempt %s, reason=%s)",
            event.retry_in_seconds or 0.0,
            event.attempt or 1,
            event.error_code.value if event.error_code else "disconnected",
        )
    elif event.state == CoreState.STOPPED:
        LOGGER.info("Client stopped")


async def _run_headless(config: ClientConfiguration) -> int:
    runtime = ClientRuntime(config, status_sink=_log_status, browser_sink=None)
    installed = await runtime.install_signal_handlers()
    try:
        return await runtime.run()
    finally:
        runtime.restore_signal_handlers(installed)


def _handle_configure(args: argparse.Namespace) -> int:
    env = os.environ
    try:
        env_token = env.pop("OPENOCTOPUS_DEVICE_TOKEN", None)
        if args.token_stdin and args.token_file is not None:
            raise ConfigurationError("cannot combine --token-stdin and --token-file")

        server_url: str | None = None
        if args.server_url is not None and args.server_url.strip():
            server_url = args.server_url.strip()
        elif (env_url := env.get("OPENOCTOPUS_SERVER_URL")) is not None and env_url.strip():
            server_url = env_url.strip()
        elif sys.stdin.isatty():
            server_url = input("Server URL: ").strip()
        if not server_url:
            raise ConfigurationError("server URL is required")

        token: str | None = None
        if args.token_stdin:
            token = _read_token_from_stdin(sys.stdin)
        elif args.token_file is not None:
            token = _read_token_from_file(args.token_file)
        elif (
            token_file_env := env.get("OPENOCTOPUS_DEVICE_TOKEN_FILE")
        ) is not None and token_file_env.strip():
            token = _read_token_from_file(Path(token_file_env.strip()).expanduser())
        elif env_token is not None and env_token.strip():
            token = env_token.strip()
        elif sys.stdin.isatty():
            token = getpass.getpass("Device token: ").strip()
        if not token:
            raise ConfigurationError(
                "device token is required (use --token-stdin or --token-file)"
            )

        target_path = args.config if args.config is not None else default_headless_config_path(env)
        config = save_headless_config(target_path, server_url, token)
    except (ConfigurationError, OSError) as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 78
    finally:
        env.pop("OPENOCTOPUS_DEVICE_TOKEN", None)

    print(f"Saved headless configuration for {config.server_url} to {target_path}")
    return 0


def _handle_pair(args: argparse.Namespace) -> int:
    env = os.environ
    try:
        server_url, code = resolve_pairing_inputs(
            server_url_arg=args.server_url,
            code_stdin=args.code_stdin,
            code_file=args.code_file,
        )
        result = exchange_pairing_code(server_url, code)
        target_path = args.config if args.config is not None else default_headless_config_path(env)
        config = save_headless_config(target_path, result.server_url, result.token)
    except (ConfigurationError, PairingError, OSError) as exc:
        print(f"pairing error: {exc}", file=sys.stderr)
        return 78

    print(f"Paired device '{result.device_name}' for {config.server_url} -> {target_path}")
    return 0


def _handle_run(args: argparse.Namespace) -> int:
    _configure_logging(args.log_level, args.log_format)
    try:
        config = resolve_headless_configuration(
            config_path=args.config,
            server_url_arg=args.server_url,
            token_file_arg=args.token_file,
            token_stdin=args.token_stdin,
        )
    except ConfigurationError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 78
    LOGGER.info("Headless client starting for %s", config.server_url)
    try:
        validate_pty_backend()
    except PtyUnavailableError:
        print("backend error: PTY backend is unavailable", file=sys.stderr)
        return 78
    try:
        return asyncio.run(_run_headless(config))
    except KeyboardInterrupt:
        return 0


def _handle_print_systemd(args: argparse.Namespace) -> int:
    if args.exec_start:
        exec_start = args.exec_start
    elif getattr(sys, "frozen", False):
        exec_start = sys.executable
    else:
        exec_start = shutil.which("openoctopus-client-headless") or (
            "/usr/bin/openoctopus-client-headless"
        )
    if args.config is not None:
        config_path = str(args.config)
    elif args.mode == "user":
        config_path = "%h/.config/openoctopus-client-headless/config.json"
    else:
        config_path = "/etc/openoctopus-client/config.json"
    wanted_by = "default.target" if args.mode == "user" else "multi-user.target"
    unit = (
        "[Unit]\n"
        "Description=OpenOctopus Headless Client\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={exec_start} run --config {config_path}\n"
        "Restart=on-failure\n"
        "RestartSec=5\n"
        "RestartPreventExitStatus=1 78\n"
        "KillSignal=SIGTERM\n"
        "TimeoutStopSec=20\n\n"
        "[Install]\n"
        f"WantedBy={wanted_by}\n"
    )
    print(unit, end="")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="openoctopus-client-headless")
    subparsers = parser.add_subparsers(dest="command", required=True)

    configure = subparsers.add_parser("configure", help="Save server URL and device token")
    configure.add_argument("--server-url", help="Server origin (http:// or https://)")
    configure.add_argument(
        "--token-stdin", action="store_true", help="Read device token from stdin"
    )
    configure.add_argument("--token-file", type=Path, help="Read device token from file")
    configure.add_argument("--config", type=Path, help="Path to config JSON file")

    pair = subparsers.add_parser(
        "pair", help="Exchange a 10-minute one-time pairing code and save config"
    )
    pair.add_argument("--server-url", help="Server origin (http:// or https://)")
    pair.add_argument("--code-stdin", action="store_true", help="Read pairing code from stdin")
    pair.add_argument("--code-file", type=Path, help="Read pairing code from file")
    pair.add_argument("--config", type=Path, help="Path to config JSON file")

    run = subparsers.add_parser("run", help="Connect to the OpenOctopus Server")
    run.add_argument("--config", type=Path, help="Path to config JSON file")
    run.add_argument("--server-url", help="Override Server origin (http:// or https://)")
    run.add_argument("--token-file", type=Path, help="Read device token from file")
    run.add_argument("--token-stdin", action="store_true", help="Read device token from stdin")
    run.add_argument(
        "--log-level",
        choices=("debug", "info", "warning", "error"),
        default="info",
        help="Logging verbosity",
    )
    run.add_argument(
        "--log-format",
        choices=("text", "json"),
        default="text",
        help="Log output format",
    )

    systemd = subparsers.add_parser("print-systemd", help="Print a systemd unit file")
    systemd.add_argument(
        "--mode",
        choices=("user", "system"),
        default="user",
        help="Target systemd unit scope",
    )
    systemd.add_argument("--config", type=Path, help="Path to config JSON file")
    systemd.add_argument("--exec-start", help="Executable path to invoke in ExecStart")

    subparsers.add_parser("version", help="Print the client version")
    return parser


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    args = sys.argv[1:] if argv is None else list(argv)
    worker_exit = dispatch_worker_mode(args)
    if worker_exit is not None:
        return worker_exit
    parsed = _build_parser().parse_args(args)
    if parsed.command == "configure":
        return _handle_configure(parsed)
    if parsed.command == "pair":
        return _handle_pair(parsed)
    if parsed.command == "run":
        return _handle_run(parsed)
    if parsed.command == "print-systemd":
        return _handle_print_systemd(parsed)
    if parsed.command == "version":
        print(__version__)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
