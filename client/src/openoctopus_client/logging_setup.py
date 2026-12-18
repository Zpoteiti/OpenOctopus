"""Per-user rotating diagnostic log shared by the tray core and headless CLI.

The log file records connection lifecycle events (startup, online, disconnect
diagnostics, backoff and permanent exits) without ever containing device tokens
or other credential values.  Failures to create the directory or file are
silently ignored so logging can never block client startup.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Mapping
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_FILE_NAME = "client.log"
LOG_MAX_BYTES = 2 * 1024 * 1024
LOG_BACKUP_COUNT = 2
_HANDLER_MARKER = "_openoctopus_rotating_file"


def default_log_file_path(
    *,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Return the platform-specific rotating log file path."""

    target_platform = sys.platform if platform is None else platform
    env = os.environ if environ is None else environ
    user_home = Path.home() if home is None else home
    if target_platform == "win32":
        local_app_data = env.get("LOCALAPPDATA")
        base = Path(local_app_data) if local_app_data else user_home / "AppData" / "Local"
        return base / "OpenOctopus" / "Logs" / LOG_FILE_NAME
    if target_platform == "darwin":
        return user_home / "Library" / "Logs" / "OpenOctopus" / LOG_FILE_NAME
    xdg_state_home = env.get("XDG_STATE_HOME")
    if xdg_state_home is not None and xdg_state_home.strip():
        state_path = Path(xdg_state_home.strip()).expanduser()
        if state_path.is_absolute():
            return state_path / "openoctopus" / LOG_FILE_NAME
    return user_home / ".local" / "state" / "openoctopus" / LOG_FILE_NAME


def attach_rotating_file_handler(
    *,
    level: int,
    formatter: logging.Formatter | None = None,
    path: Path | None = None,
) -> Path | None:
    """Attach the rotating client log handler; return None when unavailable."""

    try:
        target = default_log_file_path() if path is None else path
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        root = logging.getLogger()
        for existing in root.handlers:
            if (
                getattr(existing, _HANDLER_MARKER, False)
                and isinstance(existing, RotatingFileHandler)
                and Path(existing.baseFilename) == target
            ):
                existing.setLevel(level)
                if formatter is not None:
                    existing.setFormatter(formatter)
                return target
        handler = RotatingFileHandler(
            target,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
            delay=True,
        )
        handler.setLevel(level)
        if formatter is not None:
            handler.setFormatter(formatter)
        else:
            handler.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
            )
        setattr(handler, _HANDLER_MARKER, True)
        root.addHandler(handler)
        return target
    except (OSError, ValueError):
        return None
