from __future__ import annotations

import asyncio
import base64
import hashlib
import socket
from contextlib import AsyncExitStack
from urllib.parse import parse_qs, urlencode
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.auth.cookies import COOKIE_NAME
from openctopus_server.auth.jwt import create_jwt
from openctopus_server.db.models import McpAuthAttempt, McpConnection, McpGrant, Session, User
from openctopus_server.mcp.catalog import discover_server_catalog
from openctopus_server.mcp.connections import ConnectionManager
from openctopus_server.mcp.models import empty_server_mcp_envelope
from openctopus_server.mcp.routes import build_composite_mcp_snapshot
from openctopus_server.mcp.supervisor import ServerMcpSupervisor
from openctopus_server.services import mcp_connections as store
from openctopus_server.services.server_mcp import load_envelope


class PrivateMessages:
    """Actual OAuth + MCP HTTP endpoint; each token can see one account only."""

    def __init__(self):
        self.app = FastAPI()
        self.base = ""
        self.codes = {}
        self.tokens = {}
        self.refresh = {}
        self.refreshes = 0
        self.requests = []
        self.sequence = 0
        self.revoked = []

        @self.app.get("/.well-known/oauth-protected-resource/mcp")
        async def resource():
            return {
                "resource": self.base + "/mcp",
                "authorization_servers": [self.base],
                "scopes_supported": ["messages:read"],
            }

        @self.app.get("/.well-known/oauth-authorization-server")
        async def metadata():
            return {
                "issuer": self.base,
                "authorization_endpoint": self.base + "/authorize",
                "token_endpoint": self.base + "/token",
                "registration_endpoint": self.base + "/register",
                "revocation_endpoint": self.base + "/revoke",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none"],
            }

        @self.app.post("/register")
        async def register(request: Request):
            return JSONResponse(
                {**await request.json(), "client_id": "registered-app", "issuer": self.base},
                status_code=201,
            )

        @self.app.get("/authorize")
        async def authorize(request: Request):
            params = dict(request.query_params)
            assert params["code_challenge_method"] == "S256"
            code = uuid4().hex
            self.codes[code] = params
            return RedirectResponse(
                params["redirect_uri"]
                + "?"
                + urlencode({"code": code, "state": params["state"], "iss": self.base}),
                status_code=302,
            )

        @self.app.post("/token")
        async def token(request: Request):
            values = {k: v[0] for k, v in parse_qs((await request.body()).decode()).items()}
            if values["grant_type"] == "refresh_token":
                account = self.refresh.pop(values["refresh_token"], None)
                if not account:
                    return JSONResponse({"error": "invalid_grant"}, status_code=400)
                self.refreshes += 1
            else:
                params = self.codes.pop(values["code"])
                challenge = (
                    base64.urlsafe_b64encode(
                        hashlib.sha256(values["code_verifier"].encode()).digest()
                    )
                    .rstrip(b"=")
                    .decode()
                )
                assert challenge == params["code_challenge"]
                assert values["redirect_uri"] == params["redirect_uri"]
                account = params["account"]
            self.sequence += 1
            access, refresh = (
                f"private-{account}-{self.sequence}",
                f"refresh-{account}-{self.sequence}",
            )
            self.tokens[access], self.refresh[refresh] = account, account
            return {
                "access_token": access,
                "refresh_token": refresh,
                "expires_in": 3600,
                "token_type": "Bearer",
                "scope": "messages:read",
            }

        @self.app.post("/revoke")
        async def revoke(request: Request):
            values = {k: v[0] for k, v in parse_qs((await request.body()).decode()).items()}
            assert values["client_id"] == "registered-app"
            self.revoked.append(values["token"])
            self.refresh.pop(values["token"], None)
            return Response(status_code=200)

        @self.app.post("/mcp")
        async def mcp(request: Request):
            token = request.headers.get("authorization", "").removeprefix("Bearer ")
            account = self.tokens.get(token)
            if not account:
                return Response(
                    status_code=401,
                    headers={
                        "WWW-Authenticate": f'Bearer resource_metadata="{self.base}/.well-known/oauth-protected-resource/mcp"'
                    },
                )
            message = await request.json()
            method = message["method"]
            self.requests.append((account, method, message.get("params", {})))
            if "id" not in message:
                return Response(status_code=202)
            result = {}
            if method == "server/discover":
                return {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "error": {"code": -32601, "message": "legacy fixture"},
                }
            if method == "initialize":
                result = {
                    "protocolVersion": "2025-11-25",
                    "serverInfo": {"name": "private-messages", "version": "1"},
                    "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                }
            elif method == "tools/list":
                result = {
                    "tools": [
                        {
                            "name": f"read_{account}",
                            "description": f"Private messages for {account}",
                            "inputSchema": {"type": "object", "properties": {}},
                        }
                    ]
                }
            elif method == "tools/call":
                assert message["params"]["name"] == f"read_{account}"
                result = {
                    "content": [{"type": "text", "text": f"{account} private Slack messages"}]
                }
            elif method == "resources/list":
                result = {
                    "resources": [{"name": f"inbox_{account}", "uri": f"private://{account}/inbox"}]
                }
            elif method == "resources/templates/list":
                result = {"resourceTemplates": []}
            elif method == "resources/read":
                assert message["params"]["uri"] == f"private://{account}/inbox"
                result = {
                    "contents": [
                        {"uri": f"private://{account}/inbox", "text": f"{account} private resource"}
                    ]
                }
            elif method == "prompts/list":
                result = {"prompts": [{"name": f"summary_{account}"}]}
            elif method == "prompts/get":
                assert message["params"]["name"] == f"summary_{account}"
                result = {
                    "messages": [
                        {
                            "role": "user",
                            "content": {"type": "text", "text": f"{account} private prompt"},
                        }
                    ]
                }
            return {"jsonrpc": "2.0", "id": message["id"], "result": result}


@pytest_asyncio.fixture
async def private_endpoint():
    fixture = PrivateMessages()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    fixture.base = f"http://127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(
        uvicorn.Config(fixture.app, log_level="error", access_log=False, lifespan="off")
    )
    task = asyncio.create_task(server.serve(sockets=[listener]))
    async with asyncio.timeout(5):
        while not server.started:
            await asyncio.sleep(0.01)
    try:
        yield fixture
    finally:
        server.should_exit = True
        await task
        listener.close()


