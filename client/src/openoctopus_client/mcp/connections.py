from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import shutil
from collections.abc import AsyncGenerator, Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx2
from mcp import types
from mcp.client.auth.exceptions import OAuthFlowError, OAuthTokenError
from mcp.client.auth.oauth2 import OAuthContext
from mcp.shared._httpx_utils import create_mcp_http_client
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientMetadata

from openoctopus_client.core_channel import BrowserReplyMessage, BrowserRequestMessage
from openoctopus_client.credentials import CredentialStore, install_platform_backend
from openoctopus_client.mcp.interaction import InteractionBudget
from openoctopus_client.mcp.models import (
    McpConnectionOptions,
    McpServerConfig,
    StdioMcpServerConfig,
    parse_mcp_server_configs,
)
from openoctopus_client.mcp.oauth import (
    BoundOAuth,
    LoginRequiredError,
    OAuthState,
    validate_oauth_url,
)
from openoctopus_client.mcp.runtime import (
    McpServerRuntime,
    RuntimeClientFactory,
    build_runtime_client,
)
from openoctopus_client.protocol import McpConnectionAction, McpConnectionResult, new_uuid7

if TYPE_CHECKING:
    from openoctopus_client.mcp.supervisor import McpSupervisor


class _StoredState(OAuthState):
    def __init__(
        self, manager: DeviceConnectionManager, option: McpConnectionOptions, data: dict[str, Any]
    ) -> None:
        super().__init__(data)
        self.manager, self.option = manager, option

    async def set_tokens(self, tokens: Any) -> None:
        await super().set_tokens(tokens)
        if self.scope_changed:
            await self.manager.clear(self.option)
            raise LoginRequiredError
        await self.manager.save(self.option, self.data)


