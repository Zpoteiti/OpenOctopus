from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx2
import pytest
from test_gui_credentials import RecordingBackend

from openoctopus_client.core_channel import BrowserReplyMessage, BrowserRequestMessage
from openoctopus_client.credentials import CredentialStore
from openoctopus_client.mcp.connections import DeviceConnectionManager
from openoctopus_client.mcp.models import McpConnectionOptions
from openoctopus_client.mcp.supervisor import McpSupervisor
from openoctopus_client.protocol import McpConnectionAction, McpConnectionResult, new_uuid7


class OAuthEndpoint:
    """Real HTTP transport, code exchange and rotating refresh, without extra test deps."""

    def __init__(self) -> None:
        self.base = ""
        self.codes: dict[str, dict[str, str]] = {}
        self.tokens: dict[str, str] = {}
        self.refresh: dict[str, str] = {}
        self.refreshes = 0
        self.requests: list[str] = []
        self.revoked: list[str] = []

    async def request(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(10):
                lines = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
                method, target, _ = lines[0].split(" ")
                headers = dict(line.lower().split(": ", 1) for line in lines[1:] if line)
                body = await reader.readexactly(int(headers.get("content-length", "0")))
                status, response, extra = self.respond(method, target, headers, body)
                payload = json.dumps(response).encode()
                writer.write(
                    (
                        f"HTTP/1.1 {status} Test\r\nContent-Type: application/json\r\n"
                        f"Content-Length: {len(payload)}\r\nConnection: close\r\n{extra}\r\n"
                    ).encode()
                    + payload
                )
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    def respond(
        self, method: str, target: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, Any, str]:
        path = urlsplit(target).path
        if path.startswith("/.well-known/oauth-protected-resource"):
            return 200, {"resource": self.base + "/mcp", "authorization_servers": [self.base]}, ""
        if path == "/.well-known/oauth-authorization-server":
            return (
                200,
                {
                    "issuer": self.base,
                    "authorization_endpoint": self.base + "/authorize",
                    "token_endpoint": self.base + "/token",
                    "registration_endpoint": self.base + "/register",
                    "revocation_endpoint": self.base + "/revoke",
                    "response_types_supported": ["code"],
                    "grant_types_supported": ["authorization_code", "refresh_token"],
                    "code_challenge_methods_supported": ["S256"],
                },
                "",
            )
        if path == "/register":
            return 201, {**json.loads(body), "client_id": "public-app", "issuer": self.base}, ""
        if path == "/authorize":
            params = {k: v[0] for k, v in parse_qs(urlsplit(target).query).items()}
            code = str(new_uuid7())
            self.codes[code] = params
            return (
                302,
                {},
                "Location: "
                + params["redirect_uri"]
                + "?"
                + urlencode({"code": code, "state": params["state"], "iss": self.base})
                + "\r\n",
            )
        if path == "/token":
            values = {k: v[0] for k, v in parse_qs(body.decode()).items()}
            if values["grant_type"] == "refresh_token":
                account = self.refresh.pop(values["refresh_token"], None)
                if not account:
                    return 400, {"error": "invalid_grant"}, ""
                self.refreshes += 1
            else:
                params = self.codes.pop(values["code"])
                assert (
                    base64.urlsafe_b64encode(
                        hashlib.sha256(values["code_verifier"].encode()).digest()
                    )
                    .rstrip(b"=")
                    .decode()
                    == params["code_challenge"]
                )
                assert values["redirect_uri"] == params["redirect_uri"]
                account = params["account"]
            token, refresh = "token-" + str(new_uuid7()), "refresh-" + str(new_uuid7())
            self.tokens[token], self.refresh[refresh] = account, account
            return (
                200,
                {
                    "access_token": token,
                    "refresh_token": refresh,
                    "token_type": "Bearer",
                    "expires_in": 3600,
                },
                "",
            )
        if path == "/revoke":
            values = {k: v[0] for k, v in parse_qs(body.decode()).items()}
            assert values["client_id"] == "public-app"
            self.revoked.append(values["token"])
            self.refresh.pop(values["token"], None)
            return 200, {}, ""
        if method != "POST":
            return 405, {}, ""
        authenticated = self.tokens.get(headers.get("authorization", "").removeprefix("bearer "))
        if not authenticated:
            return (
                401,
                {},
                f'WWW-Authenticate: Bearer resource_metadata="{self.base}'
                '/.well-known/oauth-protected-resource/mcp"\r\n',
            )
        request = json.loads(body)
        self.requests.append(authenticated)
        if "id" not in request:
            return 202, {}, ""
        method = request["method"]
        if method == "server/discover":
            return (
                200,
                {
                    "jsonrpc": "2.0",
                    "id": request["id"],
                    "error": {"code": -32601, "message": "legacy fixture"},
                },
                "",
            )
        result = {
            "initialize": {
                "protocolVersion": "2025-11-25",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "private", "version": "1"},
            },
            "tools/list": {
                "tools": [
                    {
                        "name": "read_" + authenticated,
                        "inputSchema": {"type": "object", "properties": {}},
                    }
                ]
            },
            "tools/call": {
                "content": [{"type": "text", "text": authenticated + " private messages"}]
            },
        }[method]
        return 200, {"jsonrpc": "2.0", "id": request["id"], "result": result}, ""


