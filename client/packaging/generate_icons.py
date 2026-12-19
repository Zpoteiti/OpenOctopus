#!/usr/bin/env python3
"""Regenerate every client icon asset from the web octopus master.

The OpenOctopus client shares one brand mark with the web app: the teal
octopus at ``frontend/src/assets/ovo-mark.png``.  This build-time tool (Pillow
only; never a runtime dependency) derives every platform asset from that
single master so no stale geometric placeholder can creep back in:

  ovo-mark.png      256x256 master (exact source pixels when already 256)
  ovo-mark-256.png  256x256 desktop derivative
  ovo-mark-512.png  512x512 HiDPI derivative (LANCZOS upscale)
  ovo-mark.ico      Windows icon, sizes 16/24/32/48/64/128/256
  ovo-mark.icns     macOS multi-resolution icon

All outputs keep the source's transparent background and centred padding;
nothing is cropped.

Usage:
  generate_icons.py [SOURCE] [--out DIR]

SOURCE defaults to the monorepo master ``frontend/src/assets/ovo-mark.png``;
DIR defaults to ``client/src/openoctopus_client/assets``.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SOURCE = REPO_ROOT / "frontend" / "src" / "assets" / "ovo-mark.png"
DEFAULT_OUT = Path(__file__).resolve().parents[1] / "src" / "openoctopus_client" / "assets"

MASTER_SIZE = 256
HIDPI_SIZE = 512
ICO_SIZES = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]


def _load_master(source: Path) -> Image.Image:
    """Open the source master and normalise it to square RGBA pixels."""

    image = Image.open(source)
    image.load()
    if image.width != image.height:
        raise SystemExit(f"{source}: expected a square master, got {image.width}x{image.height}")
    rgba = image.convert("RGBA")
    if rgba.size != (MASTER_SIZE, MASTER_SIZE):
        rgba = rgba.resize((MASTER_SIZE, MASTER_SIZE), Image.Resampling.LANCZOS)
    return rgba


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "source", nargs="?", type=Path, default=DEFAULT_SOURCE,
        help=f"octopus master PNG (default: {DEFAULT_SOURCE})",
    )
    parser.add_argument(
        "--out", type=Path, default=DEFAULT_OUT,
        help=f"asset directory to write (default: {DEFAULT_OUT})",
    )
    args = parser.parse_args(argv)

    source: Path = args.source
    out: Path = args.out
    if not source.is_file():
        parser.error(f"master image not found: {source}")

    master = _load_master(source)
    out.mkdir(parents=True, exist_ok=True)

    master.save(out / "ovo-mark.png")
    master.resize((MASTER_SIZE, MASTER_SIZE), Image.Resampling.LANCZOS).save(
        out / "ovo-mark-256.png"
    )
    master.resize((HIDPI_SIZE, HIDPI_SIZE), Image.Resampling.LANCZOS).save(
        out / "ovo-mark-512.png"
    )
    master.save(out / "ovo-mark.ico", format="ICO", sizes=ICO_SIZES)
    master.save(out / "ovo-mark.icns", format="ICNS")

    produced = (
        "ovo-mark.png",
        "ovo-mark-256.png",
        "ovo-mark-512.png",
        "ovo-mark.ico",
        "ovo-mark.icns",
    )
    for name in produced:
        print(f"wrote {out / name} ({(out / name).stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