class _LocalAuth(httpx2.Auth):
    requires_response_body = True

    def __init__(self, manager: DeviceConnectionManager, option: McpConnectionOptions) -> None:
        self.manager, self.option = manager, option

    async def async_auth_flow(
        self, request: httpx2.Request
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        async with self.manager.locks.setdefault(self.option.connection_id, asyncio.Lock()):
            data = await self.manager.load(self.option)
            if not data.get("tokens"):
                raise LoginRequiredError
            if isinstance(self.option.config, StdioMcpServerConfig):
                raise LoginRequiredError
            # No browser interaction is allowed on ordinary background requests.
            provider = BoundOAuth(
                self.option.config.url,
                self.option,
                _StoredState(self.manager, self.option, data),
                data["callback_url"],
            )
            flow = provider.async_auth_flow(request)
            try:
                outgoing = await anext(flow)
                while outgoing is not request:
                    if not self.manager.current(self.option):
                        raise LoginRequiredError
                    response = yield outgoing
                    outgoing = await flow.asend(response)
                if not provider.context.is_token_valid():
                    raise LoginRequiredError
            except (LoginRequiredError, OAuthFlowError, OAuthTokenError):
                await self.manager.clear(self.option)
                self.manager.login_required(self.option)
                raise
            finally:
                await flow.aclose()
        # Refresh is serialized; an MCP call or browser interaction never owns
        # the credential lock. A 401 needs explicit login, not a replayed tool.
        if not self.manager.current(self.option):
            raise LoginRequiredError
        response = yield request
        if response.status_code == 401:
            async with self.manager.locks[self.option.connection_id]:
                latest = await self.manager.load(self.option)
                token = (latest.get("tokens") or {}).get("access_token")
                if request.headers.get("authorization") == f"Bearer {token}":
                    await self.manager.clear(self.option)
                    self.manager.login_required(self.option)
            raise LoginRequiredError


class DeviceConnectionManager:
    def __init__(
        self,
        server_url: str,
        *,
        credentials: CredentialStore | None = None,
        browser_sink: Callable[[BrowserRequestMessage], None] | None = None,
    ) -> None:
        self.server_url = server_url
        self.credentials = credentials
        self.browser_sink = browser_sink
        self.options: dict[UUID, McpConnectionOptions] = {}
        self.locks: dict[UUID, asyncio.Lock] = {}
        self.tasks: dict[UUID, asyncio.Task[None]] = {}
        self.browser_waiters: dict[str, tuple[BrowserRequestMessage, asyncio.Future[bool]]] = {}
        self._manifest: dict[str, str] | None = None
        self._index_key = "mcp-index-" + hashlib.sha256(server_url.encode()).hexdigest()
        self.supervisor: McpSupervisor | None = None
        self.result_sink: Callable[[McpConnectionResult], None] | None = None

    def login_required(self, option: McpConnectionOptions) -> None:
        if self.current(option) and self.result_sink:
            self.result_sink(
                McpConnectionResult(
                    id=new_uuid7(),
                    connection_id=option.connection_id,
                    revision=option.revision,
                    grant_revision=option.grant_revision,
                    status="login_required",
                )
            )

    async def _revoke(self, data: dict[str, Any]) -> Literal["revoked", "failed", "not_supported"]:
        endpoint = (data.get("oauth_metadata") or {}).get("revocation_endpoint")
        token = (data.get("tokens") or {}).get("refresh_token") or (data.get("tokens") or {}).get(
            "access_token"
        )
        if not endpoint or not token:
            return "not_supported"
        try:
            validate_oauth_url(endpoint)
            state = OAuthState(data)
            info = await state.get_client_info()
            if info is None:
                return "failed"
            context = OAuthContext(
                server_url=endpoint,
                client_metadata=OAuthClientMetadata.model_validate(info.model_dump()),
                storage=state,
                redirect_handler=None,
                callback_handler=None,
                client_info=info,
            )
            payload, headers = context.prepare_token_auth(
                {"token": token, "client_id": info.client_id}
            )
            async with asyncio.timeout(10), create_mcp_http_client() as client:
                response = await client.post(endpoint, data=payload, headers=headers)
            return "revoked" if response.is_success else "failed"
        except Exception:
            return "failed"

    def _store(self) -> CredentialStore:
        if self.credentials is None:
            install_platform_backend()
            self.credentials = CredentialStore()
        return self.credentials

    def key(self, option: McpConnectionOptions) -> str:
        config = option.config.storage_dict()
        for field in ("name", "enabled_capabilities"):
            config.pop(field, None)
        target = {
            "server": self.server_url,
            "device": str(option.device_id),
            "owner": str(option.owner_id),
            "connection": str(option.connection_id),
            "grant": option.grant_revision,
            "config": config,
            "issuer": option.issuer,
            "client_id": option.client_id,
            "scopes": option.scopes,
        }
        return (
            "mcp-grant-" + hashlib.sha256(json.dumps(target, sort_keys=True).encode()).hexdigest()
        )

    @staticmethod
    def _cache_home(account: str) -> Path:
        return Path.home() / ".openoctopus" / "mcp" / account

    def current(self, option: McpConnectionOptions) -> bool:
        current = self.options.get(option.connection_id)
        return (
            current is not None
            and current.revision == option.revision
            and self.key(current) == self.key(option)
        )

    async def reconcile(self, options: list[McpConnectionOptions]) -> list[McpConnectionResult]:
        incoming = {option.connection_id: option for option in options}
        for connection_id, task in list(self.tasks.items()):
            previous = self.options.get(connection_id)
            if previous != incoming.get(connection_id):
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        if self.supervisor:
            changed = {
                previous.config.name
                for key, previous in self.options.items()
                if previous != incoming.get(key)
            }
            if changed:
                await self.supervisor.invalidate_connections(changed)
        previous_options = self.options
        self.options = incoming
        revoked: dict[str, dict[str, Any]] = {}
        try:
            if self._manifest is None:
                raw = await asyncio.to_thread(self._store().load, self._index_key)
                self._manifest = json.loads(raw) if raw else {}
            desired = {str(option.connection_id): self.key(option) for option in options}
            for stored_id, account in self._manifest.items():
                if desired.get(stored_id) != account:
                    raw = await asyncio.to_thread(self._store().load, account)
                    await asyncio.to_thread(shutil.rmtree, self._cache_home(account), True)
                    if self._cache_home(account).exists() or self._cache_home(account).is_symlink():
                        raise LoginRequiredError
                    if raw:
                        revoked[stored_id] = json.loads(raw)
                    removed = await asyncio.to_thread(self._store().delete, account)
                    if (
                        not removed
                        and await asyncio.to_thread(self._store().load, account) is not None
                    ):
                        raise LoginRequiredError
            self._manifest = desired
            await asyncio.to_thread(self._store().save, self._index_key, json.dumps(desired))
        except Exception:
            for previous in previous_options.values():
                if previous.auth_method == "oauth":
                    continue
                current = incoming.get(previous.connection_id)
                if current is None or self.key(current) != self.key(previous):
                    await asyncio.to_thread(
                        shutil.rmtree, self._cache_home(self.key(previous)), True
                    )
            return [
                McpConnectionResult(
                    id=new_uuid7(),
                    connection_id=option.connection_id,
                    revision=option.revision,
                    grant_revision=option.grant_revision,
                    status="cleared",
                    provider_revocation="not_supported",
                )
                for option in options
                if option.clear_pending and option.auth_method != "oauth"
            ]
        # All local credentials are gone before contacting any provider. Keep
        # the offline clear acknowledgement bounded even with multiple grants.
        outcomes = dict(
            zip(
                revoked,
                await asyncio.gather(*(self._revoke(data) for data in revoked.values())),
                strict=True,
            )
        )
        return [
            McpConnectionResult(
                id=new_uuid7(),
                connection_id=option.connection_id,
                revision=option.revision,
                grant_revision=option.grant_revision,
                status="cleared",
                provider_revocation=outcomes.get(
                    str(option.connection_id),
                    "failed" if option.auth_method == "oauth" else "not_supported",
                ),
            )
            for option in options
            if option.clear_pending
        ]

    async def load(self, option: McpConnectionOptions) -> dict[str, Any]:
        if not self.current(option):
            raise LoginRequiredError
        raw = await asyncio.to_thread(self._store().load, self.key(option))
        return cast(dict[str, Any], json.loads(raw)) if raw else {}

    async def clear(self, option: McpConnectionOptions) -> None:
        await asyncio.to_thread(self._store().delete, self.key(option))

    async def save(self, option: McpConnectionOptions, value: dict[str, Any]) -> None:
        if not self.current(option):
            raise LoginRequiredError
        await asyncio.to_thread(self._store().save, self.key(option), json.dumps(value))
        if not self.current(option):
            await asyncio.to_thread(self._store().delete, self.key(option))
            raise LoginRequiredError

    def runtime(
        self, config: McpServerConfig, *, interactive_start: bool = False
    ) -> McpServerRuntime:
        option = next(
            (item for item in self.options.values() if item.config.name == config.name), None
        )
        auth = _LocalAuth(self, option) if option and option.auth_method == "oauth" else None
        if option and isinstance(config, StdioMcpServerConfig):
            home = self._cache_home(self.key(option))
            home.mkdir(parents=True, exist_ok=True, mode=0o700)
            raw = config.storage_dict()
            raw["cwd"] = config.cwd or str(home)
            raw["env"].update(
                {
                    "HOME": str(home),
                    "USERPROFILE": str(home),
                    "XDG_CONFIG_HOME": str(home / "config"),
                    "XDG_DATA_HOME": str(home / "data"),
                    "XDG_CACHE_HOME": str(home / "cache"),
                    "APPDATA": str(home / "config"),
                    "LOCALAPPDATA": str(home / "data"),
                }
            )
            config = parse_mcp_server_configs([raw])[0]
        budget = InteractionBudget()

        async def elicit(_message: str, _response_type: Any, params: Any, _context: Any) -> Any:
            if not option or not isinstance(params, types.ElicitRequestURLParams):
                return types.ElicitResult(action="decline")
            try:
                async with budget.wait_for_user():
                    await self.open_browser(option, new_uuid7(), params.url)
                return types.ElicitResult(action="accept")
            except asyncio.CancelledError:
                raise
            except Exception:
                return types.ElicitResult(action="cancel")

        return McpServerRuntime(
            config,
            interaction_budget=budget,
            interactive_start=interactive_start,
            client_factory=cast(
                RuntimeClientFactory,
                partial(
                    build_runtime_client,
                    auth=auth,
                    elicitation_handler=elicit if option and self.browser_sink else None,
                ),
            ),
        )

    def accept_browser(self, reply: BrowserReplyMessage) -> None:
        pending = self.browser_waiters.get(reply.attempt_id)
        if pending:
            request, future = pending
            if (
                request.connection_id == reply.connection_id
                and request.revision == reply.revision
                and not future.done()
            ):
                future.set_result(reply.accepted)

    async def open_browser(self, option: McpConnectionOptions, attempt_id: UUID, url: str) -> None:
        validate_oauth_url(url)
        if not self.browser_sink or not self.current(option):
            raise LoginRequiredError
        event = BrowserRequestMessage(
            generation=0,
            attempt_id=str(attempt_id),
            connection_id=str(option.connection_id),
            revision=option.revision,
            name=option.config.name,
            url=url,
        )
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self.browser_waiters[event.attempt_id] = (event, future)
        try:
            self.browser_sink(event)
            if not await future or not self.current(option):
                raise LoginRequiredError
        finally:
            self.browser_waiters.pop(event.attempt_id, None)

    def action(
        self, frame: McpConnectionAction, send: Callable[[McpConnectionResult], None]
    ) -> asyncio.Task[None]:
        old = self.tasks.get(frame.connection_id)
        if old:
            old.cancel()

        async def execute() -> None:
            if old:
                await asyncio.gather(old, return_exceptions=True)
            option = self.options.get(frame.connection_id)
            result = McpConnectionResult(
                id=frame.id,
                connection_id=frame.connection_id,
                revision=frame.revision,
                grant_revision=frame.grant_revision,
                status="failed",
            )
            if (
                option is None
                or option.revision != frame.revision
                or option.grant_revision != frame.grant_revision
            ):
                send(result)
                return
            if frame.action == "cancel":
                send(result.model_copy(update={"status": "cancelled"}))
                return
            successful = False
            assert self.supervisor is not None
            try:
                async with asyncio.timeout(600):
                    if frame.action == "authorize":
                        source = await self._authorize(option, frame.id)
                    else:
                        source = await self.supervisor.probe(
                            self.runtime(option.config, interactive_start=True)
                        )
                if self.current(option):
                    successful = True
                    send(
                        result.model_copy(
                            update={
                                "status": "authorized"
                                if frame.action == "authorize"
                                else "checked",
                                "catalog": source,
                            }
                        )
                    )
            except asyncio.CancelledError:
                return
            except Exception:
                if self.current(option):
                    send(result)
            finally:
                if frame.action == "authorize" and not successful:
                    try:
                        await self.clear(option)
                    except Exception:
                        pass
                if self.tasks.get(frame.connection_id) is asyncio.current_task():
                    self.tasks.pop(frame.connection_id, None)

        task = asyncio.create_task(execute())
        self.tasks[frame.connection_id] = task

        def retired(done: asyncio.Task[None]) -> None:
            if self.tasks.get(frame.connection_id) is done:
                self.tasks.pop(frame.connection_id, None)

        task.add_done_callback(retired)
        return task

    async def _authorize(self, option: McpConnectionOptions, attempt_id: UUID) -> Any:
        if option.auth_method != "oauth" or isinstance(option.config, StdioMcpServerConfig):
            raise LoginRequiredError
        await self.load(option)  # Check the system store before opening a browser.
        callback: asyncio.Future[AuthorizationCodeResult] = (
            asyncio.get_running_loop().create_future()
        )
        expected_state = ""

        async def receive(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                async with asyncio.timeout(5):
                    line = await reader.readline()
                    parts = line.decode("ascii").split(" ")
                    target = urlsplit(parts[1]) if len(parts) == 3 and parts[0] == "GET" else None
                    params = parse_qs(target.query) if target else {}
                    state = params.get("state", [""])[0]
                    if (
                        target
                        and target.path == "/callback"
                        and expected_state
                        and secrets.compare_digest(state, expected_state)
                        and not callback.done()
                        and self.current(option)
                    ):
                        callback.set_result(
                            AuthorizationCodeResult(
                                code=params.get("code", [""])[0],
                                state=state,
                                iss=params.get("iss", [None])[0],
                            )
                        )
                        writer.write(
                            b"HTTP/1.1 200 OK\r\nContent-Length: 35\r\nConnection: close\r\n"
                            b"Cache-Control: no-store\r\n\r\nSign-in received. Close this window."
                        )
                    else:
                        writer.write(
                            b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n"
                            b"Connection: close\r\n\r\n"
                        )
                    await writer.drain()
            except Exception:
                pass
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(receive, "127.0.0.1", 0, limit=16384)
        port = server.sockets[0].getsockname()[1]
        callback_url = f"http://127.0.0.1:{port}/callback"

        async def redirect(url: str) -> None:
            nonlocal expected_state
            expected_state = parse_qs(urlsplit(url).query)["state"][0]
            await self.open_browser(option, attempt_id, url)

        async def complete() -> AuthorizationCodeResult:
            return await callback

        state = _StoredState(self, option, {"callback_url": callback_url})
        provider = BoundOAuth(
            option.config.url,
            option,
            state,
            callback_url,
            client_secret=option.client_secret.get_secret_value() if option.client_secret else None,
            redirect=redirect,
            callback=complete,
        )
        runtime = McpServerRuntime(
            option.config,
            client_factory=cast(RuntimeClientFactory, partial(build_runtime_client, auth=provider)),
            connect_timeout=600,
        )
        try:
            async with server:
                assert self.supervisor is not None
                return await self.supervisor.probe(runtime)
        finally:
            server.close()
            await server.wait_closed()

    async def shutdown(self) -> None:
        for task in self.tasks.values():
            task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)
        self.tasks.clear()
