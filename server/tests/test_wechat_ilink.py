from __future__ import annotations

import asyncio
import base64
import json
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.hazmat.primitives import padding as crypto_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.channels.adapters.wechat_ilink import (
    ILinkAuthExpiredError,
    ILinkClient,
    ILinkInboundMessage,
    PersonalWeChatAdapter,
    decrypt_ilink_media,
)
from openctopus_server.channels.qr_svg import _VERSION_SPECS, encode_qr_matrix, render_qr_data_uri
from openctopus_server.channels.router import ChannelDeliveryRouter, TargetFenceFailure
from openctopus_server.channels.types import DeliveryAction, OutboundMessage
from openctopus_server.channels.wechat_manager import (
    WeChatManager,
    WeChatQRSessionNotFoundError,
)
from openctopus_server.db.models import (
    ChannelDeliveryAction,
    ChannelMessageReceipt,
    Session,
    TurnRun,
    User,
    UserWeChatConnection,
)


def test_qr_svg_versions_1_to_10_and_bch_version_bits() -> None:
    rem = 7 << 12
    for shift in range(5, -1, -1):
        if rem & (1 << (shift + 12)):
            rem ^= 0x1F25 << shift
    assert ((7 << 12) | rem) == 0x07C94

    for spec in _VERSION_SPECS:
        version, total_data, g1b, g1c, g2b, g2c, _ecc, _rem = spec
        assert g1b * g1c + g2b * g2c == total_data
        count_bits = 8 if version <= 9 else 16
        max_bytes = (total_data * 8 - 4 - count_bits) // 8
        matrix = encode_qr_matrix(b"A" * max_bytes)
        assert len(matrix) == version * 4 + 17

    uri = render_qr_data_uri("https://liteapp.weixin.qq.com/q/test?k=1")
    assert uri.startswith("data:image/svg+xml;utf8,")
    assert "%3Csvg" in uri


def test_decrypt_ilink_media_ecb() -> None:
    key = bytes(range(16))
    plaintext = b"ilink decrypted bytes"
    padder = crypto_padding.PKCS7(128).padder()
    padded = padder.update(plaintext) + padder.finalize()
    cipher = Cipher(algorithms.AES(key), modes.ECB())
    enc = cipher.encryptor()
    ciphertext = enc.update(padded) + enc.finalize()

    assert decrypt_ilink_media(ciphertext, key.hex()) == plaintext
    b64_key = base64.b64encode(key).decode("ascii")
    assert decrypt_ilink_media(ciphertext, b64_key) == plaintext


