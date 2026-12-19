"""Bundled brand icon assets shared by tray, windows, and packaging.

The OpenOctopus client carries the same teal octopus mark as the web app.  The
master ships inside the ``openoctopus_client`` package (``assets/``) so every
entry point -- source checkout, installed distribution, and a PyInstaller
``_MEIPASS`` bundle -- resolves it through :mod:`importlib.resources` without
filesystem-layout assumptions.  This module stays free of Qt: the GUI layer
converts these bytes into QPixmaps, and headless environments never import it
by accident.
"""

from __future__ import annotations

import struct
from importlib import resources
from typing import Final

PACKAGE: Final = "openoctopus_client"

#: 256x256 RGBA master used for tray and window icons.
MARK_PNG: Final = "ovo-mark.png"
#: 256x256 desktop derivative shipped with Linux packages.
MARK_PNG_256: Final = "ovo-mark-256.png"
#: 512x512 HiDPI derivative shipped with Linux packages.
MARK_PNG_512: Final = "ovo-mark-512.png"
#: Multi-size Windows icon embedded in the exe and installer.
WINDOWS_ICO: Final = "ovo-mark.ico"
#: Multi-resolution macOS icon embedded in the .app bundle.
MACOS_ICNS: Final = "ovo-mark.icns"

#: Every asset that must travel with the frozen bundle.
ALL_ASSETS: Final = (MARK_PNG, MARK_PNG_256, MARK_PNG_512, WINDOWS_ICO, MACOS_ICNS)

#: Windows ICO directory entries (width, height), smallest to largest.
ICO_SIZES: Final = ((16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256))

#: Status-dot colours keyed by ``TrayState.value``; no Qt dependency here.
STATUS_DOT_RGB: Final[dict[str, tuple[int, int, int]]] = {
    "none": (128, 128, 128),
    "connecting": (235, 179, 8),
    "online": (22, 163, 74),
    "reconnecting": (235, 179, 8),
    "stopped": (128, 128, 128),
    "attention": (220, 38, 38),
}

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def asset_bytes(name: str) -> bytes:
    """Read one bundled icon asset; works unfrozen and inside ``_MEIPASS``."""
    with resources.as_file(resources.files(PACKAGE).joinpath("assets", name)) as path:
        return path.read_bytes()


def mark_png_bytes() -> bytes:
    """The 256x256 RGBA octopus master as bytes."""
    return asset_bytes(MARK_PNG)


def _ico_sizes(data: bytes) -> list[tuple[int, int]]:
    """Parse an ICO directory and return its entry sizes."""
    if data[:4] != b"\x00\x00\x01\x00":
        raise ValueError("not an ICO file")
    count = struct.unpack_from("<H", data, 4)[0]
    sizes: list[tuple[int, int]] = []
    for index in range(count):
        offset = 6 + index * 16
        # A zero byte means 256 in the ICO directory encoding.
        width = data[offset] or 256
        height = data[offset + 1] or 256
        sizes.append((width, height))
    return sizes


def _icns_atoms(data: bytes) -> list[str]:
    """Parse an ICNS header and return its representation atom tags."""
    if data[:4] != b"icns":
        raise ValueError("not an ICNS file")
    total = struct.unpack_from(">I", data, 4)[0]
    if total != len(data):
        raise ValueError("ICNS length header does not match the file size")
    position = 8
    atoms: list[str] = []
    while position + 8 <= len(data):
        tag = data[position:position + 4].decode("ascii", "replace")
        size = struct.unpack_from(">I", data, position + 4)[0]
        if size < 8:
            raise ValueError(f"malformed ICNS atom {tag!r}")
        atoms.append(tag)
        position += size
    return atoms


def self_check() -> dict[str, dict[str, object]]:
    """Validate every bundled asset; report per-asset results without Qt."""
    results: dict[str, dict[str, object]] = {}
    for name in ALL_ASSETS:
        try:
            data = asset_bytes(name)
            if name.endswith(".png"):
                ok = data.startswith(_PNG_MAGIC) and len(data) > 24
                detail = "png-magic"
            elif name.endswith(".ico"):
                sizes = _ico_sizes(data)
                ok = sorted(sizes) == sorted(ICO_SIZES)
                detail = f"ico-sizes={sizes}"
            elif name.endswith(".icns"):
                atoms = _icns_atoms(data)
                ok = bool(atoms) and any(atom.startswith("ic") for atom in atoms)
                detail = f"icns-atoms={atoms[:4]}"
            else:
                ok = False
                detail = "unknown extension"
            results[name] = {"ok": ok, "detail": detail, "bytes": len(data)}
        except Exception as exc:  # noqa: BLE001 - report, never crash the tray
            results[name] = {"ok": False, "detail": f"{type(exc).__name__}: {exc}", "bytes": 0}
    return results
