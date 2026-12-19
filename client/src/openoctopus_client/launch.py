"""Single launch entry point of the OpenOctopus Client program.

Running the program without arguments starts the tray GUI; ``headless`` runs the
CLI client for servers without a graphical session.  Every underscore-prefixed
command is an internal mode of the core and its helpers.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import Any, NoReturn, cast

_INTERNAL_USAGE = """usage: openoctopus-client            # start the tray client
       openoctopus-client pair <options>
       openoctopus-client headless <command>
internal modes (used by the tray and frozen smokes only):
  _core-run                 run the device core fed by the private pipe
  _conversion-worker        run one isolated document conversion request
  _pty-worker CONTROL_FD EVENTS_FD
  _exec-backend-smoke       smoke-test the frozen pipe/PTY backends
  _icon-smoke               validate the bundled brand icon assets
  _mcp-stdio-smoke EXECUTABLE FIXTURE
  _spike-convert PATH [--pages RANGE]
  _version                  print the bundled client version
"""


def configure_utf8_stdio() -> None:
    """Reconfigure standard output and error streams to strict UTF-8."""

    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            cast(Callable[..., Any], reconfigure)(encoding="utf-8", errors="strict")


def dispatch_worker_mode(argv: list[str]) -> int | None:
    """Dispatch internal worker/smoke commands shared by tray and headless bundles."""

    if not argv:
        return None
    command = argv[0]
    if command == "_conversion-worker":
        configure_utf8_stdio()
        from openoctopus_client.document_convert import conversion_worker_main

        return conversion_worker_main()
    if command == "_pty-worker":
        configure_utf8_stdio()
        from openoctopus_client.pty_worker import run as pty_worker_run

        if len(argv) != 3:
            _reject_internal_usage()
        try:
            control_fd = int(argv[1])
            events_fd = int(argv[2])
        except ValueError:
            _reject_internal_usage()
        return pty_worker_run(control_fd, events_fd)
    if command == "_exec-backend-smoke":
        configure_utf8_stdio()
        from openoctopus_client.internal_modes import exec_backend_smoke

        return exec_backend_smoke()
    if command == "_icon-smoke":
        configure_utf8_stdio()
        from openoctopus_client.internal_modes import icon_smoke

        return icon_smoke()
    if command == "_mcp-stdio-smoke":
        configure_utf8_stdio()
        from openoctopus_client.internal_modes import mcp_stdio_smoke

        if len(argv) != 3:
            _reject_internal_usage()
        from pathlib import Path

        return mcp_stdio_smoke(argv[1], Path(argv[2]))
    if command == "_spike-convert":
        configure_utf8_stdio()
        from pathlib import Path

        from openoctopus_client.internal_modes import spike_convert

        if len(argv) == 2:
            return spike_convert(Path(argv[1]), None)
        if len(argv) == 4 and argv[2] == "--pages":
            return spike_convert(Path(argv[1]), argv[3])
        _reject_internal_usage()
    if command == "_version":
        configure_utf8_stdio()
        from openoctopus_client import __version__

        print(__version__)
        return 0
    return None


def main() -> int:
    argv = sys.argv[1:]
    command = argv[0] if argv else "gui"
    if command == "gui":
        # Keep GUI stdio defaults untouched; the GUI never parses its own
        # console output and may run without a console on Windows.
        from openoctopus_client.gui.app import gui_main

        return gui_main()
    if command == "headless":
        from openoctopus_client.headless import main as headless_main

        return headless_main(argv[1:])
    if command == "pair":
        configure_utf8_stdio()
        from openoctopus_client.gui.pair import pair_main

        return pair_main(argv[1:])
    if command == "_core-run":
        configure_utf8_stdio()
        from openoctopus_client.core import core_main

        return core_main()
    worker_exit = dispatch_worker_mode(argv)
    if worker_exit is not None:
        return worker_exit
    _reject_internal_usage()


def _reject_internal_usage() -> NoReturn:
    print(_INTERNAL_USAGE, file=sys.stderr)
    raise SystemExit(2)
