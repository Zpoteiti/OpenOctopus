"""Headless icon-asset tests: no Qt, any install layout, frozen-safe loading."""

from __future__ import annotations

import struct
import subprocess
import sys
import tempfile
from pathlib import Path

from openoctopus_client import icons

SRC_DIR = Path(__file__).resolve().parents[1] / "src"


def test_every_brand_asset_ships_with_the_package() -> None:
    for name in icons.ALL_ASSETS:
        data = icons.asset_bytes(name)
        assert data, f"{name} is empty"


def test_mark_png_is_a_transparent_256_master() -> None:
    data = icons.mark_png_bytes()
    assert data.startswith(icons._PNG_MAGIC)
    width, height = struct.unpack(">II", data[16:24])
    bit_depth = data[24]
    color_type = data[25]
    assert (width, height) == (256, 256)
    assert bit_depth == 8
    assert color_type == 6, "master must carry an alpha channel"


def test_windows_ico_covers_every_required_size() -> None:
    sizes = icons._ico_sizes(icons.asset_bytes(icons.WINDOWS_ICO))
    assert sorted(sizes) == sorted(icons.ICO_SIZES)


def test_macos_icns_is_a_valid_multi_resolution_icon() -> None:
    atoms = icons._icns_atoms(icons.asset_bytes(icons.MACOS_ICNS))
    assert atoms, "ICNS has no atoms"
    assert any(atom.startswith("ic") for atom in atoms), atoms


def test_self_check_reports_every_asset_ok() -> None:
    results = icons.self_check()
    assert sorted(results) == sorted(icons.ALL_ASSETS)
    for name, entry in results.items():
        assert entry["ok"], f"{name}: {entry}"


def test_status_colors_cover_every_tray_state() -> None:
    from openoctopus_client.gui.app import TrayState

    for state in TrayState:
        assert state.value in icons.STATUS_DOT_RGB
        red, green, blue = icons.STATUS_DOT_RGB[state.value]
        assert 0 <= red <= 255 and 0 <= green <= 255 and 0 <= blue <= 255


def test_icons_layer_never_imports_qt() -> None:
    code = (
        "import sys; from openoctopus_client import icons; "
        "icons.self_check(); "
        "assert not any(m.startswith('PySide6') for m in sys.modules), sys.modules; "
        "print('ok')"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=str(SRC_DIR),
    )
    assert completed.returncode == 0, completed.stderr


def test_asset_loading_survives_a_frozen_like_layout() -> None:
    # Simulate any install layout (wheel site-packages or _MEIPASS): the
    # package lives in a fresh directory and must resolve its assets through
    # importlib.resources only -- no __file__-relative shortcuts.
    with tempfile.TemporaryDirectory() as temporary:
        package = Path(temporary) / "openoctopus_client"
        (package / "assets").mkdir(parents=True)
        (package / "__init__.py").write_text('__version__ = "0.0.0"\n', encoding="utf-8")
        (package / "icons.py").write_text(
            (SRC_DIR / "openoctopus_client" / "icons.py").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        for name in icons.ALL_ASSETS:
            (package / "assets" / name).write_bytes(icons.asset_bytes(name))
        code = (
            f"import sys; sys.path.insert(0, {temporary!r}); "
            "from openoctopus_client import icons; "
            "data = icons.mark_png_bytes(); "
            "assert data.startswith(b'\\x89PNG'); "
            "print(len(data))"
        )
        completed = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
        )
        assert completed.returncode == 0, completed.stderr
        assert int(completed.stdout.strip()) == len(icons.mark_png_bytes())
