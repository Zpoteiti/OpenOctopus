"""Step 5 Wave 5B tests: pending queue/interrupt, group chat rules, MCP OAuth,
built-in skills + self-management tools, and manual context compaction.
"""

from __future__ import annotations

import asyncio
import json
import socket
import uuid
from typing import Any

import httpx
import pytest
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl
from sqlalchemy import select

from ovo_server.agent.mcp_tools import build_mcp_toolset
from ovo_server.agent.runtime import SENSITIVE_TOOL_NAMES, AgentRuntime, RunRequest
from ovo_server.agent.skills_loader import (
    BUILTIN_SKILLS_DIR,
    ReadOnlySkillsBackend,
    build_self_management_tools,
    list_builtin_skill_names,
)
from ovo_server.channels.adapters import (
    ChannelInboundEvent,
    DiscordAdapter,
    SlackAdapter,
    TelegramAdapter,
)
from ovo_server.channels.ingress import ChannelIngressService
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from ovo_server.core.security import encrypt_secret
from ovo_server.models import (
    ChannelBindToken,
    ChannelConnection,
    ChannelIdentity,
    McpServer,
    McpTier,
    McpTransport,
    Message,
    TeamMember,
    TeamRole,
)
from ovo_server.services import pending_queue
from ovo_server.services.mcp_oauth import (
    PostgresOAuthTokenStorage,
    complete_oauth_callback,
    get_oauth_status,
    revoke_oauth_tokens,
    start_oauth_flow,
)
from tests.conftest import auth_header, register_user
from tests.fake_model import ScriptedModel, final_message


class _RecordingTransport:
    def __init__(self, fail_dm: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_dm = fail_dm

    async def post(self, url: str, *, json_body: dict[str, Any], headers: dict[str, str]) -> int:
        self.calls.append({"url": url, "json": json_body, "headers": headers})
        if self.fail_dm and str(json_body.get("chat_id", "")).startswith("stranger"):
            return 403
        if self.fail_dm and "users/@me/channels" in url:
            return 403
        return 200


async def _setup_org_and_users(api_client: Any, *, model_name: str = "gpt-4o"):
    alice_token, alice_user = await register_user(api_client, display_name="Alice")
    bob_token, bob_user = await register_user(api_client, display_name="Bob")
    alice_id = uuid.UUID(str(alice_user["id"]))
    bob_id = uuid.UUID(str(bob_user["id"]))

    org_resp = await api_client.post(
        "/api/v2/teams",
        headers=auth_header(alice_token),
        json={"name": f"Wave5B {uuid.uuid4().hex[:6]}"},
    )
    assert org_resp.status_code == 201, org_resp.text
    team_id = str(org_resp.json()["id"])

    cfg_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/model-connections",
        headers=auth_header(alice_token),
        json={
            "name": "test-openai",
            "provider": "openai",
            "default_model": model_name,
            "api_key": "sk-test-dummy",
            "is_default": True,
        },
    )
    assert cfg_resp.status_code == 201, cfg_resp.text
    return team_id, alice_token, alice_id, bob_token, bob_id


# ---------------------------------------------------------------------------
# Item 7: pending queue, atomic withdraw/edit, interrupt, consecutive merge
# ---------------------------------------------------------------------------