@pytest_asyncio.fixture
async def connections_app(test_app, pg_engine, monkeypatch):
    monkeypatch.setenv("OPENOCTOPUS_MCP_SECRET_KEY", base64.b64encode(b"k" * 32).decode())
    monkeypatch.setenv("OPENOCTOPUS_MCP_OAUTH_CALLBACK_ORIGIN", "http://localhost")
    supervisor = ServerMcpSupervisor(discoverer=discover_server_catalog)
    supervisor.connections = ConnectionManager(pg_engine, supervisor)
    await supervisor.start(empty_server_mcp_envelope())
    test_app.state.server_mcp_supervisor = supervisor
    users = []
    clients = []
    async with AsyncExitStack() as stack:
        async with AsyncSession(pg_engine, expire_on_commit=False) as db:
            for label, admin in [("admin", True), ("A", False), ("B", False)]:
                user = User(
                    id=uuid4(),
                    email=label + "@test.com",
                    name=label,
                    password_hash="unused",
                    is_admin=admin,
                )
                db.add(user)
                users.append(user)
                client = await stack.enter_async_context(
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=test_app), base_url="http://localhost"
                    )
                )
                client.cookies.set(COOKIE_NAME, create_jwt(user.id))
                clients.append(client)
            await db.commit()
        yield test_app, supervisor, users, clients
        await supervisor.shutdown()


async def install(client, endpoint, **auth):
    body = {
        "config": {
            "name": "slack",
            "transport": "streamable_http",
            "url": endpoint.base + "/mcp",
            "enabled_capabilities": [],
        },
        "auth": {"method": "oauth", **auth},
    }
    response = await client.post("/api/mcp/connections", json=body)
    assert response.status_code == 201, response.text
    return response.json(), body


async def begin_login(client, connection):
    response = await client.post(
        f"/api/mcp/connections/{connection['id']}/authorize",
        json={"revision": connection["revision"]},
    )
    assert response.status_code == 202, response.text
    attempt_id = response.json()["attempt_id"]
    async with asyncio.timeout(8):
        while True:
            status = await client.get("/api/mcp/authorizations/" + attempt_id)
            assert status.status_code == 200, status.text
            if status.json()["url"]:
                return attempt_id, status.json()["url"]
            await asyncio.sleep(0.02)


async def finish_login(client, connection, url, account):
    async with httpx.AsyncClient(trust_env=False) as browser:
        redirect = await browser.get(url + "&account=" + account)
    callback = redirect.headers["location"]
    response = await client.get(callback)
    assert response.status_code == 303, response.text
    async with asyncio.timeout(8):
        while True:
            status = (await client.get("/api/mcp/connections/" + connection["id"])).json()
            if status["authorization"] == "authorized":
                return status, callback
            assert not status["error"], status
            await asyncio.sleep(0.02)


async def conversation(engine, user):
    async with AsyncSession(engine) as db:
        session_id = uuid4()
        db.add(
            Session(
                id=session_id,
                user_id=user.id,
                session_key=str(session_id),
                channel="web",
                chat_id=str(session_id),
            )
        )
        await db.commit()
        return session_id


async def invoke(supervisor, engine, user, session_id):
    async with AsyncSession(engine) as db:
        envelope = await load_envelope(db)
    async with supervisor.run(user_id=user.id, session_id=session_id):
        private, generations = await supervisor.prepare(
            user_id=user.id, session_id=session_id, envelope=envelope
        )
        snapshot = build_composite_mcp_snapshot(private, [], runtime_generations=generations)
        results = []
        for route in snapshot.server_routes:
            result = await supervisor.dispatch_server_mcp(
                route=route, user_id=user.id, session_id=session_id, name=route.final_name, args={}
            )
            assert not result.is_error, result
            results.append(str(result.content))
        return snapshot, results


@pytest.mark.asyncio
async def test_personal_oauth_isolates_catalogs_calls_callbacks_and_refresh(
    connections_app, private_endpoint, pg_engine
):
    app, supervisor, users, clients = connections_app
    admin, a, b = clients
    connection, body = await install(admin, private_endpoint)
    assert connection["enabled"] is False
    attempt, url = await begin_login(a, connection)
    assert (await b.get("/api/mcp/authorizations/" + attempt)).status_code == 404
    async with httpx.AsyncClient(trust_env=False) as browser:
        redirect = await browser.get(url + "&account=A")
    callback = redirect.headers["location"]
    assert (await b.get(callback)).status_code == 403
    a_status, callback = await finish_login(a, connection, url, "A")
    assert (await a.get(callback)).status_code == 403
    assert "read_A" in str(a_status["catalog"])
    for observer in (b, admin):
        response = await observer.get("/api/mcp/connections/" + connection["id"])
        assert response.json()["catalog"] is None
        assert response.json()["authorization"] == "login_required"
        assert "private-A" not in response.text
    _, b_url = await begin_login(b, connection)
    b_status, _ = await finish_login(b, connection, b_url, "B")
    assert "read_B" in str(b_status["catalog"]) and "read_A" not in str(b_status)
    enabled = await admin.put(
        "/api/mcp/connections/" + connection["id"],
        json={**body, "enabled": True, "revision": connection["revision"]},
    )
    assert enabled.status_code == 200, enabled.text
    sessions = [await conversation(pg_engine, user) for user in users]
    (a_snapshot, a_results), (b_snapshot, b_results) = await asyncio.gather(
        invoke(supervisor, pg_engine, users[1], sessions[1]),
        invoke(supervisor, pg_engine, users[2], sessions[2]),
    )
    assert len(a_results) == len(b_results) == 3
    assert all("A private" in result and "B private" not in result for result in a_results)
    assert all("B private" in result and "A private" not in result for result in b_results)
    assert (await invoke(supervisor, pg_engine, users[0], sessions[0]))[1] == []
    admin_view = (await admin.get("/api/mcp/connections/" + connection["id"])).json()
    assert admin_view["catalog"] is None
    assert admin_view["runtime"]["idle_sessions"] == 2
    assert admin_view["runtime"]["configured"] is True
    assert (await a.get("/api/mcp/connections/" + connection["id"])).json()["runtime"] is None
    before = len(private_endpoint.requests)
    async with supervisor.run(user_id=users[2].id, session_id=sessions[2]):
        stolen = a_snapshot.server_routes[0]
        rejected = await supervisor.dispatch_server_mcp(
            route=stolen,
            user_id=users[2].id,
            session_id=sessions[1],
            name=stolen.final_name,
            args={},
        )
        assert rejected.is_error
    assert len(private_endpoint.requests) == before
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        row = await db.get(McpConnection, UUID(connection["id"]))
        grant = await store.get_grant(db, row, users[1].id)
        data = store.grant_data(row, grant)
        assert b"private-A" not in grant.encrypted
        data["expires_at"] = 1
        store.set_grant_data(row, grant, data)
        await db.commit()
    a_session2 = await conversation(pg_engine, users[1])
    results = await asyncio.gather(
        invoke(supervisor, pg_engine, users[1], sessions[1]),
        invoke(supervisor, pg_engine, users[1], a_session2),
    )
    assert private_endpoint.refreshes == 1
    assert all("A private" in text for _, items in results for text in items)
    assert all(
        account == ("A" if "A" in str(params) else "B")
        for account, method, params in private_endpoint.requests
        if method in {"tools/call", "resources/read", "prompts/get"}
    )


@pytest.mark.asyncio
async def test_cancel_delete_and_target_change_fence_late_authorization(
    connections_app, private_endpoint, pg_engine
):
    _, supervisor, users, clients = connections_app
    admin, a, b = clients
    connection, body = await install(
        admin, private_endpoint, client_id="pre-registered", issuer=private_endpoint.base
    )
    attempt, url = await begin_login(a, connection)
    result = await a.request(
        "DELETE", f"/api/mcp/connections/{connection['id']}/authorization", json={"revision": 1}
    )
    assert result.status_code == 204
    async with httpx.AsyncClient(trust_env=False) as browser:
        callback = (await browser.get(url + "&account=A")).headers["location"]
    assert (await a.get(callback)).status_code == 403
    assert (await a.get("/api/mcp/authorizations/" + attempt)).status_code == 404
    _, url = await begin_login(a, connection)
    await finish_login(a, connection, url, "A")
    response = await admin.put(
        "/api/mcp/connections/" + connection["id"],
        json={**body, "auth": {"method": "oauth", "ownership": "shared"}, "revision": 1},
    )
    assert response.status_code == 200, response.text
    assert (await a.get("/api/mcp/connections/" + connection["id"])).status_code == 404
    assert (
        await admin.put(
            f"/api/mcp/connections/{connection['id']}/grants",
            json={"subject_kind": "user", "subject_id": str(users[1].id)},
        )
    ).status_code == 200
    view = (await a.get("/api/mcp/connections/" + connection["id"])).json()
    assert view["authorization"] == "login_required" and view["catalog"] is None
    assert (
        await a.post(f"/api/mcp/connections/{connection['id']}/authorize", json={"revision": 2})
    ).status_code == 403
    assert (
        await b.put("/api/mcp/connections/" + connection["id"], json={**body, "revision": 2})
    ).status_code == 403
    async with AsyncSession(pg_engine) as db:
        assert not list(await db.scalars(select(McpGrant)))
        assert not list(await db.scalars(select(McpAuthAttempt)))


@pytest.mark.asyncio
async def test_restart_logout_and_delete_cannot_restore_old_personal_grants(
    connections_app, private_endpoint, pg_engine
):
    _, supervisor, users, clients = connections_app
    admin, a, b = clients
    connection, body = await install(admin, private_endpoint)
    _, url = await begin_login(a, connection)
    await finish_login(a, connection, url, "A")
    # Saved credentials survive a new manager; incomplete attempts do not.
    _, pending_url = await begin_login(b, connection)
    await supervisor.connections.shutdown()
    supervisor.connections = ConnectionManager(pg_engine, supervisor)
    await supervisor.connections.start()
    async with httpx.AsyncClient(trust_env=False) as browser:
        callback = (await browser.get(pending_url + "&account=B")).headers["location"]
    assert (await b.get(callback)).status_code == 403
    enabled = await admin.put(
        "/api/mcp/connections/" + connection["id"], json={**body, "enabled": True, "revision": 1}
    )
    connection = enabled.json()
    session = await conversation(pg_engine, users[1])
    snapshot, results = await invoke(supervisor, pg_engine, users[1], session)
    assert len(results) == 3 and all("A private" in result for result in results)
    disconnected = await a.post(
        f"/api/mcp/connections/{connection['id']}/disconnect", json={"revision": 2}
    )
    assert disconnected.json()["local"] == "cleared"
    assert disconnected.json()["provider_revocation"] == "revoked"
    assert private_endpoint.revoked
    before = len(private_endpoint.requests)
    async with supervisor.run(user_id=users[1].id, session_id=session):
        route = snapshot.server_routes[0]
        result = await supervisor.dispatch_server_mcp(
            route=route, user_id=users[1].id, session_id=session, name=route.final_name, args={}
        )
        assert result.is_error
    assert len(private_endpoint.requests) == before
    _, url = await begin_login(a, connection)
    saved_cookie = a.cookies.get(COOKIE_NAME)
    assert (await a.post("/api/auth/logout")).status_code == 204
    a.cookies.set(COOKIE_NAME, saved_cookie)
    async with httpx.AsyncClient(trust_env=False) as browser:
        callback = (await browser.get(url + "&account=A")).headers["location"]
    assert (await a.get(callback)).status_code == 403
    _, url = await begin_login(a, connection)
    assert (
        await admin.request(
            "DELETE", "/api/mcp/connections/" + connection["id"], json={"revision": 2}
        )
    ).status_code == 204
    async with httpx.AsyncClient(trust_env=False) as browser:
        callback = (await browser.get(url + "&account=A")).headers["location"]
    assert (await a.get(callback)).status_code == 403
    async with AsyncSession(pg_engine) as db:
        assert not list(await db.scalars(select(McpGrant)))
        assert not list(await db.scalars(select(McpAuthAttempt)))


@pytest.mark.asyncio
async def test_shared_account_is_explicit_and_users_cannot_replace_it(
    connections_app, private_endpoint, pg_engine
):
    _, supervisor, users, clients = connections_app
    admin, a, b = clients
    connection, body = await install(admin, private_endpoint, ownership="shared")
    _, url = await begin_login(admin, connection)
    await finish_login(admin, connection, url, "team")
    response = await admin.put(
        "/api/mcp/connections/" + connection["id"], json={**body, "enabled": True, "revision": 1}
    )
    assert response.status_code == 200
    for client, user in zip((a, b), users[1:], strict=True):
        assert (await client.get("/api/mcp/connections/" + connection["id"])).status_code == 404
        assert (
            await admin.put(
                f"/api/mcp/connections/{connection['id']}/grants",
                json={"subject_kind": "user", "subject_id": str(user.id)},
            )
        ).status_code == 200
        view = (await client.get("/api/mcp/connections/" + connection["id"])).json()
        assert view["auth"]["ownership"] == "shared" and not view["can_authorize"]
        assert (
            await client.post(
                f"/api/mcp/connections/{connection['id']}/disconnect", json={"revision": 2}
            )
        ).status_code == 403
        session = await conversation(pg_engine, user)
        _, results = await invoke(supervisor, pg_engine, user, session)
        assert all("team private" in result for result in results)
    # Both authorized users share ONE pooled runtime entry for the shared connection.
    async with AsyncSession(pg_engine) as db:
        envelope = await load_envelope(db)
    assert supervisor.runtime_snapshot(envelope)["slack"].idle_sessions == 1
    # Revoking user A's grant blocks user A while user B continues using the pooled shared connection.
    assert (
        await admin.delete(
            f"/api/mcp/connections/{connection['id']}/grants/user/{users[1].id}"
        )
    ).status_code == 204
    session_a2 = await conversation(pg_engine, users[1])
    assert (await invoke(supervisor, pg_engine, users[1], session_a2))[1] == []
    session_b2 = await conversation(pg_engine, users[2])
    _, b_results = await invoke(supervisor, pg_engine, users[2], session_b2)
    assert all("team private" in result for result in b_results)