async def test_ilink_client_protocol_headers_and_auth_expiry() -> None:
    seen_headers: list[dict[str, str]] = []
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        seen_headers.append(dict(request.headers))
        if request.url.path.endswith("/get_bot_qrcode"):
            return httpx.Response(
                200,
                json={"qrcode": "qr-1", "qrcode_img_content": "https://liteapp.weixin.qq.com/q/1"},
            )
        if request.url.path.endswith("/get_qrcode_status"):
            return httpx.Response(
                200,
                json={
                    "status": "confirmed",
                    "bot_token": "tok-123",
                    "ilink_bot_id": "bot-1@im.wechat",
                    "ilink_user_id": "user-1@im.wechat",
                    "baseurl": "https://ilinkai.weixin.qq.com",
                },
            )
        if request.url.path.endswith("/getupdates"):
            body = json.loads(request.content.decode())
            if body.get("get_updates_buf") == "expired-cursor":
                return httpx.Response(200, json={"errcode": -14, "errmsg": "session timeout"})
            return httpx.Response(
                200,
                json={
                    "errcode": 0,
                    "get_updates_buf": "cursor-2",
                    "msgs": [
                        {
                            "message_id": "m-1",
                            "from_user_id": "user-1@im.wechat",
                            "context_token": "ctx-999",
                            "message_type": 1,
                            "item_list": [{"type": 1, "text_item": {"text": "hi OvO"}}],
                        }
                    ],
                },
            )
        if request.url.path.endswith("/sendmessage"):
            return httpx.Response(200, json={"errcode": 0, "message_id": "out-1"})
        raise AssertionError(f"Unexpected path: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = ILinkClient(http_client=http_client)
        qr = await client.get_bot_qrcode()
        assert qr.qrcode == "qr-1"

        status = await client.get_qrcode_status("qr-1")
        assert status.status == "confirmed"
        assert status.bot_token == "tok-123"

        updates = await client.get_updates(bot_token="tok-123", get_updates_buf="cursor-1")
        assert updates.get_updates_buf == "cursor-2"
        assert len(updates.messages) == 1
        assert updates.messages[0].text == "hi OvO"
        assert updates.messages[0].context_token == "ctx-999"

        assert seen_headers[-1]["authorizationtype"] == "ilink_bot_token"
        assert seen_headers[-1]["authorization"] == "Bearer tok-123"
        assert base64.b64decode(seen_headers[-1]["x-wechat-uin"]).decode().isdigit()

        msg_id = await client.send_message(
            bot_token="tok-123",
            to_user_id="user-1@im.wechat",
            context_token="ctx-999",
            text="pong",
        )
        assert msg_id == "out-1"

        with pytest.raises(ILinkAuthExpiredError):
            await client.get_updates(bot_token="tok-123", get_updates_buf="expired-cursor")


class _FakeRuntime:
    def __init__(self) -> None:
        self.runner_instance_id = uuid4()
        self.scheduled: list[Any] = []

    @asynccontextmanager
    async def session_operation(self, session_id: UUID):
        del session_id
        yield

    async def schedule(self, accepted: Any) -> None:
        self.scheduled.append(accepted)


async def test_wechat_manager_qr_isolation_inbound_dedupe_and_delivery(
    pg_engine: AsyncEngine,
) -> None:
    user_a_id = uuid4()
    user_b_id = uuid4()
    user_a = User(
        id=user_a_id,
        email="alice@example.com",
        password_hash="hash",
        name="Alice",
        timezone="UTC",
        is_admin=False,
    )
    user_b = User(
        id=user_b_id,
        email="bob@example.com",
        password_hash="hash",
        name="Bob",
        timezone="UTC",
        is_admin=False,
    )
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        db.add_all([user_a, user_b])
        await db.commit()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/get_bot_qrcode"):
            return httpx.Response(
                200,
                json={"qrcode": "qr-abc", "qrcode_img_content": "https://liteapp.weixin.qq.com/q/abc"},
            )
        if request.url.path.endswith("/get_qrcode_status"):
            return httpx.Response(
                200,
                json={
                    "status": "confirmed",
                    "bot_token": "tok-alice",
                    "ilink_bot_id": "bot-alice@im.wechat",
                    "ilink_user_id": "wx-alice@im.wechat",
                    "baseurl": "https://ilinkai.weixin.qq.com",
                },
            )
        if request.url.path.endswith("/getupdates"):
            await asyncio.sleep(0.05)
            return httpx.Response(200, json={"errcode": 0, "get_updates_buf": "buf-1", "msgs": []})
        if request.url.path.endswith("/sendtyping"):
            return httpx.Response(200, json={"errcode": 0})
        if request.url.path.endswith("/sendmessage"):
            body = json.loads(request.content.decode())
            assert body["msg"]["context_token"] == "ctx-alice-1"
            assert body["msg"]["to_user_id"] == "wx-alice@im.wechat"
            return httpx.Response(200, json={"errcode": 0, "message_id": "wx-out-1"})
        raise AssertionError(f"Unexpected iLink request: {request.url}")

    runtime = _FakeRuntime()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        manager = WeChatManager(
            pg_engine,
            runtime=runtime,
            client=ILinkClient(http_client=http_client),
        )
        try:
            started = await manager.start_qr_login(user_a.id)
            assert started.qrcode_data_uri.startswith("data:image/svg+xml;utf8,")

            # Strict isolation: User B cannot poll User A's QR session
            with pytest.raises(WeChatQRSessionNotFoundError):
                await manager.poll_qr_status(user_b.id, started.session_id)

            polled = await manager.poll_qr_status(user_a.id, started.session_id)
            assert polled.status == "confirmed"
            assert polled.connection is not None
            assert polled.connection.ilink_user_id == "wx-alice@im.wechat"

            entry = manager._runtimes[user_a.id]
            inbound_msg = ILinkInboundMessage(
                message_id="wx-msg-1",
                from_user_id="wx-alice@im.wechat",
                to_user_id="bot-alice@im.wechat",
                context_token="ctx-alice-1",
                text="hello from wechat",
            )
            assert await manager.process_inbound_message(entry, inbound_msg) is True
            # Duplicate delivery must be ignored
            assert await manager.process_inbound_message(entry, inbound_msg) is False
            assert len(runtime.scheduled) == 1

            async with AsyncSession(pg_engine, expire_on_commit=False) as db:
                sess = await db.scalar(select(Session).where(Session.user_id == user_a.id))
                assert sess is not None and sess.channel == "wechat"
                session_id = sess.id
                receipt = await db.scalar(
                    select(ChannelMessageReceipt).where(
                        ChannelMessageReceipt.user_id == user_a.id,
                        ChannelMessageReceipt.channel == "wechat",
                    )
                )
                assert receipt is not None
                turn_id = await db.scalar(
                    select(TurnRun.id).where(
                        TurnRun.session_id == session_id,
                        TurnRun.status == "running",
                    )
                )
                assert turn_id is not None

            adapter = manager.adapter_for_user(user_a.id, entry.binding_generation)
            assert isinstance(adapter, PersonalWeChatAdapter)
            assert manager.adapter_for_user(user_a.id, entry.binding_generation) is adapter

            async def allow_delivery(_message: OutboundMessage) -> TargetFenceFailure | None:
                return None

            router = ChannelDeliveryRouter(
                pg_engine,
                adapter_lookup=lambda _channel: None,
                wechat_adapter_lookup=manager.adapter_for_user,
                issue_fence=allow_delivery,
            )
            delivery_result = await router.deliver(
                OutboundMessage(
                    delivery_key="wechat-router-reply",
                    user_id=user_a.id,
                    turn_id=turn_id,
                    origin="final",
                    channel="wechat",
                    chat_id="wx-alice@im.wechat",
                    binding_generation=entry.binding_generation,
                    content="reply from router",
                ),
                session_id=session_id,
            )
            assert delivery_result.status == "sent"
            assert delivery_result.last_error_code is None
            async with AsyncSession(pg_engine) as db:
                stored_action = await db.scalar(
                    select(ChannelDeliveryAction).where(
                        ChannelDeliveryAction.delivery_id == delivery_result.delivery_id
                    )
                )
                assert stored_action is not None
                assert stored_action.status == "sent"

            issued: list[bool] = []

            async def on_issued() -> None:
                issued.append(True)

            action_res = await adapter.execute_action(
                DeliveryAction(
                    kind="text_message",
                    visible=True,
                    content="reply from OvO",
                    chat_id="wx-alice@im.wechat",
                    idempotency_key="k1",
                ),
                on_issued=on_issued,
            )
            assert action_res.status == "sent"
            assert issued == [True]

            await manager._mark_expired(entry, "session expired")
            status_after = await manager.get_status(user_a.id)
            assert status_after.status == "expired"
            assert status_after.last_error == "session expired"

            await manager.disconnect(user_a.id)
            disconnected = await manager.get_status(user_a.id)
            assert disconnected.status == "disconnected"
        finally:
            await manager.stop()


async def test_wechat_personal_api_routes_and_user_isolation(
    pg_engine: AsyncEngine,
    test_app: Any,
) -> None:
    app = test_app
    user_a_id: UUID | None = None

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/get_bot_qrcode"):
            return httpx.Response(
                200,
                json={"qrcode": "qr-api", "qrcode_img_content": "https://liteapp.weixin.qq.com/q/api"},
            )
        if request.url.path.endswith("/get_qrcode_status"):
            return httpx.Response(
                200,
                json={
                    "status": "wait",
                },
            )
        raise AssertionError(f"Unexpected iLink request: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
        manager = WeChatManager(pg_engine, runtime=None, client=ILinkClient(http_client=mock_http))
        app.state.wechat_manager = manager
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
            ) as client_a, AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
            ) as client_b:
                reg_a = await client_a.post(
                    "/api/auth/register",
                    json={"email": "a@example.com", "password": "password123", "name": "A"},
                )
                assert reg_a.status_code == 201
                await client_a.post(
                    "/api/auth/login",
                    json={"email": "a@example.com", "password": "password123"},
                )
                me_a = await client_a.get("/api/me")
                user_a_id = UUID(me_a.json()["id"])

                await client_b.post(
                    "/api/auth/register",
                    json={"email": "b@example.com", "password": "password123", "name": "B"},
                )
                await client_b.post(
                    "/api/auth/login",
                    json={"email": "b@example.com", "password": "password123"},
                )

                initial = await client_a.get("/api/channels/wechat/personal")
                assert initial.status_code == 200
                assert initial.json()["status"] == "disconnected"

                started = await client_a.post("/api/channels/wechat/personal/qr")
                assert started.status_code == 200
                qr_payload = started.json()
                assert qr_payload["qrcode_data_uri"].startswith("data:image/svg+xml;utf8,")
                sid = qr_payload["session_id"]

                # User B gets 404 on User A's QR session
                forbidden_poll = await client_b.get(f"/api/channels/wechat/personal/qr/{sid}")
                assert forbidden_poll.status_code == 404

                poll_a = await client_a.get(f"/api/channels/wechat/personal/qr/{sid}")
                assert poll_a.status_code == 200
                assert poll_a.json()["status"] == "wait"

                # Seed connected row for User A and verify DELETE clears only User A
                assert user_a_id is not None
                async with AsyncSession(pg_engine) as db:
                    db.add(
                        UserWeChatConnection(
                            user_id=user_a_id,
                            ilink_bot_id="b1",
                            ilink_user_id="u1",
                            bot_token="t1",
                            binding_generation=uuid4(),
                            status="connected",
                        )
                    )
                    await db.commit()

                conn_get = await client_a.get("/api/channels/wechat/personal")
                assert conn_get.status_code == 200
                assert conn_get.json()["status"] == "connected"

                conn_b = await client_b.get("/api/channels/wechat/personal")
                assert conn_b.status_code == 200
                assert conn_b.json()["status"] == "disconnected"

                del_resp = await client_a.delete("/api/channels/wechat/personal")
                assert del_resp.status_code == 204
                conn_after = await client_a.get("/api/channels/wechat/personal")
                assert conn_after.json()["status"] == "disconnected"
        finally:
            await manager.stop()