async def test_pending_queue_atomic_withdraw_and_same_user_merge(
    api_client: Any, database: Database
) -> None:
    _, alice_user = await register_user(api_client, display_name="Queue Alice")
    team_token, bob_user = await register_user(api_client, display_name="Queue Bob")
    alice_id = uuid.UUID(str(alice_user["id"]))
    bob_id = uuid.UUID(str(bob_user["id"]))

    org_resp = await api_client.post(
        "/api/v2/teams",
        headers=auth_header(team_token),
        json={"name": f"QOrg {uuid.uuid4().hex[:6]}"},
    )
    assert org_resp.status_code == 201
    team_id = uuid.UUID(org_resp.json()["id"])

    sess_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=auth_header(team_token),
        json={"title": "Queue session"},
    )
    assert sess_resp.status_code == 201
    session_id = uuid.UUID(sess_resp.json()["id"])

    async with database.session() as db:
        db.add(TeamMember(team_id=team_id, user_id=alice_id, role=TeamRole.MEMBER))
        await db.commit()

    async with database.session() as db:

        p1 = await pending_queue.enqueue_pending(
            db,
            session_id=session_id,
            team_id=team_id,
            user_id=alice_id,
            message_id=None,
            content="alice msg 1",
        )
        p2 = await pending_queue.enqueue_pending(
            db,
            session_id=session_id,
            team_id=team_id,
            user_id=alice_id,
            message_id=None,
            content="alice msg 2",
        )
        p3 = await pending_queue.enqueue_pending(
            db,
            session_id=session_id,
            team_id=team_id,
            user_id=bob_id,
            message_id=None,
            content="bob msg 1",
        )
        p_withdraw = await pending_queue.enqueue_pending(
            db,
            session_id=session_id,
            team_id=team_id,
            user_id=alice_id,
            message_id=None,
            content="withdraw me",
        )
        from datetime import UTC, datetime, timedelta

        base_ts = datetime.now(UTC)
        p1.created_at = base_ts
        p2.created_at = base_ts + timedelta(seconds=1)
        p3.created_at = base_ts + timedelta(seconds=2)
        p_withdraw.created_at = base_ts + timedelta(seconds=3)
        await db.commit()

        # Atomic withdraw succeeds once, then returns None (409 at HTTP layer).
        removed = await pending_queue.withdraw_pending(
            db,
            pending_id=p_withdraw.id,
            session_id=session_id,
            team_id=team_id,
            user_id=alice_id,
        )
        assert removed is not None and removed.content == "withdraw me"
        again = await pending_queue.withdraw_pending(
            db,
            pending_id=p_withdraw.id,
            session_id=session_id,
            team_id=team_id,
            user_id=alice_id,
        )
        assert again is None

        # Consecutive same-user items merge (p1 + p2); Bob's p3 stays separate.
        batch1 = await pending_queue.drain_next_batch(db, session_id=session_id)
        assert [b.id for b in batch1] == [p1.id, p2.id]
        merged_text, _ = pending_queue.merge_batch_content(batch1)
        assert merged_text == "alice msg 1\n\nalice msg 2"

        batch2 = await pending_queue.drain_next_batch(db, session_id=session_id)
        assert [b.id for b in batch2] == [p3.id]
        await db.commit()


async def test_pending_http_endpoints_and_stream_interrupt(
    api_client: Any, database: Database, bus: NatsBus, settings: Settings
) -> None:
    team_id, alice_token, alice_id, _, _ = await _setup_org_and_users(api_client)
    sess_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=auth_header(alice_token),
        json={"title": "Interrupt test"},
    )
    assert sess_resp.status_code == 201
    session_id = sess_resp.json()["id"]

    # Enqueue a message directly and verify GET /pending, DELETE /pending/{id}, 409 on replay.
    async with database.session() as db:
        queued = await pending_queue.enqueue_pending(
            db,
            session_id=uuid.UUID(session_id),
            team_id=uuid.UUID(team_id),
            user_id=alice_id,
            message_id=None,
            content="edit me back",
        )
        queued_id = str(queued.id)
        await db.commit()

    listed = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/pending",
        headers=auth_header(alice_token),
    )
    assert listed.status_code == 200
    assert any(item["id"] == queued_id for item in listed.json())

    withdrawn = await api_client.delete(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/pending/{queued_id}",
        headers=auth_header(alice_token),
    )
    assert withdrawn.status_code == 200
    assert withdrawn.json()["content"] == "edit me back"

    replay = await api_client.delete(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/pending/{queued_id}",
        headers=auth_header(alice_token),
    )
    assert replay.status_code == 409

    # Stream interrupt preserves partial text.
    interrupt_event = asyncio.Event()
    interrupt_event.set()
    runtime = AgentRuntime(database, bus, settings)
    request = RunRequest(
        team_id=uuid.UUID(team_id),
        session_id=uuid.UUID(session_id),
        user_id=alice_id,
        content="hi",
    )
    outcome = await runtime.run(
        request,
        model=ScriptedModel(responses=[final_message("partial reply")]),
        interrupt_event=interrupt_event,
    )
    assert outcome.steer_interrupted is True
    assert "partial reply" in outcome.final_text