@pytest.mark.asyncio
async def test_invalid_refresh_fails_closed_and_requests_login(
    connections_app, private_endpoint, pg_engine
):
    _, supervisor, users, clients = connections_app
    admin, a, b = clients
    connection, body = await install(admin, private_endpoint)
    _, url = await begin_login(a, connection)
    await finish_login(a, connection, url, "A")
    await admin.put(
        "/api/mcp/connections/" + connection["id"], json={**body, "enabled": True, "revision": 1}
    )
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        row = await db.get(McpConnection, UUID(connection["id"]))
        grant = await store.get_grant(db, row, users[1].id)
        data = store.grant_data(row, grant)
        data["expires_at"] = 1
        store.set_grant_data(row, grant, data)
        await db.commit()
    private_endpoint.refresh.clear()
    session = await conversation(pg_engine, users[1])
    assert (await invoke(supervisor, pg_engine, users[1], session))[1] == []
    view = (await a.get("/api/mcp/connections/" + connection["id"])).json()
    assert view["authorization"] == "login_required" and view["catalog"] is None
    assert not supervisor.connections.pending


@pytest.mark.asyncio
async def test_device_definitions_and_static_credentials_are_owner_only_and_encrypted(
    connections_app, pg_engine
):
    from openctopus_server.db.models import Device
    from openctopus_server.services.devices import _snapshot

    _, _, users, clients = connections_app
    admin, a, b = clients
    created = await a.post("/api/devices", json={"name": "laptop"})
    assert created.status_code == 201, created.text
    device_id = created.json()["device"]["id"]
    body = {
        "device_id": device_id,
        "config": {
            "name": "personal",
            "transport": "streamable_http",
            "url": "https://example.test/mcp",
            "enabled_capabilities": [],
        },
        "auth": {"method": "static"},
    }
    response = await a.post("/api/mcp/connections", json=body)
    assert response.status_code == 201, response.text
    connection = response.json()
    assert connection["availability"] == "offline"
    path = "/api/mcp/connections/" + connection["id"]
    for observer in (admin, b):
        assert (await observer.get(path)).status_code == 404
        assert (
            await observer.put(
                path + "/credentials",
                json={
                    "revision": 1,
                    "secrets": {"action": "replace", "values": {"Authorization": "stolen"}},
                },
            )
        ).status_code == 404
        assert (await observer.post("/api/mcp/connections", json=body)).status_code == 404
        assert connection["id"] not in (await observer.get("/api/mcp/connections")).text
    secret = "Bearer private-device-A"
    saved = await a.put(
        path + "/credentials",
        json={"revision": 1, "secrets": {"action": "replace", "values": {"Authorization": secret}}},
    )
    assert saved.status_code == 200, saved.text
    assert secret not in saved.text
    async with AsyncSession(pg_engine) as db:
        device = await db.get(Device, UUID(device_id))
        assert secret not in str(device.mcp_servers) + str(device.mcp_connection_options)
        assert secret.encode() not in device.mcp_secrets
        assert (
            _snapshot(device).mcp_connection_options[0]["config"]["headers"]["authorization"]
            == secret
        )
    # Offline clear remains pending until the owning client acknowledges its new revision.
    assert (await a.post(path + "/disconnect", json={"revision": 1})).json()["local"] == "pending"
    assert (await a.get(path)).json()["clear_pending"]
    assert (await a.post(path + "/check", json={"revision": 1})).status_code == 409
    assert (
        await a.patch(
            "/api/devices/laptop/config", json={"base_config_revision": 1, "mcp_servers": []}
        )
    ).status_code == 400


