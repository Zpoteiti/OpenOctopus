"""PR B tests: user/session preferences, batch delete, Layer 1 & Layer 2 channel controls."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from sqlalchemy import select

from ovo_server.channels.adapters import TelegramAdapter
from ovo_server.channels.commands import (
    handle_callback_action,
    handle_channel_command,
    parse_channel_command,
)
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.security import encrypt_secret
from ovo_server.models import (
    ChannelConnection,
    ChannelIdentity,
    ModelConnection,
    SessionMember,
    TeamMember,
    TeamRole,
    User,
)
from tests.conftest import auth_header, register_user, unique_name
from tests.fake_model import ScriptedModel, final_message


class RecordingTransport:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def post(self, url: str, *, json_body: dict[str, Any], headers: dict[str, str]) -> int:
        self.calls.append({"url": url, "json": json_body, "headers": headers})
        return 200


def test_parse_channel_command_strict_single_line() -> None:
    assert parse_channel_command("/models") is not None
    assert parse_channel_command("/models@OvOBot") is not None
    assert parse_channel_command("/model glm high") is not None
    assert parse_channel_command("/perm turbo") is not None
    assert parse_channel_command("/permissions read_only") is not None
    assert parse_channel_command("/effort high") is not None
    assert parse_channel_command("/think xhigh") is not None
    assert parse_channel_command("/status") is not None
    assert parse_channel_command("/help") is not None

    # Never strip slash tokens embedded in normal prose or multi-line messages.
    assert parse_channel_command("hello /models") is None
    assert parse_channel_command("/models\nplease explain LLMs") is None
    assert parse_channel_command("please use /perm turbo to run this") is None
    assert parse_channel_command("/unknown foo") is None
    assert parse_channel_command("") is None


@pytest.mark.asyncio
async def test_favorite_models_and_per_session_prefs(
    api_client: httpx.AsyncClient,
    scripted_factory: Any,
) -> None:
    token, _ = await register_user(api_client, display_name="Prefs User")
    team_resp = await api_client.post(
        "/api/v2/teams", headers=auth_header(token), json={"name": unique_name("PrefsOrg")}
    )
    assert team_resp.status_code == 201, team_resp.text
    team_id = team_resp.json()["id"]

    conn_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/model-connections",
        headers=auth_header(token),
        json={
            "name": "test-openai",
            "provider": "openai",
            "default_model": "gpt-4o-mini",
            "api_key": "sk-test-dummy",
            "is_default": True,
        },
    )
    assert conn_resp.status_code == 201, conn_resp.text
    conn_id = conn_resp.json()["id"]

    fav_key = f"{conn_id}::gpt-4o-mini"
    pref_resp = await api_client.patch(
        "/api/v2/auth/me/preferences",
        headers=auth_header(token),
        json={
            "default_permission_mode": "read_only",
            "favorite_models": [fav_key, fav_key, "  ", f"{conn_id}::gpt-4o"],
        },
    )
    assert pref_resp.status_code == 200, pref_resp.text
    assert pref_resp.json()["favorite_models"] == [fav_key, f"{conn_id}::gpt-4o"]

    me_resp = await api_client.get("/api/v2/auth/me", headers=auth_header(token))
    assert me_resp.status_code == 200
    assert me_resp.json()["favorite_models"] == [fav_key, f"{conn_id}::gpt-4o"]
    assert me_resp.json()["default_permission_mode"] == "read_only"

    # First session: send message with explicit model + variant + turbo permission.
    s1_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=auth_header(token),
        json={"title": "Session 1"},
    )
    assert s1_resp.status_code == 201, s1_resp.text
    s1_id = s1_resp.json()["id"]

    scripted_factory(lambda _cfg: ScriptedModel(responses=[final_message("ok-1")]))
    msg_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{s1_id}/messages",
        headers=auth_header(token),
        json={
            "content": "hello",
            "connection_id": conn_id,
            "model_name": "gpt-4o-mini",
            "variant": "high",
            "permission_mode": "turbo",
        },
    )
    assert msg_resp.status_code == 201, msg_resp.text

    detail1 = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions/{s1_id}", headers=auth_header(token)
    )
    assert detail1.status_code == 200, detail1.text
    d1 = detail1.json()
    assert d1["model_connection_id"] == conn_id
    assert d1["model_name"] == "gpt-4o-mini"
    assert d1["model_variant"] == "high"
    assert d1["session_permission_mode"] == "turbo"
    assert d1["permission_mode"] == "turbo"

    # User's global last-used model is updated while default_permission_mode stays read_only.
    me_after = (await api_client.get("/api/v2/auth/me", headers=auth_header(token))).json()
    assert me_after["last_model_connection_id"] == conn_id
    assert me_after["last_model_name"] == "gpt-4o-mini"
    assert me_after["last_model_variant"] == "high"
    assert me_after["default_permission_mode"] == "read_only"

    # Second session starts clean: no per-session override, inherits read_only default.
    s2_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=auth_header(token),
        json={"title": "Session 2"},
    )
    assert s2_resp.status_code == 201
    s2_id = s2_resp.json()["id"]
    detail2 = (
        await api_client.get(
            f"/api/v2/teams/{team_id}/sessions/{s2_id}", headers=auth_header(token)
        )
    ).json()
    assert detail2["model_connection_id"] is None
    assert detail2["session_permission_mode"] is None
    assert detail2["permission_mode"] == "read_only"


@pytest.mark.asyncio
async def test_batch_delete_sessions_enforces_roles(
    api_client: httpx.AsyncClient,
    database: Database,
) -> None:
    owner_token, _ = await register_user(api_client, display_name="Batch Owner")
    member_token, member_json = await register_user(api_client, display_name="Batch Member")
    member_uid = uuid.UUID(str(member_json["id"]))

    team_resp = await api_client.post(
        "/api/v2/teams", headers=auth_header(owner_token), json={"name": unique_name("BatchOrg")}
    )
    assert team_resp.status_code == 201
    team_id = team_resp.json()["id"]

    async with database.session() as db:
        db.add(
            TeamMember(
                team_id=uuid.UUID(team_id),
                user_id=member_uid,
                role=TeamRole.MEMBER,
            )
        )
        await db.commit()

    s_owner_1 = (
        await api_client.post(
            f"/api/v2/teams/{team_id}/sessions",
            headers=auth_header(owner_token),
            json={"title": "Owner 1"},
        )
    ).json()["id"]
    s_owner_2 = (
        await api_client.post(
            f"/api/v2/teams/{team_id}/sessions",
            headers=auth_header(owner_token),
            json={"title": "Owner 2"},
        )
    ).json()["id"]
    s_member = (
        await api_client.post(
            f"/api/v2/teams/{team_id}/sessions",
            headers=auth_header(member_token),
            json={"title": "Member 1"},
        )
    ).json()["id"]

    # Plain member cannot delete owner's session in batch.
    denied = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/batch-delete",
        headers=auth_header(member_token),
        json={"session_ids": [s_member, s_owner_1]},
    )
    assert denied.status_code == 403, denied.text

    # Owner's session and member's session both survive the rolled-back batch.
    still_owner = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions/{s_owner_1}", headers=auth_header(owner_token)
    )
    assert still_owner.status_code == 200

    # Owner CANNOT delete member's private non-group session (privacy protection).
    owner_private_denied = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/batch-delete",
        headers=auth_header(owner_token),
        json={"session_ids": [s_owner_1, s_member]},
    )
    assert owner_private_denied.status_code == 403, owner_private_denied.text

    # Owner CAN delete shared org group sessions where owner is a SessionMember.
    from ovo_server.models import MemberRole
    from ovo_server.models import Session as SessionModel

    owner_me = await api_client.get("/api/v2/auth/me", headers=auth_header(owner_token))
    owner_uid = uuid.UUID(str(owner_me.json()["id"]))

    async with database.session() as db:
        group_sess = SessionModel(
            team_id=uuid.UUID(team_id),
            title="Shared Group",
            created_by=member_uid,
            is_group=True,
        )
        db.add(group_sess)
        await db.flush()
        db.add_all(
            [
                SessionMember(session_id=group_sess.id, user_id=member_uid, role=MemberRole.OWNER),
                SessionMember(session_id=group_sess.id, user_id=owner_uid, role=MemberRole.EDITOR),
            ]
        )
        await db.commit()
        s_group = str(group_sess.id)

    ok = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/batch-delete",
        headers=auth_header(owner_token),
        json={"session_ids": [s_owner_1, s_owner_2, s_group]},
    )
    assert ok.status_code == 200, ok.text
    assert set(ok.json()["deleted_ids"]) == {s_owner_1, s_owner_2, s_group}

    gone = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions/{s_owner_1}", headers=auth_header(owner_token)
    )
    assert gone.status_code == 404


@pytest.mark.asyncio
async def test_channel_commands_layer1_isolation_and_pending_menu(
    api_client: httpx.AsyncClient,
    database: Database,
    settings: Settings,
) -> None:
    tok_a, user_a_json = await register_user(api_client, display_name="User A")
    _, user_b_json = await register_user(api_client, display_name="User B")
    uid_a = uuid.UUID(str(user_a_json["id"]))
    uid_b = uuid.UUID(str(user_b_json["id"]))

    team_resp = await api_client.post(
        "/api/v2/teams", headers=auth_header(tok_a), json={"name": unique_name("CmdGroup")}
    )
    assert team_resp.status_code == 201
    team_id = uuid.UUID(team_resp.json()["id"])

    sess_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=auth_header(tok_a),
        json={"title": "Shared Group"},
    )
    assert sess_resp.status_code == 201
    session_id = uuid.UUID(sess_resp.json()["id"])

    async with database.session() as db:
        db.add(TeamMember(team_id=team_id, user_id=uid_b, role=TeamRole.MEMBER))
        conn_a = ModelConnection(
            owner_type="user",
            owner_id=uid_a,
            name="A-BYOK",
            provider="openai_compatible",
            default_model="glm-5.3-flash",
            api_key=encrypt_secret("sk-a", settings),
            enabled=True,
            is_default=True,
        )
        conn_b = ModelConnection(
            owner_type="user",
            owner_id=uid_b,
            name="B-BYOK",
            provider="openai_compatible",
            default_model="deepseek-chat",
            api_key=encrypt_secret("sk-b", settings),
            enabled=True,
            is_default=True,
        )
        db.add_all([conn_a, conn_b])
        await db.commit()
        conn_a_id = conn_a.id

    # User A runs /models -> receives numbered menu & stores pending_command.
    menu_res = await handle_channel_command(
        database,
        team_id=team_id,
        session_id=session_id,
        user_id=uid_a,
        channel_kind="wechat",
        text="/models",
    )
    assert menu_res is not None
    assert "1. glm-5.3-flash (A-BYOK)" in menu_res.reply
    assert "deepseek-chat" not in menu_res.reply

    # Replying "1 high" picks model + effort and clears pending_command.
    pick_res = await handle_channel_command(
        database,
        team_id=team_id,
        session_id=session_id,
        user_id=uid_a,
        channel_kind="wechat",
        text="1 high",
    )
    assert pick_res is not None
    assert "glm-5.3-flash" in pick_res.reply
    assert "high" in pick_res.reply

    # User A switches permission to turbo; User B remains isolated.
    perm_res = await handle_channel_command(
        database,
        team_id=team_id,
        session_id=session_id,
        user_id=uid_a,
        channel_kind="wechat",
        text="/perm turbo",
    )
    assert perm_res is not None and "Turbo" in perm_res.reply

    # Opening menu again and sending ordinary prose clears menu and returns None.
    await handle_channel_command(
        database,
        team_id=team_id,
        session_id=session_id,
        user_id=uid_a,
        channel_kind="wechat",
        text="/models",
    )
    prose_res = await handle_channel_command(
        database,
        team_id=team_id,
        session_id=session_id,
        user_id=uid_a,
        channel_kind="wechat",
        text="tell me about LLMs",
    )
    assert prose_res is None

    # Verify DB isolation between User A and User B.
    async with database.session() as db:
        mem_a = await db.get(SessionMember, (session_id, uid_a))
        mem_b = await db.get(SessionMember, (session_id, uid_b))
        assert mem_a is not None
        assert mem_a.model_connection_id == conn_a_id
        assert mem_a.model_name == "glm-5.3-flash"
        assert mem_a.model_variant == "high"
        assert mem_a.permission_mode == "turbo"
        assert mem_a.pending_command is None
        assert mem_b is None

        # User B checks /status — must NOT see User A's model or turbo override.
    b_status = await handle_channel_command(
        database,
        team_id=team_id,
        session_id=session_id,
        user_id=uid_b,
        channel_kind="wechat",
        text="/status",
    )
    assert b_status is not None
    assert "glm-5.3-flash" not in b_status.reply
    assert "Turbo" not in b_status.reply


@pytest.mark.asyncio
async def test_telegram_callback_query_and_discord_interactions(
    api_client: httpx.AsyncClient,
    database: Database,
    settings: Settings,
) -> None:
    tok, user_json = await register_user(api_client, display_name="Channel Native User")
    uid = uuid.UUID(str(user_json["id"]))
    team_resp = await api_client.post(
        "/api/v2/teams", headers=auth_header(tok), json={"name": unique_name("NativeCmd")}
    )
    assert team_resp.status_code == 201
    team_id = uuid.UUID(team_resp.json()["id"])

    sess_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=auth_header(tok),
        json={"title": "TG Session"},
    )
    assert sess_resp.status_code == 201
    session_id = uuid.UUID(sess_resp.json()["id"])

    # --- Telegram callback_query parsing + answer_callback_query ---
    tg_adapter = TelegramAdapter()
    cb_payload = json.dumps(
        {
            "update_id": 99,
            "callback_query": {
                "id": "cbq-123",
                "from": {"id": 42, "first_name": "Alice"},
                "data": "ovo:p:turbo",
                "message": {"message_id": 7, "chat": {"id": 555, "type": "private"}},
            },
        }
    ).encode("utf-8")
    event = tg_adapter.verify_inbound(
        {"secret_token": "tg-test-secret"},
        {"x-telegram-bot-api-secret-token": "tg-test-secret"},
        cb_payload,
    )
    assert event is not None
    assert event.callback_data == "ovo:p:turbo"
    assert event.callback_query_id == "cbq-123"

    cb_res = await handle_callback_action(
        database, session_id=session_id, user_id=uid, data=event.callback_data
    )
    assert cb_res.callback_toast is not None and "Turbo" in cb_res.callback_toast

    transport = RecordingTransport()
    status_code = await tg_adapter.answer_callback_query(
        {"bot_token": "tg-dummy"}, "cbq-123", cb_res.callback_toast, transport=transport
    )
    assert status_code == 200
    assert len(transport.calls) == 1
    assert transport.calls[0]["url"].endswith("/answerCallbackQuery")

    # --- Discord Ed25519-signed Interactions (type 2 & type 3) ---
    priv_key = Ed25519PrivateKey.generate()
    pub_hex = priv_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    dc_user_ext = f"dc-user-{uuid.uuid4().hex[:8]}"
    dc_chan_ext = f"dc-chan-{uuid.uuid4().hex[:8]}"

    async with database.session() as db:
        db.add(
            ModelConnection(
                owner_type="user",
                owner_id=uid,
                name="DC-BYOK",
                provider="openai_compatible",
                default_model="glm-5.3-flash",
                api_key=encrypt_secret("sk-dc", settings),
                enabled=True,
                is_default=True,
            )
        )
        dc_conn = ChannelConnection(
            team_id=team_id,
            user_id=uid,
            kind="discord",
            name="discord-slash",
            credentials=encrypt_secret(json.dumps({"public_key": pub_hex}), settings),
            group_policy="mention",
        )
        db.add(dc_conn)
        await db.flush()
        db.add(
            ChannelIdentity(
                connection_id=dc_conn.id,
                external_id=dc_user_ext,
                display_name="DiscordTester",
                is_group=True,
                ovo_user_id=uid,
            )
        )
        await db.commit()
        dc_conn_id = dc_conn.id

    def _sign_headers(raw_body: bytes) -> dict[str, str]:
        ts = str(int(time.time()))
        sig = priv_key.sign(ts.encode("utf-8") + raw_body).hex()
        return {
            "Content-Type": "application/json",
            "X-Signature-Timestamp": ts,
            "X-Signature-Ed25519": sig,
        }

    # type 2: /models -> ephemeral String Select (type 3 component inside Action Row type 1).
    body_cmd = json.dumps(
        {
            "type": 2,
            "guild_id": "guild-1",
            "channel_id": dc_chan_ext,
            "member": {"user": {"id": dc_user_ext, "username": "DiscordTester"}},
            "data": {"name": "models"},
        }
    ).encode("utf-8")
    r_cmd = await api_client.post(
        f"/api/v2/channels/in/{dc_conn_id}/webhook",
        content=body_cmd,
        headers=_sign_headers(body_cmd),
    )
    assert r_cmd.status_code == 200, r_cmd.text
    cmd_json = r_cmd.json()
    assert cmd_json["type"] == 4
    assert cmd_json["data"]["flags"] == 64
    components = cmd_json["data"]["components"]
    assert components[0]["type"] == 1
    assert components[0]["components"][0]["type"] == 3  # String Select

    # type 3: Button click ovo:p:turbo -> ephemeral update (type 7, flags 64).
    body_comp = json.dumps(
        {
            "type": 3,
            "guild_id": "guild-1",
            "channel_id": dc_chan_ext,
            "member": {"user": {"id": dc_user_ext, "username": "DiscordTester"}},
            "data": {"custom_id": "ovo:p:turbo"},
        }
    ).encode("utf-8")
    r_comp = await api_client.post(
        f"/api/v2/channels/in/{dc_conn_id}/webhook",
        content=body_comp,
        headers=_sign_headers(body_comp),
    )
    assert r_comp.status_code == 200, r_comp.text
    comp_json = r_comp.json()
    assert comp_json["type"] == 7
    assert comp_json["data"]["flags"] == 64
    assert "Turbo" in comp_json["data"]["content"]

    async with database.session() as db:
        user_row = await db.get(User, uid)
        assert user_row is not None
        rows = (
            await db.execute(select(SessionMember).where(SessionMember.user_id == uid))
        ).scalars().all()
        assert any(r.permission_mode == "turbo" for r in rows)


@pytest.mark.asyncio
async def test_org_only_user_wechat_ingress_and_models_and_zero_model_reply(
    api_client: httpx.AsyncClient,
    database: Database,
    bus: Any,
    settings: Settings,
) -> None:
    from ovo_server.channels.adapters import ChannelInboundEvent
    from ovo_server.channels.ingress import ChannelIngressService
    from ovo_server.models import LlmUsageLedger
    from ovo_server.services.team_service import get_personal_team

    owner_tok, _ = await register_user(api_client, display_name="Org Owner")
    partner_tok, partner_json = await register_user(api_client, display_name="New Partner")
    partner_uid = uuid.UUID(str(partner_json["id"]))

    # Zero-model user in personal WeChat receives friendly guidance instead of throwing.
    async with database.session() as db:
        partner_personal = await get_personal_team(db, user_id=partner_uid)
        assert partner_personal is not None
        partner_personal_id = partner_personal.id
        wx_conn = ChannelConnection(
            team_id=partner_personal_id,
            user_id=partner_uid,
            kind="wechat",
            name="Personal WeChat",
            credentials=encrypt_secret(json.dumps({"mode": "ilink", "bot_token": "tok"}), settings),
            group_policy="mention",
            enabled=True,
        )
        db.add(wx_conn)
        await db.commit()
        wx_conn_id = wx_conn.id

    class _FakeWeChatAdapter:
        def __init__(self) -> None:
            self.sent: list[str] = []

        async def send(
            self,
            credentials: dict[str, Any],
            chat_id: str,
            text: str,
            *,
            transport: Any = None,
            reply_to_message_id: str | None = None,
            reply_markup: dict[str, Any] | None = None,
        ) -> int:
            _ = (credentials, chat_id, transport, reply_to_message_id, reply_markup)
            self.sent.append(text)
            return 200

    fake_adapter = _FakeWeChatAdapter()
    import ovo_server.channels.ingress as ingress_mod

    orig_get_adapter = ingress_mod.get_adapter
    ingress_mod.get_adapter = (
        lambda kind: fake_adapter if kind == "wechat" else orig_get_adapter(kind)
    )
    try:
        async with database.session() as db:
            wx_row = await db.get(ChannelConnection, wx_conn_id)
            assert wx_row is not None
        svc = ChannelIngressService(database, bus, settings)
        ev0 = ChannelInboundEvent(
            kind="wechat",
            external_chat_id="wx-partner",
            is_group=False,
            external_user_id="wx-partner",
            display_name="Partner",
            text="hi before joining org",
            mentioned_bot=True,
        )
        out0 = await svc.handle(
            wx_row,
            ev0,
            model_factory=lambda _cfg: ScriptedModel(responses=[final_message("never")]),
        )
        assert out0.handled is True
        assert out0.reply is not None and "当前没有可用的模型" in out0.reply

        # Partner joins org with a shared model (never sends any Web message).
        org_resp = await api_client.post(
            "/api/v2/teams", headers=auth_header(owner_tok), json={"name": unique_name("OvOBeta")}
        )
        assert org_resp.status_code == 201
        org_id = uuid.UUID(org_resp.json()["id"])
        org_name = org_resp.json()["name"]
        conn_resp = await api_client.post(
            f"/api/v2/teams/{org_id}/model-connections",
            headers=auth_header(owner_tok),
            json={
                "name": "DTMaaS",
                "provider": "openai_compatible",
                "default_model": "deepseek-v4.1-flash-1214",
                "api_key": "sk-org-shared",
                "is_default": True,
            },
        )
        assert conn_resp.status_code == 201
        org_conn_id = uuid.UUID(conn_resp.json()["id"])

        async with database.session() as db:
            db.add(TeamMember(team_id=org_id, user_id=partner_uid, role=TeamRole.MEMBER))
            await db.commit()

        # /models in personal WeChat MUST surface org models (auto-skipping to models).
        models_res = await handle_channel_command(
            database,
            team_id=partner_personal_id,
            session_id=out0.session_id or uuid.uuid4(),
            user_id=partner_uid,
            channel_kind="wechat",
            text="/models",
        )
        assert models_res is not None
        assert "当前没有可用模型" not in models_res.reply
        assert "deepseek-v4.1-flash-1214" in models_res.reply
        assert org_name in models_res.reply

        # First real WeChat message resolves org model, bills org, and updates last_model_*.
        ev1 = ChannelInboundEvent(
            kind="wechat",
            external_chat_id="wx-partner",
            is_group=False,
            external_user_id="wx-partner",
            display_name="Partner",
            text="hello from wechat",
            mentioned_bot=True,
        )
        out1 = await svc.handle(
            wx_row,
            ev1,
            model_factory=lambda _cfg: ScriptedModel(responses=[final_message("org-reply-ok")]),
        )
        assert out1.handled is True
        assert out1.reply == "org-reply-ok"
        assert out1.session_id is not None

        async with database.session() as db:
            partner_row = await db.get(User, partner_uid)
            assert partner_row is not None
            assert partner_row.last_model_connection_id == org_conn_id
            assert partner_row.last_model_name == "deepseek-v4.1-flash-1214"
            mem_row = await db.get(SessionMember, (out1.session_id, partner_uid))
            assert mem_row is not None
            assert mem_row.model_connection_id == org_conn_id
            ledger_rows = (
                await db.execute(
                    select(LlmUsageLedger).where(LlmUsageLedger.invoker_user_id == partner_uid)
                )
            ).scalars().all()
            assert len(ledger_rows) >= 1
            assert ledger_rows[-1].billed_org_id == org_id
    finally:
        ingress_mod.get_adapter = orig_get_adapter
        _ = partner_tok


@pytest.mark.asyncio
async def test_cross_channel_last_used_model_inheritance_and_stale_fallback(
    api_client: httpx.AsyncClient,
    database: Database,
    bus: Any,
    settings: Settings,
    scripted_factory: Any,
) -> None:
    from ovo_server.channels.adapters import ChannelInboundEvent
    from ovo_server.channels.ingress import ChannelIngressService
    from ovo_server.models import LlmUsageLedger
    from ovo_server.services.team_service import get_personal_team

    tok, user_json = await register_user(api_client, display_name="Cross Channel User")
    uid = uuid.UUID(str(user_json["id"]))
    org_c_owner_tok, _ = await register_user(api_client, display_name="Org C Owner")

    org_b_resp = await api_client.post(
        "/api/v2/teams", headers=auth_header(tok), json={"name": unique_name("OrgB")}
    )
    org_c_resp = await api_client.post(
        "/api/v2/teams", headers=auth_header(org_c_owner_tok), json={"name": unique_name("OrgC")}
    )
    assert org_b_resp.status_code == 201 and org_c_resp.status_code == 201
    org_b_id = uuid.UUID(org_b_resp.json()["id"])
    org_c_id = uuid.UUID(org_c_resp.json()["id"])

    # Personal model A (DeepSeek) + Org B model B (Gemini) + Org C fallback model C.
    conn_a_resp = await api_client.post(
        "/api/v2/me/model-connections",
        headers=auth_header(tok),
        json={
            "name": "DeepSeek-P",
            "provider": "openai_compatible",
            "default_model": "deepseek-chat",
            "api_key": "sk-ds",
            "is_default": True,
        },
    )
    conn_b_resp = await api_client.post(
        f"/api/v2/teams/{org_b_id}/model-connections",
        headers=auth_header(tok),
        json={
            "name": "Gemini-B",
            "provider": "openai_compatible",
            "default_model": "gemini-2.5-pro",
            "api_key": "sk-gem",
            "is_default": True,
        },
    )
    conn_c_resp = await api_client.post(
        f"/api/v2/teams/{org_c_id}/model-connections",
        headers=auth_header(org_c_owner_tok),
        json={
            "name": "OrgC-Fallback",
            "provider": "openai_compatible",
            "default_model": "orgc-default",
            "api_key": "sk-c",
            "is_default": True,
        },
    )
    assert conn_a_resp.status_code == 201
    assert conn_b_resp.status_code == 201
    assert conn_c_resp.status_code == 201
    conn_a_id = uuid.UUID(conn_a_resp.json()["id"])
    conn_b_id = uuid.UUID(conn_b_resp.json()["id"])

    # 1) Web chat selects model A.
    async with database.session() as db:
        personal = await get_personal_team(db, user_id=uid)
        assert personal is not None
        personal_id = personal.id
        db.add(TeamMember(team_id=org_c_id, user_id=uid, role=TeamRole.MEMBER))
        wx_conn = ChannelConnection(
            team_id=personal_id,
            user_id=uid,
            kind="wechat",
            name="Personal WeChat",
            credentials=encrypt_secret(json.dumps({"mode": "ilink", "bot_token": "t"}), settings),
            group_policy="mention",
            enabled=True,
        )
        dc_conn = ChannelConnection(
            team_id=org_c_id,
            user_id=uid,
            kind="discord",
            name="OrgC Bot",
            credentials=encrypt_secret(json.dumps({"bot_token": "d"}), settings),
            group_policy="mention",
            enabled=True,
        )
        db.add_all([wx_conn, dc_conn])
        await db.flush()
        db.add(
            ChannelIdentity(
                connection_id=dc_conn.id,
                external_id="dc-ext-u",
                display_name="CrossUser",
                is_group=False,
                ovo_user_id=uid,
            )
        )
        await db.commit()
        wx_conn_id, dc_conn_id = wx_conn.id, dc_conn.id

    s_web = (
        await api_client.post(
            f"/api/v2/teams/{personal_id}/sessions",
            headers=auth_header(tok),
            json={"title": "Web"},
        )
    ).json()["id"]
    scripted_factory(lambda _cfg: ScriptedModel(responses=[final_message("web-ok")]))
    msg_web = await api_client.post(
        f"/api/v2/teams/{personal_id}/sessions/{s_web}/messages",
        headers=auth_header(tok),
        json={
            "content": "hi web",
            "connection_id": str(conn_a_id),
            "model_name": "deepseek-chat",
        },
    )
    assert msg_web.status_code == 201

    seen_models: list[str] = []

    def _recording_factory(cfg: Any) -> ScriptedModel:
        seen_models.append(f"{cfg.model_name}@{cfg.billed_org_id}")
        return ScriptedModel(responses=[final_message(f"ack:{cfg.model_name}")])

    import ovo_server.channels.ingress as ingress_mod

    class _NoopAdapter:
        async def send(
            self,
            credentials: dict[str, Any],
            chat_id: str,
            text: str,
            *,
            transport: Any = None,
            reply_to_message_id: str | None = None,
            reply_markup: dict[str, Any] | None = None,
        ) -> int:
            _ = (credentials, chat_id, text, transport, reply_to_message_id, reply_markup)
            return 200

    orig_get_adapter = ingress_mod.get_adapter
    ingress_mod.get_adapter = lambda _kind: _NoopAdapter()
    try:
        async with database.session() as db:
            wx_row = await db.get(ChannelConnection, wx_conn_id)
            dc_row = await db.get(ChannelConnection, dc_conn_id)
            assert wx_row is not None and dc_row is not None
        svc = ChannelIngressService(database, bus, settings)

        # 2) First WeChat message inherits DeepSeek (model A, personal billing).
        wx_out1 = await svc.handle(
            wx_row,
            ChannelInboundEvent(
                kind="wechat",
                external_chat_id="wx-1",
                is_group=False,
                external_user_id="wx-1",
                display_name="CrossUser",
                text="first wx",
                mentioned_bot=True,
            ),
            model_factory=_recording_factory,
        )
        assert wx_out1.reply == "ack:deepseek-chat"
        assert seen_models[-1] == "deepseek-chat@None"

        # 3) Switch in WeChat to Gemini (model B from Org B) and send another message.
        pick = await handle_channel_command(
            database,
            team_id=personal_id,
            session_id=wx_out1.session_id or uuid.uuid4(),
            user_id=uid,
            channel_kind="wechat",
            text="/models gemini-2.5-pro",
        )
        assert pick is not None and "gemini-2.5-pro" in pick.reply

        wx_out2 = await svc.handle(
            wx_row,
            ChannelInboundEvent(
                kind="wechat",
                external_chat_id="wx-1",
                is_group=False,
                external_user_id="wx-1",
                display_name="CrossUser",
                text="second wx",
                mentioned_bot=True,
            ),
            model_factory=_recording_factory,
        )
        assert wx_out2.reply == "ack:gemini-2.5-pro"
        assert seen_models[-1] == f"gemini-2.5-pro@{org_b_id}"

        # 4) First DM to Org C's Discord bot inherits Gemini (model B, billed to Org B!).
        dc_out1 = await svc.handle(
            dc_row,
            ChannelInboundEvent(
                kind="discord",
                external_chat_id="dc-dm-1",
                is_group=False,
                external_user_id="dc-ext-u",
                display_name="CrossUser",
                text="hello orgc bot",
                mentioned_bot=True,
            ),
            model_factory=_recording_factory,
        )
        assert dc_out1.reply == "ack:gemini-2.5-pro"
        assert seen_models[-1] == f"gemini-2.5-pro@{org_b_id}"

        # 5) Disable model B -> next message falls back cleanly to personal model A.
        async with database.session() as db:
            b_row = await db.get(ModelConnection, conn_b_id)
            assert b_row is not None
            b_row.enabled = False
            await db.commit()

        dc_out2 = await svc.handle(
            dc_row,
            ChannelInboundEvent(
                kind="discord",
                external_chat_id="dc-dm-1",
                is_group=False,
                external_user_id="dc-ext-u",
                display_name="CrossUser",
                text="after disabling B",
                mentioned_bot=True,
            ),
            model_factory=_recording_factory,
        )
        assert dc_out2.reply == "ack:deepseek-chat"
        assert seen_models[-1] == "deepseek-chat@None"

        async with database.session() as db:
            rows = (
                await db.execute(
                    select(LlmUsageLedger).where(LlmUsageLedger.invoker_user_id == uid)
                )
            ).scalars().all()
            assert any(
                r.billed_org_id == org_b_id and r.model_name == "gemini-2.5-pro"
                for r in rows
            )
    finally:
        ingress_mod.get_adapter = orig_get_adapter


@pytest.mark.asyncio
async def test_models_three_level_autoskip_aggregation_pagination_and_callbacks(
    api_client: httpx.AsyncClient,
    database: Database,
    settings: Settings,
) -> None:
    from ovo_server.services.team_service import get_personal_team

    tok, user_json = await register_user(api_client, display_name="Menu Matrix User")
    uid = uuid.UUID(str(user_json["id"]))
    org_resp = await api_client.post(
        "/api/v2/teams", headers=auth_header(tok), json={"name": unique_name("MatrixOrg")}
    )
    assert org_resp.status_code == 201
    org_id = uuid.UUID(org_resp.json()["id"])
    org_name = org_resp.json()["name"]

    async with database.session() as db:
        personal = await get_personal_team(db, user_id=uid)
        assert personal is not None
        personal_id = personal.id

    sess = await api_client.post(
        f"/api/v2/teams/{personal_id}/sessions",
        headers=auth_header(tok),
        json={"title": "MenuTest"},
    )
    assert sess.status_code == 201
    session_id = uuid.UUID(sess.json()["id"])

    async with database.session() as db:
        # Case A: 0 fav, 1 source, 1 provider -> straight to models (no back hint).
        p1 = ModelConnection(
            owner_type="user",
            owner_id=uid,
            name="SoloProv",
            provider="openai_compatible",
            default_model="solo-1",
            api_key=encrypt_secret("sk-1", settings),
            enabled=True,
            is_default=True,
        )
        db.add(p1)
        await db.commit()
        p1_id = p1.id

    async def _cmd(text: str, channel_kind: str = "wechat") -> Any:
        return await handle_channel_command(
            database,
            team_id=personal_id,
            session_id=session_id,
            user_id=uid,
            channel_kind=channel_kind,
            text=text,
        )

    async def _cb(data: str, channel_kind: str = "telegram") -> Any:
        return await handle_callback_action(
            database,
            session_id=session_id,
            user_id=uid,
            data=data,
            team_id=personal_id,
            channel_kind=channel_kind,
        )

    res_a = await _cmd("/models")
    assert res_a is not None
    assert "1. solo-1 (SoloProv)" in res_a.reply
    assert "0 返回" not in res_a.reply

    # Case B: 0 fav, 1 source, 2 providers -> providers (no back), then models (0 -> providers).
    async with database.session() as db:
        db.add(
            ModelConnection(
                owner_type="user",
                owner_id=uid,
                name="SecondProv",
                provider="openai_compatible",
                default_model="second-1",
                api_key=encrypt_secret("sk-2", settings),
                enabled=True,
            )
        )
        await db.commit()

    res_b = await _cmd("/models")
    assert res_b is not None
    assert "选择提供商" in res_b.reply
    assert "0 返回" not in res_b.reply
    res_b_m = await _cmd("1")
    assert res_b_m is not None and "0 返回" in res_b_m.reply
    res_b_bk = await _cmd("0")
    assert res_b_bk is not None and "选择提供商" in res_b_bk.reply

    # Case C: >=1 fav, 1 source (1 provider) -> root, source skips to models, 0 -> root.
    async with database.session() as db:
        user_row = await db.get(User, uid)
        assert user_row is not None
        user_row.favorite_models = [f"{p1_id}::solo-1"]
        second_row = (
            await db.execute(
                select(ModelConnection).where(
                    ModelConnection.owner_id == uid, ModelConnection.name == "SecondProv"
                )
            )
        ).scalar_one()
        await db.delete(second_row)
        await db.commit()

    res_c = await _cmd("/models")
    assert res_c is not None
    assert "⭐ 收藏模型" in res_c.reply
    assert "📂 按来源浏览" in res_c.reply
    res_c_src = await _cmd("2")
    assert res_c_src is not None
    assert "1. ⭐ solo-1 (SoloProv)" in res_c_src.reply
    assert "0 返回" in res_c_src.reply
    res_c_bk = await _cmd("0")
    assert res_c_bk is not None and "⭐ 收藏模型" in res_c_bk.reply

    # Case D: 2 sources (Personal 1 provider + Org with aggregated DTMaaS + BigPool 12 models).
    async with database.session() as db:
        db.add_all(
            [
                ModelConnection(
                    owner_type="org",
                    owner_id=org_id,
                    name="DTMaaS",
                    provider="openai_compatible",
                    default_model="glm-a",
                    api_key=encrypt_secret("sk-d1", settings),
                    enabled=True,
                ),
                ModelConnection(
                    owner_type="org",
                    owner_id=org_id,
                    name="DTMaaS",
                    provider="openai_compatible",
                    default_model="ds-b",
                    api_key=encrypt_secret("sk-d2", settings),
                    enabled=True,
                ),
                ModelConnection(
                    owner_type="org",
                    owner_id=org_id,
                    name="BigPool",
                    provider="openai_compatible",
                    allowed_models=[f"pool-model-{i:02d}" for i in range(1, 13)],
                    api_key=encrypt_secret("sk-pool", settings),
                    enabled=True,
                ),
            ]
        )
        await db.commit()

    # Open root -> tolerant "/<org_name>" enters Org providers (DTMaaS aggregated as 2 models).
    root_d = await _cmd("/models")
    assert root_d is not None and org_name in root_d.reply
    prov_d = await _cmd(f"/{org_name}")
    assert prov_d is not None
    assert "BigPool（12 个模型）" in prov_d.reply
    assert "DTMaaS（2 个模型）" in prov_d.reply

    # Pick BigPool (#1) -> page 1/2 -> n -> page 2/2 -> n boundary -> p -> pick "2 high".
    page1 = await _cmd("1")
    assert page1 is not None and "第 1/2 页" in page1.reply and "pool-model-01" in page1.reply
    page2 = await _cmd("n")
    assert page2 is not None and "第 2/2 页" in page2.reply and "pool-model-11" in page2.reply
    boundary = await _cmd("n")
    assert boundary is not None and "最后一页" in boundary.reply
    back_p1 = await _cmd("p")
    assert back_p1 is not None and "第 1/2 页" in back_p1.reply
    picked = await _cmd("2 high")
    assert picked is not None and "pool-model-02" in picked.reply and "high" in picked.reply

    # Layer 2 Telegram & Discord multi-step callback drill-down.
    tg_root = await _cmd("/models", channel_kind="telegram")
    assert tg_root is not None and tg_root.telegram_markup is not None
    tg_prv = await _cb("ovo:src:1")
    assert tg_prv.telegram_markup is not None and "选择提供商" in tg_prv.reply
    tg_p1 = await _cb("ovo:prv:0")
    assert tg_p1.telegram_markup is not None and "第 1/2 页" in tg_p1.reply
    tg_p2 = await _cb("ovo:pg:1")
    assert tg_p2.telegram_markup is not None and "第 2/2 页" in tg_p2.reply
    tg_bk = await _cb("ovo:bk:0")
    assert tg_bk.telegram_markup is not None and "选择提供商" in tg_bk.reply

    # Discord webhook type 2 -> type 3 -> type 7 keeps components populated across levels.
    priv_key = Ed25519PrivateKey.generate()
    pub_hex = priv_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    dc_user_ext = f"dc-m-{uuid.uuid4().hex[:8]}"
    dc_chan_ext = f"dc-c-{uuid.uuid4().hex[:8]}"
    async with database.session() as db:
        dc_conn = ChannelConnection(
            team_id=org_id,
            user_id=uid,
            kind="discord",
            name="dc-matrix",
            credentials=encrypt_secret(json.dumps({"public_key": pub_hex}), settings),
            group_policy="mention",
        )
        db.add(dc_conn)
        await db.flush()
        db.add(
            ChannelIdentity(
                connection_id=dc_conn.id,
                external_id=dc_user_ext,
                display_name="MatrixTester",
                is_group=True,
                ovo_user_id=uid,
            )
        )
        await db.commit()
        dc_conn_id = dc_conn.id

    def _sign(raw: bytes) -> dict[str, str]:
        ts = str(int(time.time()))
        return {
            "Content-Type": "application/json",
            "X-Signature-Timestamp": ts,
            "X-Signature-Ed25519": priv_key.sign(ts.encode() + raw).hex(),
        }

    b_root = json.dumps(
        {
            "type": 2,
            "guild_id": "g1",
            "channel_id": dc_chan_ext,
            "member": {"user": {"id": dc_user_ext, "username": "MatrixTester"}},
            "data": {"name": "models"},
        }
    ).encode()
    r_root = (
        await api_client.post(
            f"/api/v2/channels/in/{dc_conn_id}/webhook", content=b_root, headers=_sign(b_root)
        )
    ).json()
    assert r_root["type"] == 4 and len(r_root["data"]["components"]) == 2

    b_src = json.dumps(
        {
            "type": 3,
            "guild_id": "g1",
            "channel_id": dc_chan_ext,
            "member": {"user": {"id": dc_user_ext, "username": "MatrixTester"}},
            "data": {"custom_id": "ovo:select:src", "values": ["ovo:src:1"]},
        }
    ).encode()
    r_src = (
        await api_client.post(
            f"/api/v2/channels/in/{dc_conn_id}/webhook", content=b_src, headers=_sign(b_src)
        )
    ).json()
    assert r_src["type"] == 7 and len(r_src["data"]["components"]) == 2
    assert "选择提供商" in r_src["data"]["content"]

    b_prv = json.dumps(
        {
            "type": 3,
            "guild_id": "g1",
            "channel_id": dc_chan_ext,
            "member": {"user": {"id": dc_user_ext, "username": "MatrixTester"}},
            "data": {"custom_id": "ovo:select:prv", "values": ["ovo:prv:0"]},
        }
    ).encode()
    r_prv = (
        await api_client.post(
            f"/api/v2/channels/in/{dc_conn_id}/webhook", content=b_prv, headers=_sign(b_prv)
        )
    ).json()
    assert r_prv["type"] == 7 and len(r_prv["data"]["components"]) == 2
    assert "第 1/2 页" in r_prv["data"]["content"]

    b_pick = json.dumps(
        {
            "type": 3,
            "guild_id": "g1",
            "channel_id": dc_chan_ext,
            "member": {"user": {"id": dc_user_ext, "username": "MatrixTester"}},
            "data": {"custom_id": "ovo:select:model", "values": ["ovo:m:0"]},
        }
    ).encode()
    r_pick = (
        await api_client.post(
            f"/api/v2/channels/in/{dc_conn_id}/webhook", content=b_pick, headers=_sign(b_pick)
        )
    ).json()
    assert r_pick["type"] == 7 and r_pick["data"]["components"] == []
    # pool-model-02 became is_last=True from the earlier "2 high" pick, so it sorts first.
    assert "pool-model-02" in r_pick["data"]["content"]


@pytest.mark.asyncio
async def test_tier3_org_group_whitelist_and_allowed_models_default(
    api_client: httpx.AsyncClient,
    database: Database,
    settings: Settings,
) -> None:
    from ovo_server.models import OrgGroup, OrgGroupMember
    from ovo_server.services.model_resolver import resolve_model_config
    from ovo_server.services.team_service import get_personal_team

    owner_tok, _ = await register_user(api_client, display_name="ACL Owner")
    _, mem_json = await register_user(api_client, display_name="ACL Member")
    mem_uid = uuid.UUID(str(mem_json["id"]))

    org_resp = await api_client.post(
        "/api/v2/teams", headers=auth_header(owner_tok), json={"name": unique_name("ACLOrg")}
    )
    assert org_resp.status_code == 201
    org_id = uuid.UUID(org_resp.json()["id"])

    async with database.session() as db:
        personal = await get_personal_team(db, user_id=mem_uid)
        assert personal is not None
        personal_id = personal.id
        db.add(TeamMember(team_id=org_id, user_id=mem_uid, role=TeamRole.MEMBER))
        blocked = ModelConnection(
            owner_type="org",
            owner_id=org_id,
            name="Blocked",
            provider="openai_compatible",
            default_model="secret-model",
            api_key=encrypt_secret("sk-block", settings),
            enabled=True,
            is_default=True,
        )
        allowed = ModelConnection(
            owner_type="org",
            owner_id=org_id,
            name="Allowed",
            provider="openai_compatible",
            default_model="disallowed-default",
            allowed_models=["permitted-1", "permitted-2"],
            api_key=encrypt_secret("sk-allow", settings),
            enabled=True,
        )
        db.add_all([blocked, allowed])
        await db.flush()
        grp = OrgGroup(
            team_id=org_id,
            name="Restricted",
            allowed_model_connection_ids=[str(allowed.id)],
        )
        db.add(grp)
        await db.flush()
        db.add(OrgGroupMember(group_id=grp.id, user_id=mem_uid))
        await db.commit()
        allowed_id = allowed.id

    async with database.session() as db:
        resolved = await resolve_model_config(
            db, settings, team_id=personal_id, user_id=mem_uid
        )
    assert resolved.connection_id == allowed_id
    assert resolved.model_name == "permitted-1"
    assert resolved.billed_org_id == org_id


@pytest.mark.asyncio
async def test_proactive_external_im_message_syncs_langgraph_checkpoint(
    api_client: httpx.AsyncClient,
    database: Database,
    bus: Any,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ovo_server.agent.runtime import AgentRuntime
    from ovo_server.models import ChannelSessionBinding, Message
    from ovo_server.models import Session as SessionModel
    from ovo_server.services import agent_tools as agent_tools_mod
    from ovo_server.services import session_service
    from ovo_server.services.team_service import get_personal_team

    _, user_json = await register_user(api_client, display_name="Proactive IM User")
    uid = uuid.UUID(str(user_json["id"]))

    async with database.session() as db:
        personal = await get_personal_team(db, user_id=uid)
        assert personal is not None
        personal_id = personal.id
        sess = SessionModel(
            team_id=personal_id,
            title="WeChat DM",
            created_by=uid,
            is_group=False,
            kind=session_service.SESSION_KIND_CHANNEL,
        )
        db.add(sess)
        await db.flush()
        conn = ChannelConnection(
            team_id=personal_id,
            user_id=uid,
            kind="wechat",
            name="Personal WeChat",
            credentials=encrypt_secret(json.dumps({"mode": "ilink", "bot_token": "tok"}), settings),
            group_policy="mention",
            enabled=True,
        )
        db.add(conn)
        await db.flush()
        db.add(
            ChannelSessionBinding(
                connection_id=conn.id,
                external_chat_id="wx-target",
                session_id=sess.id,
                is_group=False,
            )
        )
        expected_thread_id = session_service.effective_thread_id(sess)
        target_session_id = sess.id
        await db.commit()

    class _FakeAdapter:
        async def send(
            self,
            credentials: dict[str, Any],
            chat_id: str,
            text: str,
            *,
            transport: Any = None,
            reply_to_message_id: str | None = None,
            reply_markup: dict[str, Any] | None = None,
        ) -> int:
            _ = (credentials, chat_id, text, transport, reply_to_message_id, reply_markup)
            return 200

    monkeypatch.setattr(agent_tools_mod, "get_adapter", lambda _kind: _FakeAdapter())
    appended: list[tuple[uuid.UUID, str]] = []

    async def _fake_pending(
        self: AgentRuntime, session_id: uuid.UUID, *, thread_id: uuid.UUID | None = None
    ) -> None:
        _ = (self, session_id, thread_id)
        return None

    async def _fake_append(self: AgentRuntime, *, thread_id: uuid.UUID, content: str) -> None:
        _ = self
        appended.append((thread_id, content))

    monkeypatch.setattr(AgentRuntime, "get_pending_approval", _fake_pending)
    monkeypatch.setattr(AgentRuntime, "append_assistant_note", _fake_append)

    tools = agent_tools_mod.build_builtin_agent_tools(
        database, bus, settings, team_id=personal_id, user_id=uid
    )
    msg_tool = next(t for t in tools if t.name == "message")
    raw_res = await msg_tool.ainvoke(
        {"channel": "wechat", "content": "proactive-hi", "chat_id": "wx-target"}
    )
    payload = json.loads(str(raw_res))
    assert payload["status"] == "sent"
    assert payload["session_id"] == str(target_session_id)
    assert appended == [(expected_thread_id, "proactive-hi")]

    async with database.session() as db:
        rows = (
            await db.execute(
                select(Message).where(Message.session_id == target_session_id)
            )
        ).scalars().all()
        assert len(rows) == 1
        assert rows[0].role == "assistant"
        assert rows[0].content == "proactive-hi"
        assert (rows[0].detail or {}).get("proactive") is True