# ---------------------------------------------------------------------------
# Item 8: group quote, serial lock, unlinked context, auto-DM bind + redeem
# ---------------------------------------------------------------------------


async def test_channel_reply_quotes() -> None:
    transport = _RecordingTransport()
    await TelegramAdapter().send(
        {"bot_token": "tg"}, "555", "hi", transport=transport, reply_to_message_id="42"
    )
    await DiscordAdapter().send(
        {"bot_token": "dc"}, "ch-1", "hi", transport=transport, reply_to_message_id="m-9"
    )
    await SlackAdapter().send(
        {"bot_token": "sl"}, "C1", "hi", transport=transport, reply_to_message_id="1700.1"
    )
    assert transport.calls[0]["json"]["reply_to_message_id"] == 42
    assert transport.calls[0]["json"]["allow_sending_without_reply"] is True
    assert transport.calls[1]["json"]["message_reference"] == {"message_id": "m-9"}
    assert transport.calls[2]["json"]["thread_ts"] == "1700.1"


async def test_group_unlinked_context_stranger_dm_and_bind_redeem(
    api_client: Any, database: Database, bus: NatsBus, settings: Settings
) -> None:
    team_id_str, alice_token, alice_id, bob_token, bob_id = await _setup_org_and_users(api_client)
    team_id = uuid.UUID(team_id_str)

    async with database.session() as db:
        conn = ChannelConnection(
            team_id=team_id,
            user_id=alice_id,
            kind="telegram",
            name="group-bot",
            credentials=encrypt_secret(json.dumps({"bot_token": "tg-test"}), settings),
            group_policy="all",
        )
        db.add(conn)
        await db.commit()

    llm_calls = 0

    def _counting_factory(_cfg: Any) -> ScriptedModel:
        nonlocal llm_calls
        llm_calls += 1
        return ScriptedModel(responses=[final_message("should not happen")])

    transport = _RecordingTransport()
    service = ChannelIngressService(database, bus, settings, transport=transport)

    # 1) Unlinked passive group message -> stored as [Stranger (unlinked)], NO LLM call.
    passive = await service.handle(
        conn,
        ChannelInboundEvent(
            kind="telegram",
            external_chat_id="grp-1",
            is_group=True,
            external_user_id="stranger-1",
            display_name="Stranger",
            text="hello room",
            mentioned_bot=False,
            platform_message_id="101",
        ),
        model_factory=_counting_factory,
    )
    assert passive.handled is False
    assert passive.reason == "unlinked_context_only"
    assert llm_calls == 0

    # 2) First @OvO by stranger -> auto-DM bind link + polite quoted group reply, NO LLM call.
    mention = await service.handle(
        conn,
        ChannelInboundEvent(
            kind="telegram",
            external_chat_id="grp-1",
            is_group=True,
            external_user_id="stranger-1",
            display_name="Stranger",
            text="@ovo help",
            mentioned_bot=True,
            platform_message_id="102",
        ),
        model_factory=_counting_factory,
    )
    assert mention.handled is True
    assert mention.reason == "unlinked_invite_sent"
    assert llm_calls == 0
    assert len(transport.calls) == 2
    dm_call = transport.calls[0]
    group_call = transport.calls[1]
    assert dm_call["json"]["chat_id"] == "stranger-1"
    assert "token=" in dm_call["json"]["text"]
    assert group_call["json"]["reply_to_message_id"] == 102

    raw_token = dm_call["json"]["text"].split("token=")[1].split()[0]

    # Verify stored unlinked message label.
    async with database.session() as db:
        msgs = (
            await db.execute(select(Message).where(Message.session_id == mention.session_id))
        ).scalars().all()
        assert any("[Stranger (unlinked)]: hello room" in m.content for m in msgs)
        tokens = (
            await db.execute(
                select(ChannelBindToken).where(ChannelBindToken.team_id == team_id)
            )
        ).scalars().all()
        assert len(tokens) == 1

    # 3) Redeem bind token as Bob -> links stranger-1 to Bob and joins org.
    redeem = await api_client.post(
        "/api/v2/channels/bind-token/redeem",
        headers=auth_header(bob_token),
        json={"token": raw_token},
    )
    assert redeem.status_code == 200, redeem.text
    assert redeem.json()["ovo_user_id"] == str(bob_id)

    # Re-redeem fails (single-use).
    redeem_again = await api_client.post(
        "/api/v2/channels/bind-token/redeem",
        headers=auth_header(bob_token),
        json={"token": raw_token},
    )
    assert redeem_again.status_code == 404

    # 4) DM restricted fallback -> polite group reply explaining manual link.
    fail_transport = _RecordingTransport(fail_dm=True)
    fail_service = ChannelIngressService(database, bus, settings, transport=fail_transport)
    fallback = await fail_service.handle(
        conn,
        ChannelInboundEvent(
            kind="telegram",
            external_chat_id="grp-1",
            is_group=True,
            external_user_id="stranger-2",
            display_name="Shy",
            text="@ovo hi",
            mentioned_bot=True,
            platform_message_id="103",
        ),
        model_factory=_counting_factory,
    )
    assert fallback.reason == "unlinked_invite_sent"
    assert fallback.detail is not None and fallback.detail["dm_sent"] is False
    assert "couldn't send you a DM" in (fallback.reply or "")

    async with database.session() as db:
        ident = (
            await db.execute(
                select(ChannelIdentity).where(
                    ChannelIdentity.connection_id == conn.id,
                    ChannelIdentity.external_id == "stranger-1",
                )
            )
        ).scalar_one()
        assert ident.ovo_user_id == bob_id


