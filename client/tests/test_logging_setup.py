from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from openoctopus_client.logging_setup import (
    LOG_BACKUP_COUNT,
    LOG_FILE_NAME,
    LOG_MAX_BYTES,
    attach_rotating_file_handler,
    default_log_file_path,
)


def test_default_log_paths_per_platform(tmp_path: Path) -> None:
    home = tmp_path / "home"
    assert default_log_file_path(platform="linux", environ={}, home=home) == (
        home / ".local" / "state" / "openoctopus" / LOG_FILE_NAME
    )
    assert default_log_file_path(
        platform="linux", environ={"XDG_STATE_HOME": str(tmp_path / "state")}, home=home
    ) == (tmp_path / "state" / "openoctopus" / LOG_FILE_NAME)
    assert default_log_file_path(platform="darwin", environ={}, home=home) == (
        home / "Library" / "Logs" / "OpenOctopus" / LOG_FILE_NAME
    )
    assert default_log_file_path(
        platform="win32", environ={"LOCALAPPDATA": str(tmp_path / "local")}, home=home
    ) == (tmp_path / "local" / "OpenOctopus" / "Logs" / LOG_FILE_NAME)


def test_rotating_file_handler_writes_and_degrades_safely(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "logs" / LOG_FILE_NAME
    logger = logging.getLogger("openoctopus_client.test_logging")
    root = logging.getLogger()
    previous_level = root.level
    root.setLevel(logging.INFO)
    path = attach_rotating_file_handler(level=logging.INFO, path=log_path)
    try:
        assert path == log_path
        logger.info("diagnostic line")
        for handler in root.handlers:
            handler.flush()
        assert "diagnostic line" in log_path.read_text(encoding="utf-8")
        handlers = [
            handler
            for handler in root.handlers
            if isinstance(handler, RotatingFileHandler)
            and Path(handler.baseFilename) == log_path
        ]
        assert len(handlers) == 1
        assert handlers[0].maxBytes == LOG_MAX_BYTES
        assert handlers[0].backupCount == LOG_BACKUP_COUNT
        # Attaching the same path twice reuses the existing handler.
        assert attach_rotating_file_handler(level=logging.INFO, path=log_path) == log_path
        assert len(
            [
                handler
                for handler in root.handlers
                if isinstance(handler, RotatingFileHandler)
                and Path(handler.baseFilename) == log_path
            ]
        ) == 1
    finally:
        for handler in list(root.handlers):
            if (
                isinstance(handler, RotatingFileHandler)
                and Path(handler.baseFilename) == log_path
            ):
                root.removeHandler(handler)
                handler.close()
        root.setLevel(previous_level)
    # A file where the log directory should be must degrade to stderr only.
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory", encoding="utf-8")
    assert (
        attach_rotating_file_handler(
            level=logging.INFO, path=blocker / LOG_FILE_NAME
        )
        is None
    )
