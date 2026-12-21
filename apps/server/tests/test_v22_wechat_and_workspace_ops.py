"""v2.2 backend tests: pure-Python QR SVG, WeChat iLink QR flow, and workspace ops.

ZERO real network calls — iLink endpoints are mocked via ``httpx.MockTransport``.
"""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from ovo_server.channels.adapters import WeChatAdapter
from ovo_server.channels.qr_svg import render_qr_data_uri
from ovo_server.channels.wechat_ilink import ILinkClient, WeChatILinkManager
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from ovo_server.models import ChannelConnection
from tests.conftest import auth_header, register_user


class _CaptureTransport:
    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.calls: list[tuple[str, dict[str, object], dict[str, str]]] = []

    async def post(
        self,
        url: str,
        *,
        json_body: dict[str, object],
        headers: dict[str, str],
    ) -> int:
        self.calls.append((url, json_body, headers))
        return self.status


# -- 1) pure-Python QR SVG -------------------------------------------------------------


def test_render_qr_data_uri_svg_and_passthrough() -> None:
    uri = render_qr_data_uri("https://ilinkai.weixin.qq.com/qr/demo-123")
    assert uri.startswith("data:image/svg+xml;utf8,")
    assert "%3Csvg" in uri

    existing = "data:image/png;base64,iVBORw0KGgo="
    assert render_qr_data_uri(existing) == existing


# -- 2) WeChat iLink QR lifecycle + ownership guard ------------------------------------


async def test_wechat_ilink_qr_flow_and_ownership(
    api_client: httpx.AsyncClient,
    settings: Settings,
    database: Database,
    bus: NatsBus,
) -> None:
    from ovo_server.api.v2.channels import bind_router

    polls = iter(
        [
            {"status": "wait"},
            {"status": "scaned"},
            {
                "status": "confirmed",
                "bot_token": "ilink-tok-secret",
                "ilink_bot_id": "bot-42",
                "ilink_user_id": "wx-user-99",
                "baseurl": "https://ilinkai.weixin.qq.com",
            },
        ]
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ilink/bot/get_bot_qrcode":
            return httpx.Response(
                200,
                json={
                    "qrcode": "qr-abc",
                    "qrcode_img_content": "https://ilinkai.weixin.qq.com/qr/abc",
                },
            )
        if request.url.path == "/ilink/bot/get_qrcode_status":
            assert request.headers.get("iLink-App-ClientVersion") == "1"
            assert request.url.params.get("qrcode") == "qr-abc"
            return httpx.Response(200, json=next(polls))
        raise AssertionError(f"unexpected iLink request: {request.url}")

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    manager = WeChatILinkManager(
        settings,
        database,
        bus,
        client=ILinkClient(http_client=mock_http),
    )
    local_app = FastAPI()
    local_app.state.settings = settings
    local_app.state.database = database
    local_app.state.bus = bus
    local_app.state.wechat_manager = manager
    local_app.include_router(bind_router, prefix="/api/v2")
    local_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=local_app),
        base_url="http://testserver",
    )
    try:
        alice_token, _ = await register_user(api_client, display_name="WeChat Alice")
        bob_token, _ = await register_user(api_client, display_name="WeChat Bob")

        initial = await local_client.get(
            "/api/v2/channels/wechat/personal", headers=auth_header(alice_token)
        )
        assert initial.status_code == 200, initial.text
        assert initial.json()["status"] == "disconnected"

        started = await local_client.post(
            "/api/v2/channels/wechat/personal/qr", headers=auth_header(alice_token)
        )
        assert started.status_code == 200, started.text
        qr = started.json()
        assert qr["session_id"]
        assert qr["qrcode_data_uri"].startswith("data:image/svg+xml;utf8,")
        assert qr["qrcode_url"] == "https://ilinkai.weixin.qq.com/qr/abc"
        assert qr["expires_at"]

        # Ownership guard: another user cannot poll Alice's QR session.
        hijack = await local_client.get(
            f"/api/v2/channels/wechat/personal/qr/{qr['session_id']}",
            headers=auth_header(bob_token),
        )
        assert hijack.status_code == 404

        p1 = await local_client.get(
            f"/api/v2/channels/wechat/personal/qr/{qr['session_id']}",
            headers=auth_header(alice_token),
        )
        assert p1.status_code == 200
        assert p1.json() == {"status": "wait", "connection": None}

        p2 = await local_client.get(
            f"/api/v2/channels/wechat/personal/qr/{qr['session_id']}",
            headers=auth_header(alice_token),
        )
        assert p2.status_code == 200
        assert p2.json() == {"status": "scaned", "connection": None}

        p3 = await local_client.get(
            f"/api/v2/channels/wechat/personal/qr/{qr['session_id']}",
            headers=auth_header(alice_token),
        )
        assert p3.status_code == 200, p3.text
        confirmed = p3.json()
        assert confirmed["status"] == "confirmed"
        assert confirmed["connection"]["status"] == "connected"
        assert confirmed["connection"]["ilink_user_id"] == "wx-user-99"
        assert confirmed["connection"]["ilink_bot_id"] == "bot-42"

        # Status reflects connected state; encrypted connection exists in PG.
        status_after = await local_client.get(
            "/api/v2/channels/wechat/personal", headers=auth_header(alice_token)
        )
        assert status_after.status_code == 200
        assert status_after.json()["status"] == "connected"
        conn_id = uuid.UUID(str(status_after.json()["connection_id"]))
        async with database.session() as db:
            row = await db.get(ChannelConnection, conn_id)
            assert row is not None and row.kind == "wechat" and row.enabled is True
            assert "ilink-tok-secret" not in row.credentials

        # Disconnect deletes the iLink connection and clears status.
        deleted = await local_client.delete(
            "/api/v2/channels/wechat/personal", headers=auth_header(alice_token)
        )
        assert deleted.status_code == 204
        final_status = await local_client.get(
            "/api/v2/channels/wechat/personal", headers=auth_header(alice_token)
        )
        assert final_status.status_code == 200
        assert final_status.json()["status"] == "disconnected"
        async with database.session() as db:
            remaining = (
                await db.execute(
                    select(ChannelConnection).where(ChannelConnection.id == conn_id)
                )
            ).scalar_one_or_none()
            assert remaining is None
    finally:
        await manager.stop()
        await local_client.aclose()
        await mock_http.aclose()


