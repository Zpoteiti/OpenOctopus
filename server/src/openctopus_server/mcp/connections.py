"""Connection grants are scoped to identities, never to a URL or display name."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import shutil
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx2
from mcp import types
from mcp.client.auth.exceptions import OAuthFlowError, OAuthTokenError
from mcp.shared.auth import AuthorizationCodeResult
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.config import get_settings
from openctopus_server.cpu_pool import run_cpu
from openctopus_server.db.models import McpAuthAttempt, McpConnection, McpGrant, Session, User
from openctopus_server.devices.mcp_models import SourceMcpServerCatalog
from openctopus_server.devices.protocol import new_uuid7
from openctopus_server.dto.mcp_connections import SecretChange
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import ConfigError
from openctopus_server.mcp.interaction import InteractionBudget
from openctopus_server.mcp.models import (
    ServerMcpServerConfig,
    ServerStdioMcpServerConfig,
    parse_server_mcp_configs,
)
from openctopus_server.mcp.net_guard import enforce_personal_remote_target
from openctopus_server.mcp.oauth import (
    BoundOAuth,
    LoginRequiredError,
    OAuthState,
    validate_oauth_url,
)
from openctopus_server.mcp.secrets import decrypt, encrypt
from openctopus_server.mcp.transport import build_runtime_client, create_mcp_http_client
from openctopus_server.services import acl
from openctopus_server.services import mcp_connections as store

if TYPE_CHECKING:
    from openctopus_server.mcp.runtime import RuntimeClientFactory
    from openctopus_server.mcp.supervisor import ServerMcpSupervisor


@dataclass(frozen=True)
class ConnectionBinding:
    connection_id: UUID
    connection_revision: int
    user_id: UUID
    subject: str
    grant_revision: int
    config: ServerMcpServerConfig
    # Personal Remote MCP connections must only reach public HTTPS endpoints.
    ssrf_guarded: bool = False


@dataclass
class PendingAuthorization:
    attempt_id: UUID
    user_id: UUID
    connection_id: UUID
    callback: asyncio.Future[AuthorizationCodeResult]
    task: asyncio.Task[None] | None = None


def _stdio_identity_home(connection_id: UUID, subject: str) -> Path:
    return (
        Path.home()
        / ".local/share/openoctopus/mcp"
        / str(connection_id)
        / hashlib.sha256(subject.encode()).hexdigest()
    )


def callback_url() -> str:
    origin = get_settings().mcp_oauth_callback_origin
    if not origin:
        raise ConfigError(
            ErrorCode.CONFIG_VALIDATION_FAILED,
            "Configure the MCP OAuth callback origin before signing in",
        )
    validate_oauth_url(origin)
    parsed = urlsplit(origin)
    if parsed.path not in {"", "/"} or parsed.query:
        raise ConfigError(
            ErrorCode.CONFIG_VALIDATION_FAILED,
            "MCP callback origin must contain only scheme, host and port",
        )
    return origin.rstrip("/") + "/api/mcp/oauth/callback"


_OAUTH_HTTP_TIMEOUT = httpx2.Timeout(15.0, connect=10.0)


class GrantAuth(httpx2.Auth):
    requires_response_body = True

    def __init__(
        self, manager: ConnectionManager, binding: ConnectionBinding, *, checking: bool = False
    ) -> None:
        self.manager, self.binding, self.checking = manager, binding, checking

    async def _load_snapshot(self) -> tuple[Any, dict[str, Any], str]:
        binding = self.binding
        async with AsyncSession(self.manager.engine, expire_on_commit=False) as db:
            row = await db.get(McpConnection, binding.connection_id)
            if (
                row is None
                or row.revision != binding.connection_revision
                or (not self.checking and not row.enabled)
            ):
                raise LoginRequiredError
            options = store.auth_config(row)
            if row.device_id is None and row.owner_user_id is not None:
                if row.owner_user_id != binding.user_id:
                    raise LoginRequiredError
            elif row.device_id is None and options.ownership == "personal":
                user = await db.get(User, binding.user_id)
                if user is None or store.subject_for(row, binding.user_id) != binding.subject:
                    raise LoginRequiredError
            elif binding.subject != "shared":
                raise LoginRequiredError
            grant = await db.get(McpGrant, (row.id, binding.subject))
            if (grant.revision if grant else 0) != binding.grant_revision:
                raise LoginRequiredError
            data = store.grant_data(row, grant) if grant else {}
            url = str(row.definition.get("config", {}).get("url", ""))
            await db.rollback()
            return options, data, url

    async def _persist_oauth_result(
        self,
        *,
        state: OAuthState,
        failed: bool,
    ) -> None:
        binding = self.binding
        async with AsyncSession(self.manager.engine, expire_on_commit=False) as db:
            row = await db.scalar(
                select(McpConnection)
                .where(McpConnection.id == binding.connection_id)
                .with_for_update(read=True)
            )
            if row is None or row.revision != binding.connection_revision:
                return
            await store.lock_grant(db, row.id, binding.subject)
            grant = await db.get(McpGrant, (row.id, binding.subject))
            if grant is None or grant.revision != binding.grant_revision:
                return
            if failed:
                if not state.scope_changed:
                    grant.revision += 1
                    grant.encrypted, grant.catalog = None, None
                    grant.error = "Sign in to this connection again"
                    await db.commit()
                return
            if state.scope_changed:
                grant.revision += 1
                grant.catalog = None
                grant.error = "Authorization scope changed; check this connection again"
                store.set_grant_data(row, grant, state.data)
                await db.commit()
                return
            store.set_grant_data(row, grant, state.data)
            await db.commit()

    async def async_auth_flow(
        self, request: httpx2.Request
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        binding = self.binding
        options, data, target_url = await self._load_snapshot()
        if options.method == "static":
            if not data.get("static"):
                raise LoginRequiredError
            request.headers.update(data["static"])
        elif options.method == "oauth":
            grant_lock = self.manager.grant_lock(binding.connection_id, binding.subject)
            async with grant_lock:
                # Re-read under per-grant in-process lock so sibling requests reuse refreshed tokens.
                options, data, target_url = await self._load_snapshot()
                if not data.get("tokens"):
                    raise LoginRequiredError
                before_snapshot = json.dumps(data, sort_keys=True)
                state = OAuthState(data)
                provider = BoundOAuth(target_url, options, state, callback_url())
                flow = provider.async_auth_flow(request)
                try:
                    outgoing = await anext(flow)
                    # Network I/O runs strictly outside any DB transaction/lock with explicit timeouts.
                    while outgoing is not request:
                        outgoing.extensions["timeout"] = _OAUTH_HTTP_TIMEOUT.as_dict()
                        response = yield outgoing
                        outgoing = await flow.asend(response)
                    if not provider.context.is_token_valid():
                        raise LoginRequiredError
                    if state.scope_changed:
                        await self._persist_oauth_result(state=state, failed=False)
                        raise LoginRequiredError
                    if json.dumps(state.data, sort_keys=True) != before_snapshot:
                        await self._persist_oauth_result(state=state, failed=False)
                    request = outgoing
                except (LoginRequiredError, OAuthFlowError, OAuthTokenError):
                    await self._persist_oauth_result(state=state, failed=True)
                    raise
                finally:
                    await flow.aclose()
        response = yield request
        if response.status_code == 401 and options.method == "oauth":
            async with AsyncSession(self.manager.engine, expire_on_commit=False) as db:
                fresh = await db.scalar(
                    select(McpConnection)
                    .where(McpConnection.id == binding.connection_id)
                    .with_for_update(read=True)
                )
                if fresh is not None and fresh.revision == binding.connection_revision:
                    await store.lock_grant(db, fresh.id, binding.subject)
                    current = await db.get(McpGrant, (fresh.id, binding.subject))
                    current_token = (
                        (store.grant_data(fresh, current).get("tokens") or {}).get("access_token")
                        if current
                        else None
                    )
                    if (
                        current is not None
                        and current.revision == binding.grant_revision
                        and request.headers.get("authorization") == f"Bearer {current_token}"
                    ):
                        current.revision += 1
                        current.encrypted, current.catalog = None, None
                        current.error = "Sign in to this connection again"
                        await db.commit()
            raise LoginRequiredError


class ConnectionManager:
    def __init__(self, engine: AsyncEngine, supervisor: ServerMcpSupervisor) -> None:
        self.engine, self.supervisor = engine, supervisor
        self.pending: dict[UUID, PendingAuthorization] = {}
        self.interactions: dict[UUID, tuple[ConnectionBinding, asyncio.Future[bool]]] = {}
        self._interaction_cleanups: set[asyncio.Task[Any]] = set()
        self._grant_locks: dict[tuple[UUID, str], asyncio.Lock] = {}
        self._shutting_down = False

    def grant_lock(self, connection_id: UUID, subject: str) -> asyncio.Lock:
        key = (connection_id, subject)
        lock = self._grant_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._grant_locks[key] = lock
        return lock

    async def start(self) -> None:
        # PKCE verifiers stay in SDK memory. A restart cancels incomplete attempts;
        # a callback from the previous process can never resurrect a grant.
        self._shutting_down = False
        async with AsyncSession(self.engine) as db:
            await db.execute(delete(McpAuthAttempt))
            await db.commit()

    async def shutdown(self) -> None:
        self._shutting_down = True
        tasks = [p.task for p in self.pending.values() if p.task]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.pending.clear()
        for _, future in list(self.interactions.values()):
            if not future.done():
                future.set_result(False)
        self.interactions.clear()
        if self._interaction_cleanups:
            await asyncio.wait(tuple(self._interaction_cleanups), timeout=5.0)
        self._grant_locks.clear()

    async def resolve(
        self, connection_id: UUID | None, user_id: UUID, session_id: UUID
    ) -> ConnectionBinding | None:
        if connection_id is None:
            return None
        from openctopus_server.services.sessions import get_session_allow_personal_resources

        async with AsyncSession(self.engine, expire_on_commit=False) as db:
            session = await db.get(Session, session_id)
            if session is None:
                return None
            if session.scope == "personal" and session.user_id != user_id:
                return None
            allow_personal = await get_session_allow_personal_resources(
                db,
                session_id=session.id,
                user_id=user_id,
                session_scope=session.scope,
            )
            channel_binding_id = (
                session.channel_binding_id if session.scope == "channel" else None
            )
            row = await db.get(McpConnection, connection_id)
            user = await db.get(User, user_id)
            if row is None or user is None or row.device_id is not None or not row.enabled:
                return None
            if row.owner_user_id is not None:
                if row.owner_user_id != user_id or not allow_personal:
                    return None
                return await self._binding(db, row, user_id)
            ownership = store.auth_config(row).ownership
            if ownership == "personal" and not allow_personal:
                return None
            if ownership == "shared" and not await acl.can_use_shared_mcp_connection(
                db,
                connection_id=row.id,
                user_id=user.id,
                is_admin=user.is_admin,
                current_channel_binding_id=channel_binding_id,
                channel_only=not allow_personal,
            ):
                return None
            return await self._binding(db, row, user_id)

    async def resolve_personal_connections(
        self, user_id: UUID, session_id: UUID
    ) -> list[ConnectionBinding]:
        from openctopus_server.services.sessions import get_session_allow_personal_resources

        async with AsyncSession(self.engine, expire_on_commit=False) as db:
            session = await db.get(Session, session_id)
            user = await db.get(User, user_id)
            if session is None or user is None:
                return []
            if session.scope == "personal" and session.user_id != user_id:
                return []
            allow_personal = await get_session_allow_personal_resources(
                db,
                session_id=session.id,
                user_id=user_id,
                session_scope=session.scope,
            )
            if not allow_personal:
                return []
            rows = list(
                await db.scalars(
                    select(McpConnection)
                    .where(
                        McpConnection.device_id.is_(None),
                        McpConnection.owner_user_id == user_id,
                        McpConnection.enabled.is_(True),
                    )
                    .order_by(McpConnection.name, McpConnection.id)
                )
            )
            bindings: list[ConnectionBinding] = []
            for row in rows:
                if isinstance(store.runtime_config(row), ServerStdioMcpServerConfig):
                    continue
                binding = await self._binding(db, row, user_id)
                if binding is not None:
                    bindings.append(binding)
            return bindings

    async def _binding(
        self, db: AsyncSession, row: McpConnection, user_id: UUID
    ) -> ConnectionBinding | None:
        config = store.runtime_config(row)
        grant = await store.get_grant(db, row, user_id)
        options = store.auth_config(row)
        if options.method == "none" and grant is None:
            await store.lock_grant(db, row.id, store.subject_for(row, user_id))
            grant = await store.get_grant(db, row, user_id, create=True)
            await db.commit()
        if options.method != "none" and (grant is None or not grant.encrypted):
            return None
        if options.method == "static" and isinstance(config, ServerStdioMcpServerConfig):
            assert grant is not None
            data = store.grant_data(row, grant)
            config = parse_server_mcp_configs(
                [{**config.storage_dict(), "env": data.get("static", {})}]
            )[0]
        if isinstance(config, ServerStdioMcpServerConfig):
            # A server's own credential cache must belong to this identity too.
            identity = hashlib.sha256(
                json.dumps(
                    [
                        store.subject_for(row, user_id),
                        store.credential_target(row.definition),
                        grant.revision if grant else 0,
                    ],
                    sort_keys=True,
                ).encode()
            ).hexdigest()
            home = _stdio_identity_home(row.id, store.subject_for(row, user_id)) / identity
            await run_cpu(_ensure_stdio_home_sync, home)
            environment = config.storage_dict()["env"]
            environment.update(
                {
                    "HOME": str(home),
                    "USERPROFILE": str(home),
                    "XDG_CONFIG_HOME": str(home / "config"),
                    "XDG_CACHE_HOME": str(home / "cache"),
                    "XDG_DATA_HOME": str(home / "data"),
                    "APPDATA": str(home / "config"),
                    "LOCALAPPDATA": str(home / "data"),
                }
            )
            config = parse_server_mcp_configs(
                [{**config.storage_dict(), "env": environment, "cwd": config.cwd or str(home)}]
            )[0]
        return ConnectionBinding(
            row.id,
            row.revision,
            user_id,
            store.subject_for(row, user_id),
            grant.revision if grant else 0,
            config,
            ssrf_guarded=row.owner_user_id is not None,
        )

    def client_factory(
        self, binding: ConnectionBinding, *, checking: bool = False
    ) -> RuntimeClientFactory:
        from functools import partial
        from typing import cast

        budget = InteractionBudget()

        async def elicit(_message: str, _response_type: Any, params: Any, _context: Any) -> Any:
            if not isinstance(params, types.ElicitRequestURLParams):
                return types.ElicitResult(action="decline")
            if binding.subject == "shared" and not checking:
                return types.ElicitResult(action="decline")
            try:
                async with budget.wait_for_user():
                    accepted = await self.request_browser(binding, params.url)
                return types.ElicitResult(action="accept" if accepted else "cancel")
            except asyncio.CancelledError:
                raise
            except Exception:
                return types.ElicitResult(action="cancel")

        factory = partial(
            build_runtime_client,
            auth=GrantAuth(self, binding, checking=checking),
            elicitation_handler=elicit,
            ssrf_guarded=binding.ssrf_guarded,
        )
        setattr(factory, "interaction_budget", budget)
        setattr(factory, "interactive_start", checking)
        return cast("RuntimeClientFactory", factory)

    async def request_browser(self, binding: ConnectionBinding, url: str) -> bool:
        validate_oauth_url(url)
        if len(url) > 8192:
            raise LoginRequiredError
        attempt_id = new_uuid7()
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        async with AsyncSession(self.engine) as db:
            row = await db.scalar(
                select(McpConnection)
                .where(McpConnection.id == binding.connection_id)
                .with_for_update(read=True)
            )
            user = await db.get(User, binding.user_id)
            if row is None or user is None or row.revision != binding.connection_revision:
                return False
            store.require_credential_owner(row, user)
            await store.lock_grant(db, row.id, binding.subject)
            grant = await store.get_grant(db, row, user.id)
            if grant is None or grant.revision != binding.grant_revision:
                return False
            if await db.scalar(
                select(McpAuthAttempt.id).where(
                    McpAuthAttempt.connection_id == row.id,
                    McpAuthAttempt.subject == binding.subject,
                )
            ):
                return False
            db.add(
                McpAuthAttempt(
                    id=attempt_id,
                    connection_id=row.id,
                    user_id=user.id,
                    subject=binding.subject,
                    connection_revision=row.revision,
                    grant_revision=grant.revision,
                    browser_hash=b"",
                    expires_at=datetime.now(UTC) + timedelta(minutes=10),
                    encrypted=encrypt(
                        {"kind": "browser", "url": url}, owner=f"mcp-attempt:{attempt_id}:{user.id}"
                    ),
                )
            )
            await db.commit()
        self.interactions[attempt_id] = (binding, future)
        current_task = asyncio.current_task()
        if current_task is not None:
            self._interaction_cleanups.add(current_task)
        try:
            async with asyncio.timeout(600):
                return await future
        finally:
            self.interactions.pop(attempt_id, None)
            if not self._shutting_down:
                async with AsyncSession(self.engine) as db:
                    await db.execute(
                        delete(McpAuthAttempt).where(McpAuthAttempt.id == attempt_id)
                    )
                    await db.commit()
            if current_task is not None:
                self._interaction_cleanups.discard(current_task)

    async def browser_reply(
        self, attempt_id: UUID, user: User, browser_token: str, accepted: bool
    ) -> None:
        await self.authorization_view(attempt_id, user, browser_token)
        interaction = self.interactions.get(attempt_id)
        if interaction is None or interaction[1].done():
            raise ConfigError(ErrorCode.NOT_FOUND, "Interaction expired")
        binding, future = interaction
        if not await self.current(binding):
            # Checks may run on an explicitly disabled definition.
            async with AsyncSession(self.engine) as db:
                row = await db.get(McpConnection, binding.connection_id)
                grant = await db.get(McpGrant, (binding.connection_id, binding.subject))
                if (
                    row is None
                    or row.revision != binding.connection_revision
                    or grant is None
                    or grant.revision != binding.grant_revision
                ):
                    raise ConfigError(ErrorCode.NOT_FOUND, "Interaction expired")
        future.set_result(accepted)

    async def current(
        self,
        binding: ConnectionBinding,
        session_id: UUID | None = None,
        *,
        user_id: UUID | None = None,
    ) -> bool:
        from openctopus_server.services.sessions import get_session_allow_personal_resources

        effective_user_id = user_id or binding.user_id
        async with AsyncSession(self.engine) as db:
            row = await db.get(McpConnection, binding.connection_id)
            if row is None or not row.enabled or row.revision != binding.connection_revision:
                return False
            allow_personal = True
            channel_binding_id: UUID | None = None
            if session_id is not None:
                session = await db.get(Session, session_id)
                if session is None:
                    return False
                if session.scope == "personal" and session.user_id != effective_user_id:
                    return False
                allow_personal = await get_session_allow_personal_resources(
                    db,
                    session_id=session.id,
                    user_id=effective_user_id,
                    session_scope=session.scope,
                )
                channel_binding_id = (
                    session.channel_binding_id if session.scope == "channel" else None
                )
            user = await db.get(User, effective_user_id)
            if user is None or store.subject_for(row, effective_user_id) != binding.subject:
                return False
            if row.device_id is None:
                if row.owner_user_id is not None:
                    if row.owner_user_id != effective_user_id or not allow_personal:
                        return False
                else:
                    ownership = store.auth_config(row).ownership
                    if ownership == "personal" and not allow_personal:
                        return False
                    if ownership == "shared" and not await acl.can_use_shared_mcp_connection(
                        db,
                        connection_id=row.id,
                        user_id=user.id,
                        is_admin=user.is_admin,
                        current_channel_binding_id=channel_binding_id,
                        channel_only=not allow_personal,
                    ):
                        return False
            grant = await db.get(McpGrant, (row.id, binding.subject))
            return (grant.revision if grant else 0) == binding.grant_revision

    async def check(self, row: McpConnection, user: User) -> None:
        async with AsyncSession(self.engine, expire_on_commit=False) as db:
            binding = await self._binding(db, row, user.id)
        if binding is None:
            raise ConfigError(ErrorCode.AUTH_UNAUTHORIZED, "Sign in to this connection first")
        try:
            source = await self.supervisor.probe(
                binding.config, self.client_factory(binding, checking=True)
            )
        except Exception:
            await self._save_check(
                binding, None, "Connection check failed; verify access and sign in again if needed"
            )
            return
        await self._save_check(binding, source, None)

    async def _save_check(
        self, binding: ConnectionBinding, source: SourceMcpServerCatalog | None, error: str | None
    ) -> None:
        async with AsyncSession(self.engine, expire_on_commit=False) as db:
            row = await db.scalar(
                select(McpConnection)
                .where(McpConnection.id == binding.connection_id)
                .with_for_update(read=True)
            )
            if row is None or row.revision != binding.connection_revision:
                return
            await store.lock_grant(db, row.id, binding.subject)
            grant = await store.get_grant(db, row, binding.user_id, create=True)
            assert grant is not None
            if binding.grant_revision and grant.revision != binding.grant_revision:
                return
            grant.catalog = source.model_dump(mode="json") if source else None
            grant.checked_at, grant.error = datetime.now(UTC), error
            await db.commit()

    async def authorize(self, row: McpConnection, user: User, browser_token: str) -> UUID:
        store.require_credential_owner(row, user)
        options = store.auth_config(row)
        if options.method != "oauth" or row.device_id is not None:
            raise ConfigError(
                ErrorCode.INVALID_REQUEST, "This connection does not use Server OAuth"
            )
        callback_url()
        if not browser_token:
            raise ConfigError(
                ErrorCode.AUTH_UNAUTHORIZED,
                "Sign in through this browser before authorizing a connection",
            )
        await self.cancel_connection(row.id, user.id)
        async with AsyncSession(self.engine, expire_on_commit=False) as db:
            fresh = await db.scalar(
                select(McpConnection).where(McpConnection.id == row.id).with_for_update(read=True)
            )
            if fresh is None or fresh.revision != row.revision:
                raise LoginRequiredError
            await store.lock_grant(db, row.id, store.subject_for(row, user.id))
            grant = await store.get_grant(db, row, user.id, create=True)
            assert grant is not None
            grant.revision += 1
            grant.encrypted, grant.catalog, grant.error = None, None, None
            attempt_id = new_uuid7()
            attempt = McpAuthAttempt(
                id=attempt_id,
                connection_id=row.id,
                user_id=user.id,
                subject=grant.subject,
                connection_revision=row.revision,
                grant_revision=grant.revision,
                browser_hash=hashlib.sha256(browser_token.encode()).digest(),
                expires_at=datetime.now(UTC) + timedelta(minutes=10),
                encrypted=encrypt({"consumed": False}, owner=f"mcp-attempt:{attempt_id}:{user.id}"),
            )
            db.add(attempt)
            await db.commit()
        pending = PendingAuthorization(
            attempt_id, user.id, row.id, asyncio.get_running_loop().create_future()
        )
        self.pending[attempt_id] = pending
        pending.task = asyncio.create_task(self._authorize(row, pending))
        await self.supervisor.invalidate_connection(row.id, store.subject_for(row, user.id))
        return attempt_id

    async def _authorize(self, row: McpConnection, pending: PendingAuthorization) -> None:
        state = OAuthState({})

        async def redirect(url: str) -> None:
            validate_oauth_url(url)
            values = parse_qs(urlsplit(url).query)
            oauth_state = values.get("state", [""])[0]
            if not oauth_state:
                raise LoginRequiredError
            async with AsyncSession(self.engine) as db:
                attempt = await db.get(McpAuthAttempt, pending.attempt_id)
                if attempt is None:
                    raise LoginRequiredError
                attempt.encrypted = encrypt(
                    {"state": oauth_state, "url": url, "consumed": False},
                    owner=f"mcp-attempt:{attempt.id}:{attempt.user_id}",
                )
                await db.commit()

        async def callback() -> AuthorizationCodeResult:
            return await pending.callback

        config = store.runtime_config(row)
        assert not isinstance(config, ServerStdioMcpServerConfig)
        try:
            app = decrypt(row.app_secret, owner=f"mcp-app:{row.id}") if row.app_secret else {}
            provider = BoundOAuth(
                config.url,
                store.auth_config(row),
                state,
                callback_url(),
                client_secret=app.get("client_secret"),
                redirect=redirect,
                callback=callback,
            )
            from functools import partial
            from typing import cast

            factory = cast(
                "RuntimeClientFactory",
                partial(
                    build_runtime_client,
                    auth=provider,
                    ssrf_guarded=row.owner_user_id is not None,
                ),
            )
            async with asyncio.timeout(600):
                # Interactive human-in-the-loop OAuth must never occupy global MAX_STARTING slots.
                source = await self.supervisor.probe_interactive(
                    config, factory, connect_timeout=600
                )
            async with AsyncSession(self.engine, expire_on_commit=False) as db:
                fresh = await db.scalar(
                    select(McpConnection)
                    .where(McpConnection.id == row.id)
                    .with_for_update(read=True)
                )
                attempt = await db.get(McpAuthAttempt, pending.attempt_id)
                if (
                    fresh is None
                    or attempt is None
                    or fresh.revision != attempt.connection_revision
                    or attempt.expires_at <= datetime.now(UTC)
                ):
                    return
                await store.lock_grant(db, row.id, attempt.subject)
                grant = await db.get(McpGrant, (row.id, attempt.subject))
                if (
                    grant is None
                    or grant.revision != attempt.grant_revision
                    or not state.data.get("tokens")
                ):
                    return
                saved = (
                    decrypt(attempt.encrypted, owner=f"mcp-attempt:{attempt.id}:{attempt.user_id}")
                    if attempt.encrypted
                    else {}
                )
                if not saved.get("consumed"):
                    return
                store.set_grant_data(fresh, grant, state.data)
                grant.catalog, grant.error = source.model_dump(mode="json"), None
                grant.checked_at = datetime.now(UTC)
                await db.delete(attempt)
                await db.commit()
        except asyncio.CancelledError:
            if not self._shutting_down:
                async with AsyncSession(self.engine) as db:
                    attempt = await db.get(McpAuthAttempt, pending.attempt_id)
                    if attempt:
                        grant = await db.get(McpGrant, (row.id, attempt.subject))
                        if grant and grant.revision == attempt.grant_revision:
                            grant.error = "Sign-in did not complete. Try again."
                        await db.delete(attempt)
                        await db.commit()
            raise
        except Exception:
            # Neither provider exceptions nor URLs/codes are returned or logged.
            async with AsyncSession(self.engine) as db:
                attempt = await db.get(McpAuthAttempt, pending.attempt_id)
                if attempt:
                    grant = await db.get(McpGrant, (row.id, attempt.subject))
                    if grant and grant.revision == attempt.grant_revision:
                        grant.error = "Sign-in did not complete. Try again."
                    await db.delete(attempt)
                    await db.commit()
        finally:
            self.pending.pop(pending.attempt_id, None)

    async def authorization_view(
        self, attempt_id: UUID, user: User, browser_token: str
    ) -> dict[str, Any]:
        async with AsyncSession(self.engine) as db:
            attempt = await db.get(McpAuthAttempt, attempt_id, with_for_update=True)
            if attempt is None or attempt.user_id != user.id or not browser_token:
                raise ConfigError(ErrorCode.NOT_FOUND, "Authorization attempt not found")
            digest = hashlib.sha256(browser_token.encode()).digest()
            if not attempt.browser_hash and attempt_id in self.interactions:
                attempt.browser_hash = digest
            if not secrets.compare_digest(attempt.browser_hash, digest):
                raise ConfigError(ErrorCode.NOT_FOUND, "Authorization attempt not found")
            if attempt.expires_at <= datetime.now(UTC) or (
                attempt_id not in self.pending and attempt_id not in self.interactions
            ):
                raise ConfigError(ErrorCode.NOT_FOUND, "Authorization attempt expired")
            data = (
                decrypt(attempt.encrypted, owner=f"mcp-attempt:{attempt.id}:{user.id}")
                if attempt.encrypted
                else {}
            )
            result = {
                "id": str(attempt.id),
                "kind": data.get("kind", "oauth"),
                "url": data.get("url") if not data.get("consumed") else None,
            }
            await db.commit()
            return result

    async def receive_callback(
        self, user: User, browser_token: str, result: AuthorizationCodeResult
    ) -> None:
        if (
            not result.state
            or not result.code
            or len(result.state) > 4096
            or len(result.code) > 4096
        ):
            raise ConfigError(
                ErrorCode.AUTH_FORBIDDEN, "Authorization callback is invalid or expired"
            )
        async with AsyncSession(self.engine) as db:
            attempts = list(
                await db.scalars(
                    select(McpAuthAttempt)
                    .where(McpAuthAttempt.user_id == user.id)
                    .with_for_update()
                )
            )
            for attempt in attempts:
                if not attempt.encrypted or not secrets.compare_digest(
                    attempt.browser_hash, hashlib.sha256(browser_token.encode()).digest()
                ):
                    continue
                data = decrypt(attempt.encrypted, owner=f"mcp-attempt:{attempt.id}:{user.id}")
                if data.get("consumed") or not secrets.compare_digest(
                    data.get("state", ""), result.state
                ):
                    continue
                row = await db.get(McpConnection, attempt.connection_id)
                grant = await db.get(McpGrant, (attempt.connection_id, attempt.subject))
                pending = self.pending.get(attempt.id)
                if (
                    row is None
                    or row.revision != attempt.connection_revision
                    or grant is None
                    or grant.revision != attempt.grant_revision
                    or pending is None
                    or pending.callback.done()
                    or attempt.expires_at <= datetime.now(UTC)
                ):
                    break
                data["consumed"] = True
                attempt.encrypted = encrypt(data, owner=f"mcp-attempt:{attempt.id}:{user.id}")
                await db.commit()
                pending.callback.set_result(result)
                return
        raise ConfigError(ErrorCode.AUTH_FORBIDDEN, "Authorization callback is invalid or expired")

    async def cancel_connection(self, connection_id: UUID, user_id: UUID | None = None) -> None:
        for binding, future in list(self.interactions.values()):
            if (
                binding.connection_id == connection_id
                and (user_id is None or binding.user_id == user_id)
                and not future.done()
            ):
                future.set_result(False)
        for pending in list(self.pending.values()):
            if pending.connection_id == connection_id and (
                user_id is None or pending.user_id == user_id
            ):
                if pending.task:
                    pending.task.cancel()
                    await asyncio.gather(pending.task, return_exceptions=True)
        async with AsyncSession(self.engine) as db:
            statement = delete(McpAuthAttempt).where(McpAuthAttempt.connection_id == connection_id)
            if user_id:
                statement = statement.where(McpAuthAttempt.user_id == user_id)
            await db.execute(statement)
            await db.commit()

    async def cancel_browser(self, browser_token: str) -> None:
        digest = hashlib.sha256(browser_token.encode()).digest()
        async with AsyncSession(self.engine) as db:
            attempts = list(
                await db.scalars(
                    select(McpAuthAttempt).where(McpAuthAttempt.browser_hash == digest)
                )
            )
        for attempt in attempts:
            async with AsyncSession(self.engine, expire_on_commit=False) as db:
                row = await db.get(McpConnection, attempt.connection_id)
                user = await db.get(User, attempt.user_id)
                if row and row.device_id and user:
                    from openctopus_server.devices.dependencies import get_device_registry
                    from openctopus_server.services.device_connections import cancel

                    await cancel(db, get_device_registry(), row, user)
                    continue
            await self.cancel_connection(attempt.connection_id, attempt.user_id)

    async def prune_stdio(self, connection_id: UUID) -> None:
        root = Path.home() / ".local/share/openoctopus/mcp" / str(connection_id)
        async with AsyncSession(self.engine) as db:
            row = await db.get(McpConnection, connection_id)
            keep: set[Path] = set()
            if row:
                grants = await db.scalars(
                    select(McpGrant).where(McpGrant.connection_id == connection_id)
                )
                for grant in grants:
                    identity = hashlib.sha256(
                        json.dumps(
                            [
                                grant.subject,
                                store.credential_target(row.definition),
                                grant.revision,
                            ],
                            sort_keys=True,
                        ).encode()
                    ).hexdigest()
                    keep.add(_stdio_identity_home(connection_id, grant.subject) / identity)
        await run_cpu(_prune_stdio_sync, root, keep)

    async def disconnect(self, row: McpConnection, user: User) -> str:
        store.require_credential_owner(row, user)
        await self.cancel_connection(row.id, user.id)
        async with AsyncSession(self.engine, expire_on_commit=False) as db:
            grant = await store.get_grant(db, row, user.id)
            data = store.grant_data(row, grant) if grant else {}
            await store.change_credentials(db, row, user, SecretChange(action="clear"))
            await db.commit()
        await self.supervisor.invalidate_connection(row.id, store.subject_for(row, user.id))
        await self.prune_stdio(row.id)
        # Local revocation is committed first, even if the provider is unreachable.
        endpoint = (data.get("oauth_metadata") or {}).get("revocation_endpoint")
        token = (data.get("tokens") or {}).get("refresh_token") or (data.get("tokens") or {}).get(
            "access_token"
        )
        if not endpoint or not token:
            return "not_supported"
        try:
            validate_oauth_url(endpoint)
            if row.owner_user_id is not None:
                await enforce_personal_remote_target(
                    endpoint, label="Personal Remote MCP OAuth revocation endpoint"
                )
            provider = BoundOAuth(
                row.definition["config"]["url"],
                store.auth_config(row),
                OAuthState(data),
                callback_url(),
            )
            await provider._initialize()
            info = provider.context.client_info
            payload, headers = provider.context.prepare_token_auth(
                {"token": token, "client_id": info.client_id if info else ""}
            )
            async with asyncio.timeout(10), create_mcp_http_client(
                ssrf_guarded=row.owner_user_id is not None
            ) as client:
                response = await client.post(endpoint, data=payload, headers=headers)
                return "revoked" if response.is_success else "failed"
        except Exception:
            return "failed"


def _ensure_stdio_home_sync(home: Path) -> None:
    home.mkdir(parents=True, exist_ok=True, mode=0o700)


def _prune_stdio_sync(root: Path, keep: set[Path]) -> None:
    if not root.exists():
        return
    for owner in root.iterdir():
        if not owner.is_dir():
            owner.unlink(missing_ok=True)
            continue
        for cache in owner.iterdir():
            if cache not in keep:
                shutil.rmtree(cache, ignore_errors=True)
        if not any(owner.iterdir()):
            shutil.rmtree(owner, ignore_errors=True)
    if not any(root.iterdir()):
        shutil.rmtree(root, ignore_errors=True)