async def test_group_serial_processing_lock(
    database: Database, bus: NatsBus, settings: Settings
) -> None:
    events: list[str] = []

    async def worker(label: str, delay: float) -> None:
        async with pending_queue.advisory_lock(database, f"channel_session:{sess_id}"):
            events.append(f"{label}:start")
            await asyncio.sleep(delay)
            events.append(f"{label}:end")

    sess_id = uuid.uuid4()
    await asyncio.gather(worker("A", 0.15), worker("B", 0.05))
    assert events in (
        ["A:start", "A:end", "B:start", "B:end"],
        ["B:start", "B:end", "A:start", "A:end"],
    )


# ---------------------------------------------------------------------------
# Item 11: MCP stdio forbidden + per-user OAuth isolation
# ---------------------------------------------------------------------------


async def test_mcp_rejects_stdio_and_isolates_per_user_oauth(
    api_client: Any,
    database: Database,
    bus: NatsBus,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Return a deterministic public IP for synthetic *.example.com hosts so real
    # SSRF validation still executes without depending on CI runner DNS.
    real_getaddrinfo = socket.getaddrinfo

    def _fake_getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(host, str) and host.endswith(".example.com"):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 443))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    team_id_str, alice_token, alice_id, bob_token, bob_id = await _setup_org_and_users(api_client)
    team_id = uuid.UUID(team_id_str)

    # stdio must be rejected with explicit 422 error code.
    bad = await api_client.post(
        f"/api/v2/teams/{team_id}/mcp/servers",
        headers=auth_header(alice_token),
        json={"tier": "server", "name": "bad-stdio", "transport": "stdio"},
    )
    assert bad.status_code == 422, bad.text
    assert bad.json()["detail"]["error"] == "stdio_transport_forbidden"

    # Shared OAuth server created by Alice (admin).
    async with database.session() as db:
        db.add(TeamMember(team_id=team_id, user_id=bob_id, role=TeamRole.MEMBER))
        server = McpServer(
            team_id=team_id,
            user_id=None,
            tier=McpTier.SERVER.value,
            name="shared-oauth",
            transport=McpTransport.HTTP.value,
            url="https://mcp.example.com/mcp",
            auth_mode="oauth",
            created_by=alice_id,
        )
        db.add(server)
        await db.commit()
        server_id = server.id

    # Mock discovery + DCR + token endpoint for httpx transport.
    def _mock_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/oauth-protected-resource":
            return httpx.Response(200, json={"authorization_servers": ["https://auth.example.com"]})
        if request.url.path == "/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "authorization_endpoint": "https://auth.example.com/authorize",
                    "token_endpoint": "https://auth.example.com/token",
                    "registration_endpoint": "https://auth.example.com/register",
                },
            )
        if request.url.path == "/register":
            return httpx.Response(
                201,
                json={
                    "client_id": "dyn-client-1",
                    "redirect_uris": ["http://127.0.0.1:8090/api/v2/mcp/oauth/callback"],
                },
            )
        if request.url.path == "/token":
            return httpx.Response(
                200,
                json={
                    "access_token": "tok-alice-secret",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                },
            )
        return httpx.Response(404)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_mock_handler))
    try:
        started = await start_oauth_flow(
            database,
            settings,
            server_id=server_id,
            user_id=alice_id,
            server_url="https://mcp.example.com/mcp",
            redirect_uri="http://127.0.0.1:8090/api/v2/mcp/oauth/callback",
            http_client=mock_client,
        )
        assert started["authorization_url"].startswith("https://auth.example.com/authorize?")

        done_server, done_user = await complete_oauth_callback(
            database,
            settings,
            code="auth-code-123",
            state=started["state"],
            http_client=mock_client,
        )
        assert done_server == server_id and done_user == alice_id
    finally:
        await mock_client.aclose()

    # Alice is authorized; Bob is NOT authorized on the SAME shared server.
    assert await get_oauth_status(database, settings, server_id=server_id, user_id=alice_id) is True
    assert await get_oauth_status(database, settings, server_id=server_id, user_id=bob_id) is False

    bob_status = await api_client.get(
        f"/api/v2/teams/{team_id}/mcp/servers/{server_id}/oauth/status",
        headers=auth_header(bob_token),
    )
    assert bob_status.status_code == 200 and bob_status.json()["authorized"] is False

    alice_status = await api_client.get(
        f"/api/v2/teams/{team_id}/mcp/servers/{server_id}/oauth/status",
        headers=auth_header(alice_token),
    )
    assert alice_status.status_code == 200 and alice_status.json()["authorized"] is True

    # Toolset assembly for Bob skips Alice's authorized server and flags oauth_required.
    bob_toolset = await build_mcp_toolset(
        database, bus, settings, team_id=team_id, speaker_user_id=bob_id
    )
    assert any(
        f["name"] == "shared-oauth" and f["error"] == "oauth_required"
        for f in bob_toolset.failures
    )

    # Storage isolation check.
    bob_storage = PostgresOAuthTokenStorage(
        database, settings, server_id=server_id, user_id=bob_id
    )
    assert await bob_storage.get_tokens() is None
    await bob_storage.set_client_info(
        OAuthClientInformationFull(
            client_id="bob-client",
            redirect_uris=[AnyUrl("http://127.0.0.1:8090/api/v2/mcp/oauth/callback")],
        )
    )
    await bob_storage.set_tokens(OAuthToken(access_token="tok-bob"))
    await revoke_oauth_tokens(database, server_id=server_id, user_id=alice_id)
    assert (
        await get_oauth_status(database, settings, server_id=server_id, user_id=alice_id)
        is False
    )
    assert (
        await get_oauth_status(database, settings, server_id=server_id, user_id=bob_id)
        is True
    )


