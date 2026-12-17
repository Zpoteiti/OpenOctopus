"""Non-interactive pairing CLI for the tray client."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath

from openoctopus_client.config import ConfigurationError
from openoctopus_client.credentials import (
    CredentialError,
    CredentialStore,
    CredentialUnavailableError,
    install_platform_backend,
    new_token_account,
)
from openoctopus_client.gui.autostart import AutostartController, AutostartError
from openoctopus_client.gui.settings_store import (
    ClientSettings,
    SettingsError,
    SettingsStore,
    default_settings_directory,
    migrate_legacy_settings,
)
from openoctopus_client.pairing import PairingError, exchange_pairing_code, resolve_pairing_inputs

CREDENTIAL_UNAVAILABLE_EXIT_CODE = 77


def tray_launch_command(executable: str | None = None, *, frozen: bool | None = None) -> list[str]:
    """Return the tray command for OS login autostart, even when invoked via openoctopus-core."""

    is_frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    exe = sys.executable if executable is None else executable
    if not is_frozen:
        return [exe, "-m", "openoctopus_client"]
    exe_path: PurePosixPath | PureWindowsPath = (
        PureWindowsPath(exe) if "\\" in exe else PurePosixPath(exe)
    )
    if exe_path.stem.casefold() == "openoctopus-core":
        tray_name = (
            "openoctopus-client.exe"
            if exe_path.suffix.casefold() == ".exe"
            else "openoctopus-client"
        )
        return [str(exe_path.with_name(tray_name))]
    return [exe]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="openoctopus-client pair")
    parser.add_argument("--server-url", help="Server origin (http:// or https://)")
    parser.add_argument("--code-stdin", action="store_true", help="Read pairing code from stdin")
    parser.add_argument("--code-file", type=Path, help="Read pairing code from file")
    parser.add_argument(
        "--enable-autostart",
        action="store_true",
        help="Enable login autostart for the tray client",
    )
    parser.add_argument(
        "--settings-dir",
        type=Path,
        help="Override settings directory (primarily for tests)",
    )
    return parser


def pair_main(
    argv: list[str] | None = None,
    *,
    credentials: CredentialStore | None = None,
    autostart: AutostartController | None = None,
    pin_backend: bool = True,
) -> int:
    parsed = _build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        server_url, code = resolve_pairing_inputs(
            server_url_arg=parsed.server_url,
            code_stdin=parsed.code_stdin,
            code_file=parsed.code_file,
        )
        result = exchange_pairing_code(server_url, code)
    except (ConfigurationError, PairingError) as exc:
        print(f"pairing error: {exc}", file=sys.stderr)
        return 78

    if pin_backend and credentials is None:
        try:
            install_platform_backend()
        except Exception as exc:  # noqa: BLE001 - Secret Service / Keychain init may raise keyring errors
            print(f"credential store unavailable: {exc}", file=sys.stderr)
            return CREDENTIAL_UNAVAILABLE_EXIT_CODE

    cred_store = credentials if credentials is not None else CredentialStore()
    if parsed.settings_dir is not None:
        settings_dir = parsed.settings_dir
    else:
        settings_dir = default_settings_directory()
        migrate_legacy_settings(settings_dir)
    settings_store = SettingsStore(settings_dir)

    old_account: str | None = None
    try:
        existing = settings_store.load()
        if existing is not None:
            old_account = existing.token_account
    except SettingsError:
        old_account = None

    account = new_token_account()
    try:
        cred_store.save(account, result.token)
    except CredentialUnavailableError as exc:
        print(f"credential store unavailable: {exc}", file=sys.stderr)
        return CREDENTIAL_UNAVAILABLE_EXIT_CODE
    except CredentialError as exc:
        print(f"credential error: {exc}", file=sys.stderr)
        return 78

    try:
        settings_store.commit(ClientSettings(server_url=result.server_url, token_account=account))
    except SettingsError as exc:
        cred_store.delete(account)
        print(f"settings error: {exc}", file=sys.stderr)
        return 78

    if old_account is not None and old_account != account:
        cred_store.delete(old_account)

    if parsed.enable_autostart:
        controller = (
            autostart
            if autostart is not None
            else AutostartController(launch_command=tray_launch_command())
        )
        try:
            controller.enable()
        except AutostartError as exc:
            print(f"warning: could not enable autostart: {exc}", file=sys.stderr)

    print(f"Paired device '{result.device_name}' with {result.server_url}")
    return 0
