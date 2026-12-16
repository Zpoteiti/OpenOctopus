from __future__ import annotations

from functools import lru_cache
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse

from openctopus_server.config import resolve_public_base_url

router = APIRouter(tags=["Install"])

_INSTALL_ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets" / "install"
_DEFAULT_RELEASE_REPO = "Zpoteiti/OpenOctopus"
_FALLBACK_VERSION = "0.1.1"


@lru_cache(maxsize=2)
def _load_template(filename: str) -> str:
    return (_INSTALL_ASSETS_DIR / filename).read_text(encoding="utf-8")


def _default_server_version() -> str:
    try:
        return package_version("openoctopus-server")
    except PackageNotFoundError:
        return _FALLBACK_VERSION


def _render_template(filename: str, request: Request) -> str:
    server_url = resolve_public_base_url(str(request.base_url).rstrip("/")).rstrip("/")
    template = _load_template(filename)
    return (
        template.replace("__OPENOCTOPUS_DEFAULT_SERVER__", server_url)
        .replace("__OPENOCTOPUS_DEFAULT_VERSION__", _default_server_version())
        .replace("__OPENOCTOPUS_DEFAULT_REPO__", _DEFAULT_RELEASE_REPO)
    )


@router.get("/install.sh", include_in_schema=False)
async def get_unix_installer(request: Request) -> PlainTextResponse:
    return PlainTextResponse(
        content=_render_template("install.sh", request),
        media_type="text/x-shellscript; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/install.ps1", include_in_schema=False)
async def get_windows_installer(request: Request) -> PlainTextResponse:
    return PlainTextResponse(
        content=_render_template("install.ps1", request),
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )
