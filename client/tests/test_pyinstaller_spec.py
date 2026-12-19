from __future__ import annotations

import runpy
import sys
import tempfile
import types
import unittest
from collections.abc import Collection
from pathlib import Path
from unittest.mock import patch

SPEC_PATH = Path(__file__).resolve().parents[1] / "openoctopus_client.spec"
WINPTY_NATIVE_FILES = frozenset(
    {
        "_winpty.cp312-win_amd64.pyd",
        "conpty.dll",
        "OpenConsole.exe",
        "winpty.dll",
        "winpty-agent.exe",
    }
)


class _SpecRun:
    def __init__(self) -> None:
        self.exe_calls: list[dict[str, object]] = []
        self.datas: list[tuple[str, ...]] = []


def _run_spec(platform: str, native_files: Collection[str]) -> _SpecRun:
    result = _SpecRun()
    hooks = types.ModuleType("PyInstaller.utils.hooks")
    hooks.collect_data_files = lambda *args, **kwargs: []  # type: ignore[attr-defined]
    hooks.collect_dynamic_libs = lambda *args, **kwargs: []  # type: ignore[attr-defined]
    hooks.copy_metadata = lambda *args, **kwargs: []  # type: ignore[attr-defined]

    def collect_all(package: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]], list[str]]:
        assert package == "winpty"
        datas = [
            (f"C:/site-packages/winpty/{name}", "winpty")
            for name in native_files
            if name.lower().endswith(".exe")
        ]
        binaries = [
            (f"C:/site-packages/winpty/{name}", "winpty")
            for name in native_files
            if name.lower().endswith(".dll")
        ]
        return datas, binaries, ["winpty._winpty"]

    hooks.collect_all = collect_all  # type: ignore[attr-defined]
    pyinstaller = types.ModuleType("PyInstaller")
    utils = types.ModuleType("PyInstaller.utils")

    class FakeAnalysis:
        def __init__(self, *args: object, **kwargs: object) -> None:
            del args
            raw = kwargs.get("datas")
            if isinstance(raw, list):
                result.datas = [tuple(str(part) for part in item) for item in raw]
            self.binaries = [
                (f"winpty/{name}", f"C:/site-packages/winpty/{name}", "EXTENSION")
                for name in native_files
                if name.lower().endswith(".pyd")
            ]
            self.datas = [
                (f"winpty/{name}", f"C:/site-packages/winpty/{name}", "DATA")
                for name in native_files
                if not name.lower().endswith(".pyd")
            ]
            self.pure: list[object] = []
            self.scripts: list[object] = []
            self.zipfiles: list[object] = []

    def fake_exe(*args: object, **kwargs: object) -> object:
        result.exe_calls.append(dict(kwargs))
        return object()

    fake_globals = {
        "SPEC": str(SPEC_PATH),
        "Analysis": FakeAnalysis,
        "PYZ": lambda *args, **kwargs: object(),
        "EXE": fake_exe,
        "COLLECT": lambda *args, **kwargs: object(),
        "BUNDLE": lambda *args, **kwargs: object(),
    }
    fake_modules = {
        "PyInstaller": pyinstaller,
        "PyInstaller.utils": utils,
        "PyInstaller.utils.hooks": hooks,
    }
    with (
        patch.dict(sys.modules, fake_modules),
        patch.object(sys, "platform", platform),
    ):
        runpy.run_path(str(SPEC_PATH), init_globals=fake_globals)
    return result


def _run_windows_spec(native_files: Collection[str]) -> None:
    _run_spec("win32", native_files)


def _windowed_call(result: _SpecRun) -> dict[str, object]:
    windowed = [call for call in result.exe_calls if call.get("name") == "openoctopus-client"]
    assert windowed, "the windowed exe was not built"
    return windowed[0]


def _bundles_brand_assets(result: _SpecRun) -> bool:
    return any(destination == "openoctopus_client/assets" for _src, destination, *_ in result.datas)