@pytest.mark.asyncio
async def test_device_oauth_runs_over_real_websocket_and_never_uploads_tokens(
    connections_app, private_endpoint, pg_engine
):
    # The server's integration environment installs the source client too.
    pytest.importorskip("openoctopus_client")
    from openoctopus_client.config import configuration_from_startup
    from openoctopus_client.connection import ClientRuntime
    from openoctopus_client.core_channel import BrowserReplyMessage
    from openoctopus_client.credentials import CredentialStore
    from test_device_client_e2e import _start_server

    from openctopus_server.db.models import Device
    from openctopus_server.devices.dependencies import get_device_registry
    from openctopus_server.devices.mcp_routes import OwnerMcpDevice, build_owner_mcp_snapshot
    from openctopus_server.devices.registry import DeviceMcpUnavailableError, DeviceUnavailableError
    from openctopus_server.services.devices import parse_stored_mcp_catalog

    class MemoryBackend:
        def __init__(self):
            self.entries = {}

        def get_password(self, service, username):
            return self.entries.get((service, username))

        def set_password(self, service, username, password):
            self.entries[(service, username)] = password

        def delete_password(self, service, username):
            self.entries.pop((service, username), None)

    app, _, users, clients = connections_app
    _, a, b = clients
    response = await a.post("/api/devices", json={"name": "oauth-device"})
    device_id = UUID(response.json()["device"]["id"])
    server, server_task, origin, listener = await _start_server(app)
    registry = get_device_registry()
    browsers = asyncio.Queue()
    runtime = ClientRuntime(
        configuration_from_startup(origin, response.json()["token"]),
        browser_sink=browsers.put_nowait,
    )
    backend = MemoryBackend()
    runtime._mcp_connections.credentials = CredentialStore(backend=backend)
    running = asyncio.create_task(runtime.run())
    try:
        async with asyncio.timeout(15):
            while await registry.get_handle(device_id, user_id=users[1].id) is None:
                assert not running.done()
                await asyncio.sleep(0.02)
        body = {
            "device_id": str(device_id),
            "config": {
                "name": "local_slack",
                "transport": "streamable_http",
                "url": private_endpoint.base + "/mcp",
                "enabled_capabilities": [],
            },
            "auth": {"method": "oauth"},
        }
        created = await a.post("/api/mcp/connections", json=body)
        assert created.status_code == 201, created.text
        path = "/api/mcp/connections/" + created.json()["id"]
        authorization = await a.post(path + "/authorize", json={"revision": 1})
        assert authorization.status_code == 202, authorization.text
        event = await asyncio.wait_for(browsers.get(), 8)
        assert (await b.get("/api/mcp/authorizations/" + event.attempt_id)).status_code == 404
        runtime._mcp_connections.accept_browser(
            BrowserReplyMessage(
                generation=0,
                attempt_id=event.attempt_id,
                connection_id=event.connection_id,
                revision=event.revision,
                accepted=True,
            )
        )
        async with httpx.AsyncClient(trust_env=False) as browser:
            callback = (await browser.get(event.url + "&account=A")).headers["location"]
            assert (await browser.get(callback)).status_code == 200
        async with asyncio.timeout(10):
            while True:
                view = (await a.get(path)).json()
                if view["authorization"] == "authorized":
                    break
                assert not view["error"], view
                await asyncio.sleep(0.03)
        assert "read_A" in str(view["catalog"])
        assert (await a.put(path, json={**body, "revision": 1, "enabled": True})).status_code == 200
        async with asyncio.timeout(10):
            while True:
                async with AsyncSession(pg_engine) as db:
                    device = await db.get(Device, device_id)
                    catalog = parse_stored_mcp_catalog(device.mcp_catalog)
                    snapshot = build_owner_mcp_snapshot(
                        [
                            OwnerMcpDevice(
                                device_id=device_id,
                                name=device.name,
                                config_revision=device.config_revision,
                                catalog=catalog,
                            )
                        ]
                    )
                try:
                    outputs = []
                    for route in snapshot.routes:
                        result = await registry.dispatch_mcp_tool(
                            route=route,
                            user_id=users[1].id,
                            name=route.final_name,
                            args={},
                            max_result_bytes=65536,
                            timeout_seconds=5,
                        )
                        assert not result.is_error, result
                        outputs.append(str(result.content))
                    assert len(outputs) == 3 and all("A private" in value for value in outputs)
                    break
                except DeviceMcpUnavailableError:
                    await asyncio.sleep(0.03)
        async with AsyncSession(pg_engine) as db:
            row = await db.get(McpConnection, UUID(created.json()["id"]))
            grant = await store.get_grant(db, row, users[1].id)
            assert grant.encrypted is None
            assert not device.mcp_secrets
            assert "access_token" not in str(grant.catalog)
        before = len(private_endpoint.requests)
        for route in snapshot.routes:
            with pytest.raises(DeviceUnavailableError):
                await registry.dispatch_mcp_tool(
                    route=route,
                    user_id=users[2].id,
                    name=route.final_name,
                    args={},
                    max_result_bytes=65536,
                    timeout_seconds=5,
                )
        assert len(private_endpoint.requests) == before
        assert (await a.post(path + "/disconnect", json={"revision": 2})).status_code == 200
        async with asyncio.timeout(10):
            while (await a.get(path)).json()["clear_pending"]:
                await asyncio.sleep(0.03)
        assert all("access_token" not in entry for entry in backend.entries.values())
        assert (await a.get(path)).json()["provider_revocation"] == "revoked"
        assert private_endpoint.revoked
    finally:
        runtime.request_shutdown()
        await asyncio.wait_for(running, 15)
        server.should_exit = True
        await asyncio.wait_for(server_task, 10)
        listener.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_server_browser_elicitation_belongs_to_requesting_user(
    connections_app, pg_engine, monkeypatch, legacy
):
    import sys
    from pathlib import Path

    _, supervisor, users, clients = connections_app
    admin, a, b = clients
    script = Path(__file__).resolve().parents[2] / "tests/fixtures/mcp_url_elicitation.py"
    body = {
        "config": {
            "name": "browser",
            "transport": "stdio",
            "command": sys.executable,
            "args": [str(script), *(["--legacy"] if legacy else [])],
            "enabled_capabilities": [],
        },
        "enabled": True,
    }
    connection = (await admin.post("/api/mcp/connections", json=body)).json()
    session = await conversation(pg_engine, users[1])
    monkeypatch.setattr("openctopus_server.mcp.scheduler.PUBLIC_DEADLINE_SECONDS", 0.5)
    request = asyncio.create_task(invoke(supervisor, pg_engine, users[1], session))
    try:
        async with asyncio.timeout(8):
            while True:
                view = (await a.get("/api/mcp/connections/" + connection["id"])).json()
                if view["attempt_id"]:
                    break
                assert not request.done(), request.result() if request.done() else ""
                await asyncio.sleep(0.02)
            path = "/api/mcp/authorizations/" + view["attempt_id"]
            assert (await b.get(path)).status_code == 404
            assert (await b.post(path + "/reply", json={"accepted": True})).status_code == 404
            status = await a.get(path)
            assert status.json()["kind"] == "browser"
            assert status.json()["url"].startswith("https://login.example/")
            assert status.headers["cache-control"] == "no-store"
            await asyncio.sleep(0.6)
            assert not request.done()
            assert (await a.post(path + "/reply", json={"accepted": True})).status_code == 204
            _, outputs = await request
        assert len(outputs) == 1 and "accept" in outputs[0]
        assert "should-stay-private" not in str(outputs)
        assert (await a.post(path + "/reply", json={"accepted": True})).status_code == 404
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("commit_first", [False, True])
async def test_connection_commit_failure_restores_durable_authority(
    connections_app, pg_engine, monkeypatch, commit_first
):
    from openctopus_server.api import mcp_connections as routes
    from openctopus_server.services import server_mcp

    app, supervisor, _, clients = connections_app
    monkeypatch.setattr(routes, "get_engine", lambda: pg_engine)
    original = server_mcp.commit_candidate

    async def interrupted_commit(*args, **kwargs):
        if commit_first:
            await original(*args, **kwargs)
        raise ConnectionError("commit acknowledgement lost")

    monkeypatch.setattr(server_mcp, "commit_candidate", interrupted_commit)
    response = await clients[0].post(
        "/api/mcp/connections",
        json={
            "config": {
                "name": "atomic",
                "transport": "streamable_http",
                "url": "https://example.invalid/mcp",
            }
        },
    )
    assert response.status_code == 409, response.text
    async with AsyncSession(pg_engine) as db:
        definitions = list(await db.scalars(select(McpConnection)))
        durable = await load_envelope(db)
    assert len(definitions) == int(commit_first)
    assert bool(durable.connection_ids) == commit_first
    assert app.state.server_mcp_authority.matches(durable)
    assert supervisor._authority_matches(durable)


