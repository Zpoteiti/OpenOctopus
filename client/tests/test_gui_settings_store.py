from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from openoctopus_client.gui.settings_store import (
    APP_DIR_NAME,
    ClientSettings,
    SettingsError,
    SettingsStore,
    default_settings_directory,
    migrate_legacy_settings,
)


def _store(tmp_path) -> SettingsStore:  # type: ignore[no-untyped-def]
    return SettingsStore(tmp_path / "openoctopus-client")


def test_unconfigured_until_committed(tmp_path) -> None:  # type: ignore[no-untyped-def]
    store = _store(tmp_path)
    assert store.load() is None


def test_commit_round_trip_and_permissions(tmp_path) -> None:  # type: ignore[no-untyped-def]
    store = _store(tmp_path)
    store.commit(ClientSettings(server_url="https://openoctopus.example", token_account="acc-1"))
    assert store.load() == ClientSettings(
        server_url="https://openoctopus.example", token_account="acc-1"
    )
    if os.name != "nt":
        directory_mode = stat.S_IMODE(store.path.parent.stat().st_mode)
        file_mode = stat.S_IMODE(store.path.stat().st_mode)
        assert directory_mode == 0o700
        assert file_mode == 0o600


def test_commit_is_atomic_replacement_and_replaces_previous(tmp_path) -> None:  # type: ignore[no-untyped-def]
    store = _store(tmp_path)
    store.commit(ClientSettings(server_url="https://a.example", token_account="acc-1"))
    old_inode = store.path.stat().st_ino
    store.commit(ClientSettings(server_url="https://b.example", token_account="acc-2"))
    assert store.load() == ClientSettings(
        server_url="https://b.example", token_account="acc-2"
    )
    # Replacement, not in-place truncation: a reader never sees half a file.
    assert store.path.stat().st_ino != old_inode
    assert list(store.path.parent.glob(".config-*")) == []


def test_invalid_settings_file_is_an_error_not_a_reset(tmp_path) -> None:  # type: ignore[no-untyped-def]
    store = _store(tmp_path)
    store.commit(ClientSettings(server_url="https://a.example", token_account="acc-1"))
    store.path.write_text("{ broken", encoding="utf-8")
    with pytest.raises(SettingsError):
        store.load()


def test_unknown_schema_version_is_rejected(tmp_path) -> None:  # type: ignore[no-untyped-def]
    store = _store(tmp_path)
    store.commit(ClientSettings(server_url="https://a.example", token_account=None))
    store.path.write_text('{"schema_version": 99}', encoding="utf-8")
    with pytest.raises(SettingsError):
        store.load()


def test_default_settings_directory_uses_platform_conventions(tmp_path: Path) -> None:
    assert default_settings_directory(
        platform="win32",
        environ={"LOCALAPPDATA": str(tmp_path / "Local")},
        home=tmp_path,
    ) == (tmp_path / "Local" / APP_DIR_NAME)
    assert default_settings_directory(
        platform="win32",
        environ={},
        home=tmp_path,
    ) == (tmp_path / "AppData" / "Local" / APP_DIR_NAME)
    assert default_settings_directory(
        platform="darwin",
        environ={},
        home=tmp_path,
    ) == (tmp_path / "Library" / "Preferences" / APP_DIR_NAME)
    assert default_settings_directory(
        platform="linux",
        environ={"XDG_CONFIG_HOME": str(tmp_path / "xdg")},
        home=tmp_path,
    ) == (tmp_path / "xdg" / APP_DIR_NAME)
    assert default_settings_directory(
        platform="linux",
        environ={},
        home=tmp_path,
    ) == (tmp_path / ".config" / APP_DIR_NAME)


def test_legacy_nested_gui_settings_are_migrated_to_canonical_directory(
    tmp_path: Path,
) -> None:
    canonical = tmp_path / APP_DIR_NAME
    legacy = SettingsStore(canonical / APP_DIR_NAME)
    expected = ClientSettings(
        server_url="https://legacy.example",
        token_account="device-token-legacy",
    )
    legacy.commit(expected)

    migrate_legacy_settings(canonical)

    assert SettingsStore(canonical).load() == expected


def test_existing_canonical_settings_win_over_legacy_nested_file(tmp_path: Path) -> None:
    canonical = tmp_path / APP_DIR_NAME
    canonical_settings = ClientSettings(
        server_url="https://canonical.example",
        token_account="device-token-canonical",
    )
    SettingsStore(canonical).commit(canonical_settings)
    SettingsStore(canonical / APP_DIR_NAME).commit(
        ClientSettings(
            server_url="https://legacy.example",
            token_account="device-token-legacy",
        )
    )

    migrate_legacy_settings(canonical)

    assert SettingsStore(canonical).load() == canonical_settings


def test_invalid_legacy_settings_do_not_break_startup(tmp_path: Path) -> None:
    canonical = tmp_path / APP_DIR_NAME
    legacy = SettingsStore(canonical / APP_DIR_NAME)
    legacy.path.parent.mkdir(parents=True)
    legacy.path.write_text("{ broken", encoding="utf-8")

    migrate_legacy_settings(canonical)

    assert SettingsStore(canonical).load() is None