async def test_wechat_adapter_send_ilink_mode() -> None:
    adapter = WeChatAdapter()
    transport = _CaptureTransport(status=200)
    status_code = await adapter.send(
        {
            "mode": "ilink",
            "bot_token": "tok-xyz",
            "base_url": "https://ilinkai.weixin.qq.com",
            "last_context_token": "ctx-1",
        },
        chat_id="wx-user-1",
        text="hello from OvO",
        transport=transport,
    )
    assert status_code == 200
    assert len(transport.calls) == 1
    url, body, headers = transport.calls[0]
    assert url == "https://ilinkai.weixin.qq.com/ilink/bot/sendmessage"
    assert headers["AuthorizationType"] == "ilink_bot_token"
    assert headers["Authorization"] == "Bearer tok-xyz"
    assert body["msg"]["to_user_id"] == "wx-user-1"  # type: ignore[index]
    assert body["msg"]["context_token"] == "ctx-1"  # type: ignore[index]


async def test_ilink_client_send_message_mocked() -> None:
    captured: list[dict[str, object]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        assert request.headers.get("Authorization") == "Bearer tok-123"
        return httpx.Response(200, json={"ret": 0})

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    try:
        client = ILinkClient(http_client=mock_http)
        msg_id = await client.send_message(
            bot_token="tok-123",
            to_user_id="wx-u",
            context_token="ctx-u",
            text="hi",
        )
        assert msg_id
        assert len(captured) == 1
    finally:
        await mock_http.aclose()


# -- 3) workspace mkdir / copy / move --------------------------------------------------


async def test_workspace_mkdir_copy_move_and_acl(api_client: httpx.AsyncClient) -> None:
    owner_token, _ = await register_user(api_client, display_name="WS Ops Owner")
    viewer_token, viewer_json = await register_user(api_client, display_name="WS Ops Viewer")

    listing = await api_client.get("/api/v2/workspaces", headers=auth_header(owner_token))
    assert listing.status_code == 200
    ws_id = str(listing.json()[0]["id"])

    # Share read-only to viewer.
    share = await api_client.post(
        f"/api/v2/workspaces/{ws_id}/shares",
        headers=auth_header(owner_token),
        json={"grantee_type": "user", "grantee_id": str(viewer_json["id"]), "role": "viewer"},
    )
    assert share.status_code == 201, share.text

    # mkdir.
    mk = await api_client.post(
        f"/api/v2/workspaces/{ws_id}/files/mkdir",
        headers=auth_header(owner_token),
        json={"path": "docs"},
    )
    assert mk.status_code == 200, mk.text
    assert mk.json() == {"workspace_id": ws_id, "path": "docs", "written": True}

    root = await api_client.get(
        f"/api/v2/workspaces/{ws_id}/files", headers=auth_header(owner_token)
    )
    assert root.status_code == 200
    assert any(e["path"] == "docs" and e["is_dir"] for e in root.json()["entries"])

    # Seed file inside docs/.
    w = await api_client.post(
        f"/api/v2/workspaces/{ws_id}/files",
        headers=auth_header(owner_token),
        json={"path": "docs/a.md", "content": "alpha"},
    )
    assert w.status_code == 200

    # Copy single file.
    cp_file = await api_client.post(
        f"/api/v2/workspaces/{ws_id}/files/copy",
        headers=auth_header(owner_token),
        json={"source_path": "docs/a.md", "destination_path": "docs/b.md"},
    )
    assert cp_file.status_code == 200, cp_file.text
    read_b = await api_client.get(
        f"/api/v2/workspaces/{ws_id}/files/content?path=docs/b.md",
        headers=auth_header(owner_token),
    )
    assert read_b.status_code == 200 and read_b.json()["content"] == "alpha"

    # Copy folder recursively.
    cp_dir = await api_client.post(
        f"/api/v2/workspaces/{ws_id}/files/copy",
        headers=auth_header(owner_token),
        json={"source_path": "docs", "destination_path": "docs-copy"},
    )
    assert cp_dir.status_code == 200, cp_dir.text
    copied_read = await api_client.get(
        f"/api/v2/workspaces/{ws_id}/files/content?path=docs-copy/b.md",
        headers=auth_header(owner_token),
    )
    assert copied_read.status_code == 200 and copied_read.json()["content"] == "alpha"

    # Rename single file (move).
    mv_file = await api_client.post(
        f"/api/v2/workspaces/{ws_id}/files/move",
        headers=auth_header(owner_token),
        json={"source_path": "docs/b.md", "destination_path": "docs/c.md"},
    )
    assert mv_file.status_code == 200, mv_file.text
    gone_b = await api_client.get(
        f"/api/v2/workspaces/{ws_id}/files/content?path=docs/b.md",
        headers=auth_header(owner_token),
    )
    assert gone_b.status_code == 404
    read_c = await api_client.get(
        f"/api/v2/workspaces/{ws_id}/files/content?path=docs/c.md",
        headers=auth_header(owner_token),
    )
    assert read_c.status_code == 200 and read_c.json()["content"] == "alpha"

    # Move folder recursively.
    mv_dir = await api_client.post(
        f"/api/v2/workspaces/{ws_id}/files/move",
        headers=auth_header(owner_token),
        json={"source_path": "docs-copy", "destination_path": "archive"},
    )
    assert mv_dir.status_code == 200, mv_dir.text
    arch_read = await api_client.get(
        f"/api/v2/workspaces/{ws_id}/files/content?path=archive/a.md",
        headers=auth_header(owner_token),
    )
    assert arch_read.status_code == 200 and arch_read.json()["content"] == "alpha"
    old_dir_file = await api_client.get(
        f"/api/v2/workspaces/{ws_id}/files/content?path=docs-copy/a.md",
        headers=auth_header(owner_token),
    )
    assert old_dir_file.status_code == 404

    # Self-nesting rejected (400).
    for ep in ("copy", "move"):
        nest = await api_client.post(
            f"/api/v2/workspaces/{ws_id}/files/{ep}",
            headers=auth_header(owner_token),
            json={"source_path": "docs", "destination_path": "docs/sub"},
        )
        assert nest.status_code == 400, nest.text

    # Missing source rejected (404).
    missing = await api_client.post(
        f"/api/v2/workspaces/{ws_id}/files/copy",
        headers=auth_header(owner_token),
        json={"source_path": "no-such-file.txt", "destination_path": "dest.txt"},
    )
    assert missing.status_code == 404

    # Viewer gets 403 on all write ops.
    for ep, payload in (
        ("mkdir", {"path": "viewer-dir"}),
        ("copy", {"source_path": "docs/a.md", "destination_path": "docs/v.md"}),
        ("move", {"source_path": "docs/a.md", "destination_path": "docs/v2.md"}),
    ):
        denied = await api_client.post(
            f"/api/v2/workspaces/{ws_id}/files/{ep}",
            headers=auth_header(viewer_token),
            json=payload,
        )
        assert denied.status_code == 403, f"{ep}: {denied.status_code}"


@pytest.mark.asyncio
async def test_wechat_manager_start_noop_in_test_mode(
    settings: Settings, database: Database, bus: NatsBus
) -> None:
    test_settings = settings.model_copy(update={"test_mode": True})
    manager = WeChatILinkManager(test_settings, database, bus)
    await manager.start()
    await manager.stop()
