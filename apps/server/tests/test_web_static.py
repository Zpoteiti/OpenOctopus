"""Static web-UI hosting tests (Phase 3 P3-PR1).

The server optionally serves ``apps/web/dist``: explicit ``OVO_WEB_DIST_DIR``
wins, then the repo-checkout layout, then ``/app/web-dist`` (Docker). When no
build output exists the server runs API-only (the historical behaviour).
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from httpx import ASGITransport

from ovo_server.core.config import Settings
from ovo_server.main import _resolve_web_dist, create_app

INDEX_HTML = (
    "<!doctype html><html><head><title>ovo</title></head>"
    "<body>OVOWEB-STATIC-OK</body></html>"
)


@pytest.fixture
def fake_dist(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text(INDEX_HTML, encoding="utf-8")
    assets = dist / "assets"
    assets.mkdir()
    (assets / "app.js").write_text("console.log('ovo');", encoding="utf-8")
    return dist


def test_resolve_web_dist_prefers_explicit_then_auto_detect(
    fake_dist: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 1) Explicit OVO_WEB_DIST_DIR wins.
    monkeypatch.setenv("OVO_WEB_DIST_DIR", str(fake_dist))
    assert _resolve_web_dist(Settings()) == fake_dist

    # 2) A missing explicit directory falls through to auto-detection (the
    #    repo checkout may or may not carry a build — either answer is valid).
    monkeypatch.setenv("OVO_WEB_DIST_DIR", str(tmp_path / "does-not-exist"))
    resolved = _resolve_web_dist(Settings())
    assert resolved is None or (resolved.is_dir() and (resolved / "index.html").is_file())


async def test_static_hosting_serves_spa_and_assets(
    fake_dist: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OVO_WEB_DIST_DIR", str(fake_dist))
    app = create_app()
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        root = await client.get("/")
        assert root.status_code == 200
        assert "OVOWEB-STATIC-OK" in root.text

        asset = await client.get("/assets/app.js")
        assert asset.status_code == 200
        assert "ovo" in asset.text

        # API routes still win over the catch-all mount.
        api = await client.get("/api/v2/definitely-not-a-route")
        assert api.status_code == 404