class PyInstallerSpecTests(unittest.TestCase):
    def test_windows_spec_rejects_each_missing_winpty_native_file(self) -> None:
        for missing in WINPTY_NATIVE_FILES:
            with self.subTest(missing=missing):
                with self.assertRaises(RuntimeError):
                    _run_windows_spec(WINPTY_NATIVE_FILES - {missing})

    def test_windows_spec_accepts_complete_winpty_native_bundle(self) -> None:
        _run_windows_spec(WINPTY_NATIVE_FILES)

    def test_windows_spec_embeds_the_octopus_exe_icon(self) -> None:
        result = _run_spec("win32", WINPTY_NATIVE_FILES)
        icon = _windowed_call(result).get("icon")
        assert isinstance(icon, str) and icon.endswith("ovo-mark.ico"), icon
        assert _bundles_brand_assets(result)

    def test_macos_spec_embeds_the_octopus_app_icon(self) -> None:
        result = _run_spec("darwin", WINPTY_NATIVE_FILES)
        icon = _windowed_call(result).get("icon")
        assert isinstance(icon, str) and icon.endswith("ovo-mark.icns"), icon
        assert _bundles_brand_assets(result)


class FrozenRuntimeSmokeTests(unittest.TestCase):
    @staticmethod
    def _bundle(native_files: Collection[str]) -> tuple[tempfile.TemporaryDirectory[str], Path]:
        temporary = tempfile.TemporaryDirectory()
        root = Path(temporary.name)
        binary = root / "openoctopus-client.exe"
        binary.touch()
        native_root = root / "_internal" / "winpty"
        native_root.mkdir(parents=True)
        for name in native_files:
            (native_root / name).touch()
        return temporary, binary

    @staticmethod
    def _icon_bundle(
        names: Collection[str], *, macos: bool = False
    ) -> tuple[tempfile.TemporaryDirectory[str], Path]:
        temporary = tempfile.TemporaryDirectory()
        root = Path(temporary.name)
        if macos:
            # Code signing splits an .app: executables under Contents/MacOS,
            # collected data under Contents/Resources.
            binary = root / "OpenOctopus Client.app" / "Contents" / "MacOS" / "openoctopus-core"
            assets = (
                root / "OpenOctopus Client.app" / "Contents" / "Resources"
                / "openoctopus_client" / "assets"
            )
        else:
            binary = root / "openoctopus-client.exe"
            assets = root / "_internal" / "openoctopus_client" / "assets"
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.touch()
        assets.mkdir(parents=True)
        for name in names:
            (assets / name).touch()
        return temporary, binary

    def test_runtime_smoke_rejects_each_missing_winpty_native_file(self) -> None:
        from frozen_runtime_smoke import SmokeError, _assert_winpty_native_bundle

        for missing in WINPTY_NATIVE_FILES:
            with self.subTest(missing=missing):
                temporary, binary = self._bundle(WINPTY_NATIVE_FILES - {missing})
                with temporary, self.assertRaises(SmokeError):
                    _assert_winpty_native_bundle(binary)

    def test_runtime_smoke_accepts_complete_winpty_native_bundle(self) -> None:
        from frozen_runtime_smoke import _assert_winpty_native_bundle

        temporary, binary = self._bundle(WINPTY_NATIVE_FILES)
        with temporary:
            _assert_winpty_native_bundle(binary)

    def test_runtime_smoke_rejects_missing_icon_assets(self) -> None:
        from frozen_runtime_smoke import SmokeError, _assert_icon_assets_bundle

        temporary, binary = self._icon_bundle({"ovo-mark.png", "ovo-mark.ico"})
        with temporary, self.assertRaises(SmokeError):
            _assert_icon_assets_bundle(binary)

    def test_runtime_smoke_accepts_complete_icon_assets(self) -> None:
        from frozen_runtime_smoke import _assert_icon_assets_bundle

        temporary, binary = self._icon_bundle(
            {
                "ovo-mark.png",
                "ovo-mark-256.png",
                "ovo-mark-512.png",
                "ovo-mark.ico",
                "ovo-mark.icns",
            }
        )
        with temporary:
            _assert_icon_assets_bundle(binary)

    def test_runtime_smoke_accepts_macos_bundle_layout(self) -> None:
        from frozen_runtime_smoke import _assert_icon_assets_bundle

        temporary, binary = self._icon_bundle(
            {
                "ovo-mark.png",
                "ovo-mark-256.png",
                "ovo-mark-512.png",
                "ovo-mark.ico",
                "ovo-mark.icns",
            },
            macos=True,
        )
        with temporary:
            _assert_icon_assets_bundle(binary)

    def test_runtime_smoke_rejects_missing_icons_in_macos_bundle(self) -> None:
        from frozen_runtime_smoke import SmokeError, _assert_icon_assets_bundle

        temporary, binary = self._icon_bundle({"ovo-mark.png"}, macos=True)
        with temporary, self.assertRaises(SmokeError):
            _assert_icon_assets_bundle(binary)


if __name__ == "__main__":
    unittest.main()
