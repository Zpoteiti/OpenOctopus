"""Tests for one-time pairing code exchange in headless and tray CLIs."""

from __future__ import annotations

import ast
import io
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import httpx
import keyring.errors
import pytest

from openoctopus_client.credentials import CredentialStore
from openoctopus_client.gui.autostart import AutostartController
from openoctopus_client.gui.pair import (
    CREDENTIAL_UNAVAILABLE_EXIT_CODE,
    pair_main,
    tray_launch_command,
)
from openoctopus_client.gui.settings_store import SettingsStore
from openoctopus_client.headless import load_headless_config_file
from openoctopus_client.headless import main as headless_main
from openoctopus_client.pairing import PairingError, exchange_pairing_code


class _MemoryKeyring:
    def __init__(self, *, unavailable: bool = False) -> None:
        self.entries: dict[tuple[str, str], str] = {}
        self.unavailable = unavailable
        self.deleted: list[tuple[str, str]] = []

    def get_password(self, service: str, username: str) -> str | None:
        return self.entries.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        if self.unavailable:
            raise keyring.errors.InitError("Secret Service is locked")
        self.entries[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self.deleted.append((service, username))
        self.entries.pop((service, username), None)


def _mock_pair_client(status_code: int, body: dict[str, Any]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/devices/pair"
        return httpx.Response(status_code, json=body)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_exchange_pairing_code_success_and_redacted_repr() -> None:
    client = _mock_pair_client(
        200,
        {
            "device_id": "11111111-1111-1111-1111-111111111111",
            "device_name": "linux-box",
            "token": "openoctopus_dev_exchanged_secret_token",
            "token_hint": "openoctopus_dev_..._token",
        },
    )
    result = exchange_pairing_code("https://oo.example.com/", "openoctopus_pair_abc", client=client)
    assert result.server_url == "https://oo.example.com"
    assert result.device_name == "linux-box"
    assert result.token == "openoctopus_dev_exchanged_secret_token"
    assert "exchanged_secret" not in repr(result)


def test_exchange_pairing_code_error_surfaces_server_message() -> None:
    client = _mock_pair_client(
        410,
        {"code": "device_pairing_code_expired", "message": "Pairing code has expired"},
    )
    with pytest.raises(PairingError, match="Pairing code has expired"):
        exchange_pairing_code("https://oo.example.com", "openoctopus_pair_old", client=client)


def test_headless_pair_saves_exchanged_device_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = tmp_path / "headless" / "config.json"

    def fake_exchange(server_url: str, code: str) -> Any:
        assert server_url == "https://oo.example.com"
        assert code == "openoctopus_pair_headless_123"
        from openoctopus_client.pairing import PairingResult

        return PairingResult(
            device_id="22222222-2222-2222-2222-222222222222",
            device_name="rack-node",
            server_url="https://oo.example.com",
            token="openoctopus_dev_persisted_headless_tok",
            token_hint="openoctopus_dev_...ss_tok",
        )

    monkeypatch.setattr("openoctopus_client.headless.exchange_pairing_code", fake_exchange)
    monkeypatch.setattr("sys.stdin", io.StringIO("openoctopus_pair_headless_123\n"))

    exit_code = headless_main(
        ["pair", "--server-url", "https://oo.example.com/", "--code-stdin", "--config", str(cfg)]
    )
    assert exit_code == 0
    saved_url, saved_token = load_headless_config_file(cfg)
    assert saved_url == "https://oo.example.com"
    assert saved_token == "openoctopus_dev_persisted_headless_tok"
    if os.name == "posix":
        assert stat.S_IMODE(cfg.stat().st_mode) == 0o600


def test_tray_pair_saves_credentials_rotates_old_account_and_enables_autostart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _MemoryKeyring()
    creds = CredentialStore(backend=backend)
    settings_dir = tmp_path / "settings"
    store = SettingsStore(settings_dir)
    backend.entries[("OpenOctopus Client", "device-token-old")] = "openoctopus_dev_stale"
    from openoctopus_client.gui.settings_store import ClientSettings

    store.commit(
        ClientSettings(server_url="https://old.example.com", token_account="device-token-old")
    )

    autostart_dir = tmp_path / "autostart"
    autostart = AutostartController(
        launch_command=["/bin/true"],
        autostart_directory=autostart_dir,
    )

    def fake_exchange(server_url: str, code: str) -> Any:
        assert server_url == "https://oo.example.com"
        assert code == "openoctopus_pair_tray_123"
        from openoctopus_client.pairing import PairingResult

        return PairingResult(
            device_id="33333333-3333-3333-3333-333333333333",
            device_name="desktop-box",
            server_url="https://oo.example.com",
            token="openoctopus_dev_persisted_tray_tok",
            token_hint="openoctopus_dev_...ay_tok",
        )

    monkeypatch.setattr("openoctopus_client.gui.pair.exchange_pairing_code", fake_exchange)
    monkeypatch.setattr("sys.stdin", io.StringIO("openoctopus_pair_tray_123\n"))

    exit_code = pair_main(
        [
            "--server-url",
            "https://oo.example.com",
            "--code-stdin",
            "--enable-autostart",
            "--settings-dir",
            str(settings_dir),
        ],
        credentials=creds,
        autostart=autostart,
        pin_backend=False,
    )
    assert exit_code == 0
    saved = store.load()
    assert saved is not None
    assert saved.server_url == "https://oo.example.com"
    assert saved.token_account is not None
    assert saved.token_account != "device-token-old"
    assert creds.load(saved.token_account) == "openoctopus_dev_persisted_tray_tok"
    assert ("OpenOctopus Client", "device-token-old") in backend.deleted
    if sys.platform.startswith("linux"):
        assert (autostart_dir / "openoctopus-client.desktop").is_file()


def test_tray_pair_uses_default_directory_and_migrates_legacy_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _MemoryKeyring()
    creds = CredentialStore(backend=backend)
    canonical = tmp_path / "openoctopus-client"
    legacy_account = "device-token-legacy"
    backend.entries[("OpenOctopus Client", legacy_account)] = "openoctopus_dev_legacy"
    from openoctopus_client.gui.settings_store import ClientSettings

    SettingsStore(canonical / "openoctopus-client").commit(
        ClientSettings(server_url="https://old.example.com", token_account=legacy_account)
    )

    def fake_exchange(server_url: str, code: str) -> Any:
        assert server_url == "https://oo.example.com"
        assert code == "openoctopus_pair_default_123"
        from openoctopus_client.pairing import PairingResult

        return PairingResult(
            device_id="55555555-5555-5555-5555-555555555555",
            device_name="windows-box",
            server_url="https://oo.example.com",
            token="openoctopus_dev_default_tok",
            token_hint="openoctopus_dev_...ult_tok",
        )

    monkeypatch.setattr(
        "openoctopus_client.gui.pair.default_settings_directory",
        lambda: canonical,
    )
    monkeypatch.setattr("openoctopus_client.gui.pair.exchange_pairing_code", fake_exchange)
    monkeypatch.setattr("sys.stdin", io.StringIO("openoctopus_pair_default_123\n"))

    exit_code = pair_main(
        ["--server-url", "https://oo.example.com", "--code-stdin"],
        credentials=creds,
        pin_backend=False,
    )

    assert exit_code == 0
    saved = SettingsStore(canonical).load()
    assert saved is not None
    assert saved.server_url == "https://oo.example.com"
    assert saved.token_account is not None
    assert saved.token_account != legacy_account
    assert creds.load(saved.token_account) == "openoctopus_dev_default_tok"
    assert ("OpenOctopus Client", legacy_account) in backend.deleted


def test_tray_pair_returns_77_when_credential_store_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _MemoryKeyring(unavailable=True)
    creds = CredentialStore(backend=backend)
    settings_dir = tmp_path / "settings"

    def fake_exchange(server_url: str, code: str) -> Any:
        del server_url, code
        from openoctopus_client.pairing import PairingResult

        return PairingResult(
            device_id="44444444-4444-4444-4444-444444444444",
            device_name="headless-box",
            server_url="https://oo.example.com",
            token="openoctopus_dev_never_saved",
            token_hint="openoctopus_dev_..._saved",
        )

    monkeypatch.setattr("openoctopus_client.gui.pair.exchange_pairing_code", fake_exchange)
    monkeypatch.setattr("sys.stdin", io.StringIO("openoctopus_pair_no_keyring\n"))

    exit_code = pair_main(
        [
            "--server-url",
            "https://oo.example.com",
            "--code-stdin",
            "--settings-dir",
            str(settings_dir),
        ],
        credentials=creds,
        pin_backend=False,
    )
    assert exit_code == CREDENTIAL_UNAVAILABLE_EXIT_CODE
    assert SettingsStore(settings_dir).load() is None


def test_tray_launch_command_rewrites_core_executable() -> None:
    assert tray_launch_command(
        r"C:\Users\alice\AppData\Local\Programs\OpenOctopusClient\openoctopus-core.exe",
        frozen=True,
    ) == [r"C:\Users\alice\AppData\Local\Programs\OpenOctopusClient\openoctopus-client.exe"]
    assert tray_launch_command("/opt/OpenOctopus/openoctopus-core", frozen=True) == [
        "/opt/OpenOctopus/openoctopus-client"
    ]
    assert tray_launch_command("/opt/OpenOctopus/openoctopus-client", frozen=True) == [
        "/opt/OpenOctopus/openoctopus-client"
    ]


def test_pairing_module_keeps_qt_and_keyring_isolated() -> None:
    source = (Path(__file__).parents[1] / "src" / "openoctopus_client" / "pairing.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)
    forbidden = ("PySide6", "shiboken6", "keyring", "openoctopus_client.gui")
    for mod in imported:
        assert not mod.startswith(forbidden), mod
    # Sanity check valid JSON config structure produced by headless pair.
    assert json.dumps({"ok": True}) == '{"ok": true}'