@asynccontextmanager
async def endpoint() -> AsyncIterator[OAuthEndpoint]:
    fixture = OAuthEndpoint()
    async with await asyncio.start_server(fixture.request, "127.0.0.1", 0) as server:
        fixture.base = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        yield fixture


def option(base: str) -> McpConnectionOptions:
    return McpConnectionOptions.model_validate_json(
        json.dumps(
            {
                "connection_id": str(new_uuid7()),
                "device_id": str(new_uuid7()),
                "owner_id": str(new_uuid7()),
                "revision": 1,
                "grant_revision": 2,
                "enabled": True,
                "auth_method": "oauth",
                "config": {
                    "name": "slack",
                    "transport": "streamable_http",
                    "url": base + "/mcp",
                    "enabled_capabilities": [],
                },
            }
        )
    )


async def sign_in(
    manager: DeviceConnectionManager, choice: McpConnectionOptions, account: str
) -> McpConnectionResult:
    requests: asyncio.Queue[BrowserRequestMessage] = asyncio.Queue()
    manager.browser_sink = requests.put_nowait
    results: list[McpConnectionResult] = []
    frame = McpConnectionAction(
        id=new_uuid7(),
        connection_id=choice.connection_id,
        revision=choice.revision,
        grant_revision=choice.grant_revision,
        action="authorize",
    )
    task = manager.action(frame, results.append)
    async with asyncio.timeout(8):
        event = await requests.get()
        manager.accept_browser(
            BrowserReplyMessage(
                generation=0,
                attempt_id=event.attempt_id,
                connection_id=event.connection_id,
                revision=event.revision,
                accepted=True,
            )
        )
        async with httpx2.AsyncClient(trust_env=False) as browser:
            response = await browser.get(event.url + "&account=" + account)
            callback = response.headers["location"]
            wrong = await browser.get(callback.replace("state=", "state=invalid"))
            assert wrong.status_code == 400
            assert (await browser.get(callback)).status_code == 200
            assert (await browser.get(callback)).status_code == 400
        await task
    assert len(results) == 1 and results[0].status == "authorized", results
    return results[0]


@pytest.mark.asyncio
async def test_local_oauth_pkce_refresh_restart_and_owner_rotation() -> None:
    backend = RecordingBackend()
    credentials = CredentialStore(backend=backend)
    async with endpoint() as fixture:
        choice = option(fixture.base)
        manager = DeviceConnectionManager("https://oo.example", credentials=credentials)
        manager.supervisor = McpSupervisor(runtime_factory=manager.runtime)
        await manager.reconcile([choice])
        result = await sign_in(manager, choice, "A")
        assert result.catalog and result.catalog.tools[0].raw_name == "read_A"
        wire = result.model_dump_json()
        assert "access_token" not in wire and "refresh_token" not in wire
        data = await manager.load(choice)
        assert data["tokens"]["access_token"] not in wire
        data["expires_at"] = 1
        await manager.save(choice, data)
        await manager.shutdown()
        await manager.supervisor.shutdown()
        restarted = DeviceConnectionManager("https://oo.example", credentials=credentials)
        restarted.supervisor = McpSupervisor(runtime_factory=restarted.runtime)
        await restarted.reconcile([choice])
        sources = await asyncio.gather(
            *(restarted.supervisor.probe(restarted.runtime(choice.config)) for _ in range(2))
        )
        assert all(source.tools[0].raw_name == "read_A" for source in sources)
        assert fixture.refreshes == 1
        before = len(fixture.requests)
        rotated = choice.model_copy(
            update={"owner_id": new_uuid7(), "grant_revision": 3, "clear_pending": True}
        )
        cleared = await restarted.reconcile([rotated])
        assert cleared[0].status == "cleared"
        assert cleared[0].provider_revocation == "revoked"
        assert len(fixture.revoked) == 1
        assert credentials.load(restarted.key(choice)) is None
        assert not await restarted.load(rotated)
        with pytest.raises(Exception):
            await restarted.supervisor.probe(restarted.runtime(rotated.config))
        assert len(fixture.requests) == before
        await sign_in(restarted, rotated, "B")
        assert (await restarted.load(rotated))["tokens"]["access_token"] != data["tokens"][
            "access_token"
        ]
        invalid = await restarted.load(rotated)
        invalid["expires_at"] = 1
        fixture.refresh.clear()
        await restarted.save(rotated, invalid)
        events: list[McpConnectionResult] = []
        restarted.result_sink = events.append
        with pytest.raises(Exception):
            await restarted.supervisor.probe(restarted.runtime(rotated.config))
        assert events and events[-1].status == "login_required"
        assert events[-1].connection_id == rotated.connection_id
        assert not await restarted.load(rotated)
        await restarted.shutdown()
        await restarted.supervisor.shutdown()


