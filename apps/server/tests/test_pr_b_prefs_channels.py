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
    event = tg_adapter.verify_inbound({}, {}, cb_payload)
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