# ---------------------------------------------------------------------------
# Item 12: built-in read-only skills + self-management tools
# ---------------------------------------------------------------------------


async def test_builtin_skills_read_only_and_self_management_hitl(
    api_client: Any, database: Database, settings: Settings
) -> None:
    expected = {
        "connect-channel",
        "connect-mcp",
        "create-skill",
        "manage-cron",
        "manage-heartbeat",
        "pair-client",
    }
    found = set(list_builtin_skill_names())
    if BUILTIN_SKILLS_DIR.is_dir() and found:
        assert expected <= found
        backend = ReadOnlySkillsBackend()
        assert backend.write("/hack.md", "nope").error == "read_only_builtin_skills"
        assert backend.delete("/connect-mcp/SKILL.md").error == "read_only_builtin_skills"
        read_res = backend.read("/connect-mcp/SKILL.md")
        assert read_res.error is None and read_res.file_data is not None

    assert "ovo_share_device" in SENSITIVE_TOOL_NAMES
    assert "ovo_create_skill_draft" in SENSITIVE_TOOL_NAMES

    team_id_str, _, alice_id, _, _ = await _setup_org_and_users(api_client)
    tools = {
        t.name: t
        for t in build_self_management_tools(
            database, settings, team_id=uuid.UUID(team_id_str), user_id=alice_id
        )
    }
    secret_form = json.loads(
        await tools["ovo_prepare_secret_form"].ainvoke(
            {"target": "telegram", "fields": ["bot_token"]}
        )
    )
    assert secret_form["action"] == "open_secret_form"
    assert "organizations?tab=channels&kind=telegram" in secret_form["settings_url"]