@pytest.mark.asyncio
async def test_cancellation_and_locked_keyring_fail_before_credentials_are_saved() -> None:
    backend = RecordingBackend()
    manager = DeviceConnectionManager(
        "https://oo.example", credentials=CredentialStore(backend=backend)
    )
    manager.supervisor = McpSupervisor(runtime_factory=manager.runtime)
    async with endpoint() as fixture:
        choice = option(fixture.base)
        await manager.reconcile([choice])
        requests: asyncio.Queue[BrowserRequestMessage] = asyncio.Queue()
        manager.browser_sink = requests.put_nowait
        results: list[McpConnectionResult] = []
        action = McpConnectionAction(
            id=new_uuid7(),
            connection_id=choice.connection_id,
            revision=1,
            grant_revision=2,
            action="authorize",
        )
        task = manager.action(action, results.append)
        async with asyncio.timeout(8):
            event = await requests.get()
            await manager.action(action.model_copy(update={"action": "cancel"}), results.append)
            await task
        manager.accept_browser(
            BrowserReplyMessage(
                generation=0,
                attempt_id=event.attempt_id,
                connection_id=event.connection_id,
                revision=1,
                accepted=True,
            )
        )
        assert not await manager.load(choice)
        assert not fixture.tokens
        backend.fail_get = True
        await manager.action(action, results.append)
        assert requests.empty()
        assert results[-1].status == "failed"
    await manager.shutdown()
    await manager.supervisor.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_stdio_url_elicitation_is_private_bounded_and_does_not_accept_forms(
    legacy: bool,
) -> None:
    import sys
    from pathlib import Path

    from openoctopus_client.mcp.models import PersistedMcpCatalogEntry, PersistedMcpServerCatalog

    fixture = Path(__file__).resolve().parents[2] / "tests/fixtures/mcp_url_elicitation.py"
    choice = option("https://unused.example")
    choice = McpConnectionOptions.model_validate_json(
        json.dumps(
            {
                **choice.storage_dict(),
                "auth_method": "none",
                "config": {
                    "name": "browser",
                    "transport": "stdio",
                    "command": sys.executable,
                    "args": [str(fixture), *(["--legacy"] if legacy else [])],
                    "enabled_capabilities": [],
                },
            }
        )
    )
    requests: asyncio.Queue[BrowserRequestMessage] = asyncio.Queue()
    manager = DeviceConnectionManager(
        "https://oo.example",
        credentials=CredentialStore(backend=RecordingBackend()),
        browser_sink=requests.put_nowait,
    )
    manager.supervisor = McpSupervisor(runtime_factory=manager.runtime)
    await manager.reconcile([choice])
    runtime = manager.runtime(choice.config)
    # A short ordinary timeout must pause while the person considers the request.
    runtime._invocation_timeout = 0.1
    try:
        source = await runtime.start()
        entry_id = new_uuid7()
        runtime.bind_persisted(
            PersistedMcpServerCatalog(
                name="browser",
                entries=[
                    PersistedMcpCatalogEntry(
                        entry_id=entry_id,
                        server="browser",
                        surface="tool",
                        raw_name="login",
                        invocation_identity="login",
                        final_name="mcp_browser_login",
                        provider_description="Login",
                        input_schema=source.tools[0].input_schema,
                        output_schema=None,
                        enabled=True,
                    )
                ],
            )
        )
        runtime.mark_ready(runtime.generation)
        task = asyncio.create_task(
            runtime.invoke(
                entry_id,
                {},
                runtime_generation=runtime.generation,
                request_id=new_uuid7(),
                max_result_bytes=4096,
            )
        )
        async with asyncio.timeout(5):
            event = await requests.get()
            await asyncio.sleep(0.2)
            assert not task.done()
            manager.accept_browser(
                BrowserReplyMessage(
                    generation=0,
                    attempt_id=event.attempt_id,
                    connection_id=event.connection_id,
                    revision=event.revision,
                    accepted=True,
                )
            )
            result = await task
        assert not result.is_error and "accept" in str(result)
        assert "should-stay-private" not in str(result)
        result = await runtime.invoke(
            entry_id,
            {"mode": "form"},
            runtime_generation=runtime.generation,
            request_id=new_uuid7(),
            max_result_bytes=4096,
        )
        assert "decline" in str(result) and requests.empty()
    finally:
        await runtime.close()
        await manager.shutdown()
        await manager.supervisor.shutdown()
        await manager.reconcile([])