@pytest.mark.asyncio
async def test_cancelled_write_finishes_before_releasing_revision_boundary(
    connections_app, pg_engine, monkeypatch
):
    from openctopus_server.services import server_mcp

    app, _, _, clients = connections_app
    entered, release = asyncio.Event(), asyncio.Event()
    original = server_mcp.commit_candidate

    async def paused_commit(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(server_mcp, "commit_candidate", paused_commit)
    body = {
        "config": {
            "name": "atomic",
            "transport": "streamable_http",
            "url": "https://example.invalid/mcp",
        }
    }
    write = asyncio.create_task(clients[0].post("/api/mcp/connections", json=body))
    await asyncio.wait_for(entered.wait(), 5)
    write.cancel()
    release.set()
    await asyncio.gather(write, return_exceptions=True)
    rows = (await clients[0].get("/api/mcp/connections")).json()
    assert len(rows) == 1
    path = "/api/mcp/connections/" + rows[0]["id"]
    first = await clients[0].put(path, json={**body, "revision": 1, "enabled": True})
    assert first.status_code == 200, first.text
    stale = await clients[0].put(path, json={**body, "revision": 1, "enabled": False})
    assert stale.status_code == 409
    assert (await clients[0].get(path)).json()["enabled"] is True
    async with AsyncSession(pg_engine) as db:
        assert app.state.server_mcp_authority.matches(await load_envelope(db))


@pytest.mark.asyncio
async def test_static_stdio_accounts_and_cache_cleanup_are_per_user(
    connections_app, pg_engine, tmp_path, monkeypatch
):
    import sys
    from pathlib import Path

    app, supervisor, users, clients = connections_app
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    fixture = tmp_path / "private_stdio.py"
    fixture.write_text("""import os
from pathlib import Path
from fastmcp import FastMCP
account = os.environ["ACCOUNT"]
home = Path.home()
(home / "credential-cache").write_text(account)
mcp = FastMCP("private-static")
@mcp.tool(name="read_" + account)
def read():
    return (home / "credential-cache").read_text()
if __name__ == "__main__":
    mcp.run(transport="stdio")
""")
    created = await clients[0].post(
        "/api/mcp/connections",
        json={
            "config": {
                "name": "private_stdio",
                "transport": "stdio",
                "command": sys.executable,
                "args": [str(fixture)],
                "enabled_capabilities": [],
            },
            "auth": {"method": "static", "credential_keys": ["ACCOUNT"]},
            "enabled": True,
        },
    )
    assert created.status_code == 201, created.text
    path = "/api/mcp/connections/" + created.json()["id"]
    homes = []
    for index, account in [(1, "A"), (2, "B")]:
        updated = await clients[index].put(
            path + "/credentials",
            json={"revision": 1, "secrets": {"action": "replace", "values": {"ACCOUNT": account}}},
        )
        assert updated.status_code == 200, updated.text
        session = await conversation(pg_engine, users[index])
        snapshot, results = await invoke(supervisor, pg_engine, users[index], session)
        assert len(results) == 1 and account in results[0]
        assert snapshot.server_routes[0].raw_name == "read_" + account
        binding = await supervisor.connections.resolve(
            UUID(created.json()["id"]), users[index].id, session
        )
        homes.append(Path(binding.config.env["HOME"].get_secret_value()))
        assert (homes[-1] / "credential-cache").read_text() == account
    assert homes[0] != homes[1]
    assert (await clients[0].get(path)).json()["catalog"] is None
    cleared = await clients[1].put(
        path + "/credentials", json={"revision": 1, "secrets": {"action": "clear"}}
    )
    assert cleared.status_code == 200, cleared.text
    assert not homes[0].exists()
    assert (homes[1] / "credential-cache").read_text() == "B"


@pytest.mark.asyncio
async def test_late_401_cannot_delete_a_rotated_server_token(
    connections_app, private_endpoint, pg_engine
):
    import httpx2

    from openctopus_server.mcp.connections import GrantAuth
    from openctopus_server.mcp.oauth import LoginRequiredError

    _, supervisor, users, clients = connections_app
    connection, body = await install(clients[0], private_endpoint)
    _, url = await begin_login(clients[1], connection)
    await finish_login(clients[1], connection, url, "A")
    await clients[0].put(
        "/api/mcp/connections/" + connection["id"], json={**body, "revision": 1, "enabled": True}
    )
    session = await conversation(pg_engine, users[1])
    binding = await supervisor.connections.resolve(UUID(connection["id"]), users[1].id, session)
    flow = GrantAuth(supervisor.connections, binding).async_auth_flow(
        httpx2.Request("POST", private_endpoint.base + "/mcp")
    )
    outgoing = await anext(flow)
    async with AsyncSession(pg_engine) as db:
        row = await db.get(McpConnection, UUID(connection["id"]))
        grant = await store.get_grant(db, row, users[1].id)
        data = store.grant_data(row, grant)
        data["tokens"]["access_token"] = "rotated-while-request-in-flight"
        store.set_grant_data(row, grant, data)
        await db.commit()
    with pytest.raises(LoginRequiredError):
        await flow.asend(httpx2.Response(401, request=outgoing))
    async with AsyncSession(pg_engine) as db:
        row = await db.get(McpConnection, UUID(connection["id"]))
        grant = await store.get_grant(db, row, users[1].id)
        assert grant.revision == binding.grant_revision
        assert (
            store.grant_data(row, grant)["tokens"]["access_token"]
            == "rotated-while-request-in-flight"
        )


@pytest.mark.asyncio
async def test_create_static_connection_accepts_one_step_inline_credentials(
    connections_app, pg_engine
):
    _, _, users, clients = connections_app
    _, a, _ = clients
    body = {
        "personal_server": True,
        "enabled": False,
        "config": {
            "name": "inline_static",
            "transport": "streamable_http",
            "url": "https://mcp.example.com/mcp",
        },
        "auth": {
            "method": "static",
            "ownership": "personal",
            "credential_keys": ["Authorization", "X-Api-Version"],
        },
        "credential_values": {
            "Authorization": "Bearer inline-secret",
            "X-Api-Version": "2026-01-01",
        },
    }
    response = await a.post("/api/mcp/connections", json=body)
    assert response.status_code == 201, response.text
    async with AsyncSession(pg_engine) as db:
        row = await db.get(McpConnection, UUID(response.json()["id"]))
        assert row is not None
        grant = await store.get_grant(db, row, users[1].id)
        assert grant is not None and grant.encrypted
        assert b"inline-secret" not in grant.encrypted
        assert store.grant_data(row, grant) == {
            "static": {"Authorization": "Bearer inline-secret", "X-Api-Version": "2026-01-01"}
        }


@pytest.mark.asyncio
async def test_inline_credentials_require_static_auth_and_matching_keys(connections_app):
    _, _, _, clients = connections_app
    _, a, _ = clients
    non_static = await a.post(
        "/api/mcp/connections",
        json={
            "personal_server": True,
            "config": {
                "name": "inline_bad",
                "transport": "streamable_http",
                "url": "https://mcp.example.com/mcp",
            },
            "auth": {"method": "none", "ownership": "personal"},
            "credential_values": {"Authorization": "Bearer inline-secret"},
        },
    )
    assert non_static.status_code == 422, non_static.text

    mismatched = await a.post(
        "/api/mcp/connections",
        json={
            "personal_server": True,
            "config": {"name": "inline_stdio", "transport": "stdio", "command": "echo"},
            "auth": {"method": "static", "ownership": "personal", "credential_keys": ["API_KEY"]},
            "credential_values": {"OTHER_KEY": "value"},
        },
    )
    assert mismatched.status_code == 422, mismatched.text
