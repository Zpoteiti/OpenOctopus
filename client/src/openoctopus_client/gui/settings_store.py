"""Non-secret client settings persisted with atomic replacement.

Only the Server address and a reference (account name) into the system
credential store live here.  Device tokens never touch this file; they are
stored through :mod:`openoctopus_client.credentials`.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

SCHEMA_VERSION = 1
APP_DIR_NAME = "openoctopus-client"
SETTINGS_FILE_NAME = "config.json"

_SETTINGS_BYTES_MAX = 64 * 1024


class SettingsError(RuntimeError):
    """The settings file could not be read or written."""


@dataclass(frozen=True)
class ClientSettings:
    server_url: str
    token_account: str | None


def default_settings_directory(
    *,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Return the per-user settings directory shared by the tray and ``pair``.

    ``QStandardPaths`` is deliberately not used here: on Windows its
    ``ConfigLocation`` only includes ``applicationName`` after a Qt application
    object has been created, so the non-GUI ``pair`` process and the tray GUI
    resolved different directories.
    """

    target_platform = sys.platform if platform is None else platform
    env = os.environ if environ is None else environ
    user_home = Path.home() if home is None else home
    if target_platform == "win32":
        local_app_data = env.get("LOCALAPPDATA")
        base = Path(local_app_data) if local_app_data else user_home / "AppData" / "Local"
    elif target_platform == "darwin":
        base = user_home / "Library" / "Preferences"
    else:
        xdg_config_home = env.get("XDG_CONFIG_HOME")
        base = Path(xdg_config_home) if xdg_config_home else user_home / ".config"
    return base / APP_DIR_NAME


def migrate_legacy_settings(directory: Path) -> None:
    """Copy a legacy nested GUI settings file into the canonical directory.

    Older tray builds appended ``APP_DIR_NAME`` to a Qt ``ConfigLocation``
    that already included the application name, producing
    ``<base>/openoctopus-client/openoctopus-client``. The pairing CLI wrote
    to ``<base>/openoctopus-client``; keep that canonical file when both
    exist and preserve the legacy value otherwise.
    """

    legacy_directory = directory / APP_DIR_NAME
    canonical_path = directory / SETTINGS_FILE_NAME
    legacy_path = legacy_directory / SETTINGS_FILE_NAME
    try:
        if canonical_path.exists() or not legacy_path.is_file():
            return
        settings = SettingsStore(legacy_directory).load()
        if settings is None:
            return
        SettingsStore(directory).commit(settings)
    except (OSError, SettingsError):
        # A broken legacy file must not prevent the tray from starting; the
        # user can configure again and overwrite it.
        return


class SettingsStore:
    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._path = directory / SETTINGS_FILE_NAME

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> ClientSettings | None:
        """Return the saved settings, or ``None`` when unconfigured.

        A present-but-invalid file is reported as an error instead of being
        silently discarded, because silently losing the address would strand
        the saved token reference.
        """

        try:
            raw = self._path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise SettingsError("settings file could not be read") from exc
        if len(raw) > _SETTINGS_BYTES_MAX:
            raise SettingsError("settings file is oversized")
        try:
            payload = json.loads(raw.decode("utf-8", errors="strict"))
        except (json.JSONDecodeError, UnicodeError) as exc:
            raise SettingsError("settings file is not valid JSON") from exc
        if not isinstance(payload, dict):
            raise SettingsError("settings file is not an object")
        if payload.get("schema_version") != SCHEMA_VERSION:
            raise SettingsError("settings file has an unsupported schema version")
        server_url = payload.get("server_url")
        token_account = payload.get("token_account")
        if not isinstance(server_url, str) or not server_url:
            raise SettingsError("settings file is missing the server URL")
        if token_account is not None and (not isinstance(token_account, str) or not token_account):
            raise SettingsError("settings file has an invalid token account")
        return ClientSettings(server_url=server_url, token_account=token_account)

    def commit(self, settings: ClientSettings) -> None:
        """Atomically replace the settings file and claim ownership of it."""

        payload = json.dumps(
            {
                "schema_version": SCHEMA_VERSION,
                "server_url": settings.server_url,
                "token_account": settings.token_account,
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
        if len(payload) > _SETTINGS_BYTES_MAX:
            raise SettingsError("settings payload is oversized")
        try:
            self._ensure_private_directory()
            descriptor, temporary = tempfile.mkstemp(
                dir=self._directory, prefix=".config-", suffix=".tmp"
            )
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self._path)
            except BaseException:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
                raise
        except OSError as exc:
            raise SettingsError("settings file could not be written") from exc

    def _ensure_private_directory(self) -> None:
        self._directory.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(self._directory, 0o700)
        if self._path.exists():
            os.chmod(self._path, 0o600)
