# ruff: noqa: F821

import sys

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, copy_metadata

is_win = sys.platform == "win32"

datas = collect_data_files("magika", includes=["config/**", "models/**"])
datas += copy_metadata("fastmcp-slim")
binaries = collect_dynamic_libs("onnxruntime")
if is_win:
    from PyInstaller.utils.hooks import collect_all

    winpty_datas, winpty_binaries, winpty_hiddenimports = collect_all("winpty")
    datas += winpty_datas
    binaries += winpty_binaries

hiddenimports = winpty_hiddenimports if is_win else ["openoctopus_client.pty_worker"]

a = Analysis(
    ["src/openoctopus_client/headless_entry.py"],
    pathex=["src"],
    binaries=binaries,
    datas=datas,
    excludes=[
        "_pytest",
        "mypy",
        "psutil",
        "pytest",
        "ruff",
        "PySide6",
        "shiboken6",
        "openoctopus_client.gui",
    ],
    hiddenimports=hiddenimports,
)

_FORBIDDEN_QT_TOKENS = ("pyside6", "shiboken6", "libqt6")
for entry in (*a.binaries, *a.datas, *a.pure):
    entry_name = str(entry[0]).casefold()
    if any(token in entry_name for token in _FORBIDDEN_QT_TOKENS):
        raise RuntimeError(f"forbidden Qt/GUI dependency in headless bundle: {entry[0]}")

pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="openoctopus-client-headless",
    console=True,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    name="openoctopus-client-headless",
)