@pytest.mark.asyncio
async def test_late_401_keeps_rotated_device_token() -> None:
    from openoctopus_client.mcp.connections import _LocalAuth
    from openoctopus_client.mcp.oauth import LoginRequiredError

    async with endpoint() as fixture:
        choice = option(fixture.base)
        manager = DeviceConnectionManager(
            "https://oo.example", credentials=CredentialStore(backend=RecordingBackend())
        )
        manager.supervisor = McpSupervisor(runtime_factory=manager.runtime)
        await manager.reconcile([choice])
        await sign_in(manager, choice, "A")
        flow = _LocalAuth(manager, choice).async_auth_flow(
            httpx2.Request("POST", fixture.base + "/mcp")
        )
        outgoing = await anext(flow)
        data = await manager.load(choice)
        data["tokens"]["access_token"] = "new-token"
        await manager.save(choice, data)
        events: list[McpConnectionResult] = []
        manager.result_sink = events.append
        with pytest.raises(LoginRequiredError):
            await flow.asend(httpx2.Response(401, request=outgoing))
        assert (await manager.load(choice))["tokens"]["access_token"] == "new-token"
        assert events == []
        await manager.shutdown()
        await manager.supervisor.shutdown()


@pytest.mark.asyncio
async def test_headless_reconcile_without_keyring_clears_only_non_oauth(
    tmp_path: Any, monkeypatch: Any
) -> None:
    from openoctopus_client.credentials import CredentialUnavailableError

    class UnavailableBackend:
        def get_password(self, service: str, username: str) -> str | None:
            raise CredentialUnavailableError("no secret service")

        def set_password(self, service: str, username: str, password: str) -> None:
            raise CredentialUnavailableError("no secret service")

        def delete_password(self, service: str, username: str) -> None:
            raise CredentialUnavailableError("no secret service")

    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    manager = DeviceConnectionManager(
        "https://oo.example",
        credentials=CredentialStore(backend=UnavailableBackend()),
        browser_sink=None,
    )
    manager.supervisor = McpSupervisor(runtime_factory=manager.runtime)

    stdio_opt = McpConnectionOptions.model_validate_json(
        json.dumps(
            {
                "connection_id": str(new_uuid7()),
                "device_id": str(new_uuid7()),
                "owner_id": str(new_uuid7()),
                "revision": 1,
                "grant_revision": 1,
                "enabled": True,
                "auth_method": "none",
                "config": {
                    "name": "local_fs",
                    "transport": "stdio",
                    "command": "echo",
                    "args": ["ok"],
                    "enabled_capabilities": [],
                },
            }
        )
    )
    oauth_opt = option("https://mcp.example").model_copy(
        update={"clear_pending": True, "grant_revision": 2}
    )

    await manager.reconcile([stdio_opt])
    cache_dir = manager._cache_home(manager.key(stdio_opt))
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "marker").write_text("x", encoding="utf-8")

    stdio_clearing = stdio_opt.model_copy(update={"clear_pending": True, "grant_revision": 2})
    results = await manager.reconcile([stdio_clearing, oauth_opt])
    assert len(results) == 1
    assert results[0].connection_id == stdio_clearing.connection_id
    assert results[0].status == "cleared"
    assert results[0].provider_revocation == "not_supported"
    assert not cache_dir.exists()

    actions: list[McpConnectionResult] = []
    task = manager.action(
        McpConnectionAction(
            id=new_uuid7(),
            connection_id=oauth_opt.connection_id,
            revision=oauth_opt.revision,
            grant_revision=oauth_opt.grant_revision,
            action="authorize",
        ),
        actions.append,
    )
    await task
    assert len(actions) == 1
    assert actions[0].status == "failed"

    await manager.shutdown()
    await manager.supervisor.shutdown()