# ---------------------------------------------------------------------------
# Item 15: manual session compact
# ---------------------------------------------------------------------------


async def test_compact_session_endpoint(
    api_client: Any, scripted_factory: Any
) -> None:
    team_id, alice_token, _, _, _ = await _setup_org_and_users(api_client)
    sess_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=auth_header(alice_token),
        json={"title": "Compact test"},
    )
    assert sess_resp.status_code == 201
    session_id = sess_resp.json()["id"]

    scripted_factory(lambda _cfg: ScriptedModel(responses=[final_message("summary text")]))

    # Too few messages -> graceful no-op.
    resp = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/compact",
        headers=auth_header(alice_token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["compacted"] is False
    assert resp.json()["reason"] == "too_few_messages"


async def test_mcp_oauth_callback_html_and_json_negotiation(
    api_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ovo_server.api.v2 import mcp as mcp_api
    from ovo_server.services.mcp_oauth import McpOAuthError
    from ovo_server.services.ssrf import SsrfRefusedError

    server_id = uuid.uuid4()
    user_id = uuid.uuid4()

    async def _fake_ok(*_args: Any, **_kwargs: Any) -> tuple[uuid.UUID, uuid.UUID]:
        return server_id, user_id

    monkeypatch.setattr(mcp_api, "complete_oauth_callback", _fake_ok)

    html_resp = await api_client.get(
        "/api/v2/mcp/oauth/callback?code=c&state=s",
        headers={"Accept": "text/html,application/xhtml+xml"},
    )
    assert html_resp.status_code == 200
    assert "text/html" in html_resp.headers["content-type"]
    assert "BroadcastChannel" in html_resp.text
    assert str(server_id) in html_resp.text
    assert "window.close()" in html_resp.text
    assert "window.location.replace(" in html_resp.text
    assert "/#/mcp" in html_resp.text

    json_resp = await api_client.get(
        "/api/v2/mcp/oauth/callback?code=c&state=s",
        headers={"Accept": "application/json"},
    )
    assert json_resp.status_code == 200
    assert json_resp.json() == {
        "status": "authorized",
        "server_id": str(server_id),
        "user_id": str(user_id),
    }

    async def _fake_oauth_err(*_args: Any, **_kwargs: Any) -> tuple[uuid.UUID, uuid.UUID]:
        raise McpOAuthError("invalid <state>")

    monkeypatch.setattr(mcp_api, "complete_oauth_callback", _fake_oauth_err)
    err_html = await api_client.get(
        "/api/v2/mcp/oauth/callback?code=c&state=bad",
        headers={"Accept": "text/html"},
    )
    assert err_html.status_code == 400
    assert "invalid &lt;state&gt;" in err_html.text

    async def _fake_ssrf_err(*_args: Any, **_kwargs: Any) -> tuple[uuid.UUID, uuid.UUID]:
        raise SsrfRefusedError("private_ip", "http://127.0.0.1/mcp")

    monkeypatch.setattr(mcp_api, "complete_oauth_callback", _fake_ssrf_err)
    ssrf_html = await api_client.get(
        "/api/v2/mcp/oauth/callback?code=c&state=bad",
        headers={"Accept": "text/html"},
    )
    assert ssrf_html.status_code == 422
    assert "private_ip" in ssrf_html.text


async def test_maybe_generate_session_title_renames_default_only(
    api_client: Any,
    database: Database,
    bus: Any,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from langchain_core.messages import AIMessage

    from ovo_server.api.v2 import sessions as sessions_api
    from ovo_server.core.nats import team_session_events_subject
    from ovo_server.services.model_resolver import ResolvedModelConfig

    team_id, alice_token, alice_id, _, _ = await _setup_org_and_users(api_client)
    sess_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=auth_header(alice_token),
        json={"title": "New session"},
    )
    assert sess_resp.status_code == 201
    session_id = uuid.UUID(sess_resp.json()["id"])

    custom_resp = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=auth_header(alice_token),
        json={"title": "My custom title"},
    )
    assert custom_resp.status_code == 201
    custom_id = uuid.UUID(custom_resp.json()["id"])

    published: list[tuple[str, dict[str, Any]]] = []

    async def _capture_publish(subject: str, payload: dict[str, Any]) -> None:
        published.append((subject, payload))

    monkeypatch.setattr(bus, "publish_event", _capture_publish)

    class _TitleModel:
        async def ainvoke(self, _msgs: Any) -> AIMessage:
            return AIMessage(content='"OpenOctopus Release Notes"')

    import ovo_server.agent.model_router as model_router

    monkeypatch.setattr(model_router, "build_chat_model", lambda _cfg: _TitleModel())

    fake_ctx = SimpleNamespace(
        database=database,
        bus=bus,
        settings=settings,
        user=SimpleNamespace(user_id=alice_id),
    )
    resolved = ResolvedModelConfig(
        source="user",
        connection_id=None,
        provider="openai",
        model_name="gpt-4o-mini",
        api_key="sk-test",
        base_url=None,
        variant="high",
    )

    await sessions_api._maybe_generate_session_title(
        ctx=fake_ctx,  # type: ignore[arg-type]
        team_id=uuid.UUID(team_id),
        session_id=session_id,
        resolved=resolved,
        user_text="Summarize the latest OpenOctopus release",
        assistant_text="Here are the release notes.",
    )
    await sessions_api._maybe_generate_session_title(
        ctx=fake_ctx,  # type: ignore[arg-type]
        team_id=uuid.UUID(team_id),
        session_id=custom_id,
        resolved=resolved,
        user_text="Hello",
        assistant_text="Hi there",
    )

    renamed = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions/{session_id}",
        headers=auth_header(alice_token),
    )
    assert renamed.json()["title"] == "OpenOctopus Release Notes"
    assert renamed.json()["is_running"] is False

    unchanged = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions/{custom_id}",
        headers=auth_header(alice_token),
    )
    assert unchanged.json()["title"] == "My custom title"

    expected_subj = team_session_events_subject(team_id, str(session_id))
    assert any(
        subj == expected_subj
        and payload.get("type") == "session.updated"
        and payload.get("title") == "OpenOctopus Release Notes"
        for subj, payload in published
    )


