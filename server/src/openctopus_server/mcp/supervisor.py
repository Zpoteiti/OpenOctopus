"""Identity-pooled Server MCP transports and bounded process admission."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal, cast
from uuid import UUID

from openctopus_server.async_utils import await_future_cancellation_safe
from openctopus_server.devices.mcp_catalog import catalog_digest, wrapped_capability_name
from openctopus_server.devices.mcp_models import (
    PersistedMcpCatalog,
    PersistedMcpServerCatalog,
    SourceMcpCatalog,
    SourceMcpServerCatalog,
)
from openctopus_server.devices.protocol import new_uuid7
from openctopus_server.dto.server_mcp import ServerMcpRuntimeError, ServerMcpRuntimeSlot
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import ConfigError
from openctopus_server.mcp.catalog import (
    build_server_persisted_catalog,
    canonicalize_source_catalog,
)
from openctopus_server.mcp.connections import ConnectionBinding, ConnectionManager
from openctopus_server.mcp.models import (
    ServerMcpEnvelope,
    ServerMcpServerConfig,
    ServerStdioMcpServerConfig,
)
from openctopus_server.mcp.routes import FrozenServerMcpEntryRoute
from openctopus_server.mcp.runtime import (
    CONNECT_TIMEOUT_SECONDS,
    DISCOVERY_TIMEOUT_SECONDS,
    Discoverer,
    RuntimeClientFactory,
    RuntimeFailure,
    RuntimeGeneration,
    RuntimeMessageTooLargeError,
    RuntimeOpenError,
    RuntimeState,
    RuntimeTransportError,
)
from openctopus_server.mcp.scheduler import (
    GLOBAL_MAX_RESERVED,
    PER_USER_MAX_RESERVED,
    AdmissionClock,
    AdmissionLease,
    CoordinatorSnapshot,
    EventLoopAdmissionClock,
    ServerMcpBusyError,
    ServerMcpCoordinator,
    ServerMcpUnavailableError,
)
from openctopus_server.mcp.transport import build_runtime_client
from openctopus_server.tools.base import ToolResult
from openctopus_server.tools.result import normalize_tool_result

IDLE_SECONDS = 600.0
STDIO_IDLE_SECONDS = 120.0
MAX_CLIENTS = 256
MAX_STDIO_CLIENTS = 32
MAX_STARTING = 8
MAX_INTERACTIVE_PROBES = 64
REMOTE_RESULT_DRAIN_SECONDS = 60.0
SHUTDOWN_CLOSE_TIMEOUT_SECONDS = 15.0

type PoolKey = (
    tuple[Literal["conn"], UUID, str, int, int]
    | tuple[Literal["user"], UUID, str]
)


def _config_error(code: ErrorCode, message: str) -> ConfigError:
    return ConfigError(code, message)


def _tool_error(code: ErrorCode, message: str) -> ToolResult:
    return ToolResult(
        content=normalize_tool_result(f"[{code.value}] {message}"), is_error=True, code=code
    )


def _pool_key(
    config: ServerMcpServerConfig, user_id: UUID, binding: ConnectionBinding | None
) -> PoolKey:
    if binding is not None:
        return (
            "conn",
            binding.connection_id,
            binding.subject,
            binding.connection_revision,
            binding.grant_revision,
        )
    return ("user", user_id, config.name)


def _bindings_same_identity(
    left: ConnectionBinding | None, right: ConnectionBinding | None
) -> bool:
    if left is None or right is None:
        return left is right
    return (
        left.connection_id == right.connection_id
        and left.connection_revision == right.connection_revision
        and left.subject == right.subject
        and left.grant_revision == right.grant_revision
    )


def _existing_catalog_for(servers: list[PersistedMcpServerCatalog]) -> PersistedMcpCatalog:
    draft = PersistedMcpCatalog.model_construct(version=1, digest="", servers=servers)
    return PersistedMcpCatalog.model_construct(
        version=1, digest=catalog_digest(draft), servers=servers
    )


def _filtered_catalog_config(
    config: ServerMcpServerConfig, fresh: SourceMcpServerCatalog
) -> ServerMcpServerConfig:
    selected = config.enabled_capabilities
    if selected is None or not selected:
        return config
    raw_names = (
        [item.raw_name for item in fresh.tools]
        + [item.raw_name for item in fresh.resources]
        + [item.raw_name for item in fresh.resource_templates]
        + [item.raw_name for item in fresh.prompts]
    )
    known = {wrapped_capability_name(config.name, raw_name) for raw_name in raw_names}
    intersection = [name for name in selected if name in known]
    return config.model_copy(update={"enabled_capabilities": intersection or None})


@dataclass(slots=True)
class ValidatedServerMcpCandidate:
    source_catalog: SourceMcpCatalog
    configs: tuple[ServerMcpServerConfig, ...]
    claimed_names: frozenset[str]
    consumed: bool = False


@dataclass(slots=True)
class _Entry:
    pool_key: PoolKey
    owner_user_id: UUID | None
    config: ServerMcpServerConfig
    runtime: RuntimeGeneration
    revision: int
    binding: ConnectionBinding | None = None
    state: str = "opening"
    stale: bool = False
    retire_on_idle: bool = False
    last_used: float = 0.0
    idle_seconds: float = IDLE_SECONDS
    schema_version: int = 0
    canonical_source: SourceMcpServerCatalog | None = None
    persisted_server: PersistedMcpServerCatalog | None = None
    idle_task: asyncio.Task[None] | None = None
    monitor_task: asyncio.Task[None] | None = None
    conversations: set[tuple[UUID, UUID]] = field(default_factory=set)

    @property
    def stdio(self) -> bool:
        return isinstance(self.config, ServerStdioMcpServerConfig)


class ServerMcpSupervisor:
    """Identity-pooled Server MCP transports with strict user/grant isolation."""

    def __init__(
        self,
        *,
        client_factory: RuntimeClientFactory | None = None,
        discoverer: Discoverer,
        clock: AdmissionClock | None = None,
        connect_timeout: float = CONNECT_TIMEOUT_SECONDS,
        discovery_timeout: float = DISCOVERY_TIMEOUT_SECONDS,
        max_clients: int = MAX_CLIENTS,
        max_stdio_clients: int = MAX_STDIO_CLIENTS,
        max_starting: int = MAX_STARTING,
        idle_seconds: float = IDLE_SECONDS,
        stdio_idle_seconds: float | None = None,
        global_max_reserved: int = GLOBAL_MAX_RESERVED,
        per_user_max_reserved: int = PER_USER_MAX_RESERVED,
    ) -> None:
        if min(max_clients, max_stdio_clients, max_starting) < 1 or idle_seconds <= 0:
            raise ValueError("Server MCP pool limits must be positive")
        resolved_stdio_idle = (
            min(idle_seconds, STDIO_IDLE_SECONDS)
            if stdio_idle_seconds is None
            else stdio_idle_seconds
        )
        if resolved_stdio_idle <= 0:
            raise ValueError("Server MCP pool limits must be positive")
        self._clock = clock or EventLoopAdmissionClock()
        self._coordinator = ServerMcpCoordinator(
            clock=self._clock,
            global_max_reserved=global_max_reserved,
            per_user_max_reserved=per_user_max_reserved,
        )
        self._client_factory = client_factory or cast(RuntimeClientFactory, build_runtime_client)
        self._discoverer = discoverer
        self._connect_timeout = connect_timeout
        self._discovery_timeout = discovery_timeout
        self._max_clients = max_clients
        self._max_stdio_clients = max_stdio_clients
        self._max_starting = max_starting
        self._idle_seconds = idle_seconds
        self._stdio_idle_seconds = resolved_stdio_idle
        self._lock = asyncio.Lock()
        self._entries: dict[PoolKey, _Entry] = {}
        self._entry_locks: dict[PoolKey, asyncio.Lock] = {}
        self._conv_entries: dict[tuple[UUID, UUID], dict[str, tuple[PoolKey, int]]] = {}
        self._candidates: set[RuntimeGeneration] = set()
        self._interactive_probes: set[RuntimeGeneration] = set()
        self._candidate_opening = 0
        self._runs: dict[tuple[UUID, UUID], int] = {}
        self._session_locks: dict[tuple[UUID, UUID], asyncio.Lock] = {}
        self._catalogs: dict[tuple[UUID, UUID], PersistedMcpCatalog] = {}
        self._forgotten: set[tuple[UUID, UUID]] = set()
        self._authority: ServerMcpEnvelope | None = None
        self._last_errors: dict[str, RuntimeFailure] = {}
        self._retained_leases: dict[RuntimeGeneration, set[AdmissionLease]] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._waitable_tasks: set[asyncio.Task[None]] = set()
        self._closed = False
        self.connections: ConnectionManager | None = None
        self._shutdown_task: asyncio.Task[None] | None = None

    @classmethod
    def create_default(
        cls,
        *,
        max_clients: int | None = None,
        max_stdio_clients: int | None = None,
        max_starting: int | None = None,
    ) -> ServerMcpSupervisor:
        from openctopus_server.config import get_settings
        from openctopus_server.mcp.catalog import discover_server_catalog

        settings = get_settings()
        return cls(
            discoverer=discover_server_catalog,
            global_max_reserved=settings.server_mcp_global_max_reserved,
            per_user_max_reserved=settings.server_mcp_per_user_max_reserved,
            max_clients=max_clients if max_clients is not None else settings.server_mcp_max_clients,
            max_stdio_clients=(
                max_stdio_clients
                if max_stdio_clients is not None
                else min(
                    settings.server_mcp_max_stdio_clients,
                    max_clients if max_clients is not None else settings.server_mcp_max_clients,
                )
            ),
            max_starting=max_starting
            if max_starting is not None
            else min(
                settings.server_mcp_max_starting,
                max_clients if max_clients is not None else settings.server_mcp_max_clients,
            ),
        )

    def _new_runtime(
        self,
        config: ServerMcpServerConfig,
        *,
        client_factory: RuntimeClientFactory | None = None,
        connect_timeout: float | None = None,
    ) -> RuntimeGeneration:
        return RuntimeGeneration(
            config,
            coordinator=self._coordinator,
            client_factory=client_factory or self._client_factory,
            discoverer=self._discoverer,
            connect_timeout=connect_timeout or self._connect_timeout,
            discovery_timeout=self._discovery_timeout,
        )

    def _spawn(
        self, coro: Coroutine[Any, Any, None], *, waitable: bool = False
    ) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        if waitable:
            self._waitable_tasks.add(task)
            task.add_done_callback(self._waitable_tasks.discard)
        return task

    def _entry_is_active_locked(self, entry: _Entry) -> bool:
        return (
            any(self._runs.get(conv, 0) > 0 for conv in entry.conversations)
            or entry.runtime.admission.active_count > 0
        )

    def _counts_locked(self) -> tuple[int, int, int]:
        all_runtimes = [entry.runtime for entry in self._entries.values()] + list(self._candidates)
        return (
            len(all_runtimes),
            sum(isinstance(runtime.config, ServerStdioMcpServerConfig) for runtime in all_runtimes),
            sum(entry.state == "opening" for entry in self._entries.values())
            + self._candidate_opening,
        )

    def _fits_locked(self, config: ServerMcpServerConfig) -> bool:
        clients, stdio, starting = self._counts_locked()
        return (
            clients < self._max_clients
            and (
                not isinstance(config, ServerStdioMcpServerConfig)
                or stdio < self._max_stdio_clients
            )
            and starting < self._max_starting
        )

    def _lru_idle_locked(self, config: ServerMcpServerConfig) -> _Entry | None:
        idle = [
            entry
            for entry in self._entries.values()
            if entry.state == "ready" and not self._entry_is_active_locked(entry)
        ]
        if not idle:
            return None
        if isinstance(config, ServerStdioMcpServerConfig):
            _, stdio, _ = self._counts_locked()
            if stdio >= self._max_stdio_clients:
                idle = [entry for entry in idle if entry.stdio]
        return min(idle, key=lambda entry: entry.last_used) if idle else None

    def _schedule_idle_locked(self, entry: _Entry, now: float) -> None:
        if entry.idle_task is not None:
            entry.idle_task.cancel()
        entry.last_used = now
        entry.idle_task = self._spawn(self._idle_expiry(entry, now + entry.idle_seconds))

    def _detach_conversation_from_entry_locked(
        self, conversation: tuple[UUID, UUID], entry: _Entry, *, now: float
    ) -> _Entry | None:
        entry.conversations.discard(conversation)
        mapping = self._conv_entries.get(conversation)
        if mapping is not None:
            existing = mapping.get(entry.config.name)
            if existing is not None and existing[0] == entry.pool_key:
                mapping.pop(entry.config.name, None)
            if not mapping:
                self._conv_entries.pop(conversation, None)
        if not entry.conversations and entry.state != "closing":
            return entry
        if (
            entry.conversations
            and not self._entry_is_active_locked(entry)
            and entry.state == "ready"
        ):
            if not entry.retire_on_idle and entry.runtime.state is RuntimeState.READY:
                self._schedule_idle_locked(entry, now)
            else:
                return entry
        return None

    async def _reserve(
        self,
        pool_key: PoolKey,
        config: ServerMcpServerConfig,
        user_id: UUID,
        session_id: UUID,
        envelope: ServerMcpEnvelope,
        binding: ConnectionBinding | None = None,
    ) -> _Entry:
        conversation = (user_id, session_id)
        await self._retry_blocked()
        while True:
            async with self._lock:
                if (
                    self._closed
                    or conversation in self._forgotten
                    or not self._runs.get(conversation)
                ):
                    raise _config_error(
                        ErrorCode.TOOL_MCP_UNAVAILABLE, "Server MCP conversation is unavailable"
                    )
                if not self._authority_matches(envelope):
                    raise _config_error(
                        ErrorCode.SERVER_MCP_CONFIG_CONFLICT, "Server MCP configuration changed"
                    )
                if self._fits_locked(config):
                    owner_user_id = (
                        None if binding is not None and binding.subject == "shared" else user_id
                    )
                    idle_ttl = (
                        self._stdio_idle_seconds
                        if isinstance(config, ServerStdioMcpServerConfig)
                        else self._idle_seconds
                    )
                    entry = _Entry(
                        pool_key=pool_key,
                        owner_user_id=owner_user_id,
                        config=config,
                        runtime=self._new_runtime(
                            config,
                            client_factory=self.connections.client_factory(binding)
                            if self.connections and binding
                            else None,
                        ),
                        revision=envelope.config_revision,
                        binding=binding,
                        last_used=self._clock.now(),
                        idle_seconds=idle_ttl,
                        conversations={conversation},
                    )
                    self._entries[pool_key] = entry
                    self._conv_entries.setdefault(conversation, {})[config.name] = (pool_key, 0)
                    return entry
                if self._counts_locked()[2] >= self._max_starting:
                    raise _config_error(
                        ErrorCode.TOOL_MCP_BUSY, "Server MCP startup capacity is exhausted"
                    )
                victim = self._lru_idle_locked(config)
                if victim is None:
                    raise _config_error(
                        ErrorCode.TOOL_MCP_BUSY, "Server MCP client capacity is exhausted"
                    )
                victim.state = "closing"
                if victim.idle_task is not None:
                    victim.idle_task.cancel()
            await self._close_entry(victim)
            if self._entries.get(victim.pool_key) is victim:
                raise _config_error(
                    ErrorCode.TOOL_MCP_BUSY, "Server MCP client cleanup is incomplete"
                )

    async def _close_entry(self, entry: _Entry) -> None:
        async with self._lock:
            if self._entries.get(entry.pool_key) is not entry:
                return
            entry.state = "closing"
            if entry.idle_task is not None and entry.idle_task is not asyncio.current_task():
                entry.idle_task.cancel()
            if entry.monitor_task is not None and entry.monitor_task is not asyncio.current_task():
                entry.monitor_task.cancel()
            entry.stale = True
        await entry.runtime.close()
        async with self._lock:
            if entry.runtime.cleanup_complete:
                if self._entries.get(entry.pool_key) is entry:
                    self._entries.pop(entry.pool_key)
                    affected = list(entry.conversations)
                    entry.conversations.clear()
                    for conv in affected:
                        mapping = self._conv_entries.get(conv)
                        if mapping is not None:
                            existing = mapping.get(entry.config.name)
                            if existing is not None and existing[0] == entry.pool_key:
                                mapping.pop(entry.config.name, None)
                            if not mapping:
                                self._conv_entries.pop(conv, None)
                        self._purge_conversation_locked(conv)
                    lock = self._entry_locks.get(entry.pool_key)
                    if lock is not None and not lock.locked():
                        self._entry_locks.pop(entry.pool_key, None)
                retained = self._retained_leases.pop(entry.runtime, set())
            else:
                retained = set()
        for lease in retained:
            await lease.aclose()

    def _purge_conversation_locked(self, conversation: tuple[UUID, UUID]) -> None:
        if self._runs.get(conversation) or self._conv_entries.get(conversation):
            return
        self._conv_entries.pop(conversation, None)
        self._catalogs.pop(conversation, None)
        self._session_locks.pop(conversation, None)
        self._forgotten.discard(conversation)

    async def _retry_blocked(self) -> None:
        async with self._lock:
            blocked = [entry for entry in self._entries.values() if entry.state == "closing"]
            candidates = [
                runtime
                for runtime in self._candidates
                if runtime.state is RuntimeState.CLEANUP_BLOCKED
            ]
        for entry in blocked:
            if await entry.runtime.retry_cleanup():
                await self._close_entry(entry)
        for runtime in candidates:
            if await runtime.retry_cleanup():
                async with self._lock:
                    self._candidates.discard(runtime)

    async def _monitor(self, entry: _Entry) -> None:
        try:
            while True:
                event = await entry.runtime.next_event()
                should_close = False
                async with self._lock:
                    if self._entries.get(entry.pool_key) is not entry or entry.state != "ready":
                        return
                    entry.stale = True
                    if event == "transport_failed":
                        entry.retire_on_idle = True
                        if not self._entry_is_active_locked(entry):
                            should_close = True
                if event == "transport_failed":
                    if should_close:
                        await self._close_entry(entry)
                    return
        except asyncio.CancelledError:
            pass

    async def _idle_expiry(self, entry: _Entry, deadline: float) -> None:
        try:
            await self._clock.sleep_until(deadline)
            async with self._lock:
                if (
                    self._entries.get(entry.pool_key) is not entry
                    or entry.state != "ready"
                    or self._entry_is_active_locked(entry)
                    or entry.last_used > deadline - entry.idle_seconds
                ):
                    return
                entry.state = "closing"
            await self._close_entry(entry)
        except asyncio.CancelledError:
            pass

    @asynccontextmanager
    async def run(self, *, user_id: UUID, session_id: UUID) -> AsyncIterator[None]:
        conversation = (user_id, session_id)
        async with self._lock:
            if self._closed or conversation in self._forgotten:
                raise _config_error(ErrorCode.TOOL_MCP_UNAVAILABLE, "Server MCP is shutting down")
            self._runs[conversation] = self._runs.get(conversation, 0) + 1
            for pool_key, _ in self._conv_entries.get(conversation, {}).values():
                entry = self._entries.get(pool_key)
                if entry is not None and entry.idle_task is not None:
                    entry.idle_task.cancel()
                    entry.idle_task = None
        try:
            yield
        finally:
            release = asyncio.create_task(self._release_run(conversation))
            await await_future_cancellation_safe(release)

    async def _release_run(self, conversation: tuple[UUID, UUID]) -> None:
        async with self._lock:
            count = self._runs[conversation] - 1
            if count:
                self._runs[conversation] = count
                return
            del self._runs[conversation]
            now = self._clock.now()
            retire: list[_Entry] = []
            forgotten = conversation in self._forgotten
            conv_map = self._conv_entries.get(conversation)
            attached_keys = [pool_key for pool_key, _ in (conv_map or {}).values()]
            if forgotten:
                self._conv_entries.pop(conversation, None)
            for pool_key in attached_keys:
                entry = self._entries.get(pool_key)
                if entry is None:
                    continue
                if forgotten:
                    retired = self._detach_conversation_from_entry_locked(
                        conversation, entry, now=now
                    )
                    if retired is not None:
                        retire.append(retired)
                    continue
                if self._entry_is_active_locked(entry):
                    continue
                if (
                    entry.state == "ready"
                    and not entry.retire_on_idle
                    and entry.runtime.state is RuntimeState.READY
                ):
                    self._schedule_idle_locked(entry, now)
                elif entry.state != "closing":
                    retire.append(entry)
            self._purge_conversation_locked(conversation)
        for entry in retire:
            await self._close_entry(entry)

    async def _ensure_entry_ready(
        self,
        *,
        pool_key: PoolKey,
        config: ServerMcpServerConfig,
        user_id: UUID,
        session_id: UUID,
        envelope: ServerMcpEnvelope,
        binding: ConnectionBinding | None,
        previous_server: PersistedMcpServerCatalog | None,
    ) -> tuple[_Entry, SourceMcpServerCatalog, PersistedMcpServerCatalog, int] | None:
        conversation = (user_id, session_id)
        async with self._lock:
            entry_lock = self._entry_locks.setdefault(pool_key, asyncio.Lock())
        async with entry_lock:
            async with self._lock:
                entry = self._entries.get(pool_key)
                same = (
                    entry is not None
                    and entry.config.storage_dict() == config.storage_dict()
                    and _bindings_same_identity(entry.binding, binding)
                )
                reuse = (
                    entry is not None
                    and same
                    and entry.state == "ready"
                    and entry.runtime.state is RuntimeState.READY
                )
                if entry is not None and entry.idle_task is not None:
                    entry.idle_task.cancel()
                    entry.idle_task = None
            if entry is not None and not reuse:
                if entry.state == "closing":
                    return None
                await self._close_entry(entry)
                entry = None

            if (
                reuse
                and entry is not None
                and not entry.stale
                and entry.canonical_source is not None
                and entry.persisted_server is not None
            ):
                async with self._lock:
                    if (
                        self._closed
                        or conversation in self._forgotten
                        or not self._runs.get(conversation)
                    ):
                        raise _config_error(
                            ErrorCode.TOOL_MCP_UNAVAILABLE, "Server MCP conversation is unavailable"
                        )
                    if not self._authority_matches(envelope):
                        raise _config_error(
                            ErrorCode.SERVER_MCP_CONFIG_CONFLICT, "Server MCP configuration changed"
                        )
                    if self._entries.get(pool_key) is not entry or entry.state != "ready":
                        raise _config_error(
                            ErrorCode.TOOL_MCP_UNAVAILABLE, "Server MCP runtime changed"
                        )
                    entry.revision = envelope.config_revision
                    entry.runtime.config_revision = envelope.config_revision
                    entry.conversations.add(conversation)
                    self._conv_entries.setdefault(conversation, {})[config.name] = (
                        pool_key,
                        entry.schema_version,
                    )
                    return (
                        entry,
                        entry.canonical_source,
                        entry.persisted_server,
                        entry.schema_version,
                    )

            opened_fresh = False
            if reuse:
                assert entry is not None
                try:
                    source = await entry.runtime.rediscover()
                except RuntimeOpenError:
                    await self._close_entry(entry)
                    return None
            else:
                try:
                    entry = await self._reserve(
                        pool_key, config, user_id, session_id, envelope, binding
                    )
                except ConfigError:
                    return None
                opened_fresh = True
                try:
                    source = await entry.runtime.open()
                except RuntimeOpenError:
                    await self._close_entry(entry)
                    return None
                except asyncio.CancelledError:
                    await await_future_cancellation_safe(
                        asyncio.create_task(self._close_entry(entry))
                    )
                    raise

            try:
                canonical = canonicalize_source_catalog(
                    SourceMcpCatalog(version=1, servers=[source])
                ).servers[0]
                catalog_config = _filtered_catalog_config(config, canonical)
                existing_server = entry.persisted_server or previous_server
                existing_catalog = (
                    _existing_catalog_for([existing_server])
                    if existing_server is not None
                    else None
                )
                server_catalog = build_server_persisted_catalog(
                    [catalog_config],
                    SourceMcpCatalog(version=1, servers=[canonical]),
                    existing_catalog=existing_catalog,
                    entry_id_factory=new_uuid7,
                    already_canonical=True,
                )
                persisted_server = server_catalog.servers[0]
                async with self._lock:
                    if (
                        self._closed
                        or conversation in self._forgotten
                        or not self._runs.get(conversation)
                    ):
                        raise _config_error(
                            ErrorCode.TOOL_MCP_UNAVAILABLE, "Server MCP conversation is unavailable"
                        )
                    if not self._authority_matches(envelope):
                        raise _config_error(
                            ErrorCode.SERVER_MCP_CONFIG_CONFLICT, "Server MCP configuration changed"
                        )
                    if self._entries.get(pool_key) is not entry or entry.state == "closing":
                        raise _config_error(
                            ErrorCode.TOOL_MCP_UNAVAILABLE, "Server MCP runtime changed"
                        )
                    entry.runtime.bind_private_catalog(
                        persisted_server,
                        config_revision=envelope.config_revision,
                        catalog_digest=server_catalog.digest,
                        already_canonical=True,
                    )
                    entry.canonical_source = canonical
                    entry.persisted_server = persisted_server
                    entry.revision = envelope.config_revision
                    entry.schema_version += 1
                    entry.stale = False
                    entry.state = "ready"
                    entry.conversations.add(conversation)
                    self._conv_entries.setdefault(conversation, {})[config.name] = (
                        pool_key,
                        entry.schema_version,
                    )
                    if entry.monitor_task is None or entry.monitor_task.done():
                        entry.monitor_task = self._spawn(self._monitor(entry))
                    return entry, canonical, persisted_server, entry.schema_version
            except ConfigError:
                if opened_fresh:
                    await self._close_entry(entry)
                raise
            except (ValueError, RuntimeError) as exc:
                if opened_fresh:
                    await self._close_entry(entry)
                raise _config_error(
                    ErrorCode.CONFIG_VALIDATION_FAILED, "Server MCP catalog validation failed"
                ) from exc

    async def prepare(
        self, *, user_id: UUID, session_id: UUID, envelope: ServerMcpEnvelope
    ) -> tuple[ServerMcpEnvelope, Mapping[str, UUID | None]]:
        conversation = (user_id, session_id)
        async with self._lock:
            if conversation in self._forgotten or not self._runs.get(conversation):
                raise _config_error(
                    ErrorCode.TOOL_MCP_UNAVAILABLE, "Server MCP conversation is unavailable"
                )
            if not self._authority_matches(envelope):
                raise _config_error(
                    ErrorCode.SERVER_MCP_CONFIG_CONFLICT, "Server MCP configuration changed"
                )
            session_lock = self._session_locks.setdefault(conversation, asyncio.Lock())
        async with session_lock:
            async with self._lock:
                previous = self._catalogs.get(conversation)
            previous_by_name = (
                {server.name: server for server in previous.servers} if previous is not None else {}
            )
            ready_entries: list[tuple[_Entry, SourceMcpServerCatalog, PersistedMcpServerCatalog, int]] = []
            for config in envelope.mcp_servers:
                binding = None
                if self.connections:
                    binding = await self.connections.resolve(
                        envelope.connection_ids.get(config.name), user_id, session_id
                    )
                    if binding is None:
                        continue
                    config = binding.config
                key = _pool_key(config, user_id, binding)
                ready = await self._ensure_entry_ready(
                    pool_key=key,
                    config=config,
                    user_id=user_id,
                    session_id=session_id,
                    envelope=envelope,
                    binding=binding,
                    previous_server=previous_by_name.get(config.name),
                )
                if ready is not None:
                    ready_entries.append(ready)

            personal_bindings: list[ConnectionBinding] = []
            if self.connections is not None:
                org_names = {config.name for config in envelope.mcp_servers}
                for pb in await self.connections.resolve_personal_connections(user_id, session_id):
                    if pb.config.name in org_names:
                        continue
                    personal_bindings.append(pb)
                    key = _pool_key(pb.config, user_id, pb)
                    ready = await self._ensure_entry_ready(
                        pool_key=key,
                        config=pb.config,
                        user_id=user_id,
                        session_id=session_id,
                        envelope=envelope,
                        binding=pb,
                        previous_server=previous_by_name.get(pb.config.name),
                    )
                    if ready is not None:
                        ready_entries.append(ready)

            all_server_configs = [
                *envelope.mcp_servers,
                *(pb.config for pb in personal_bindings),
            ]
            merged_connection_ids = dict(envelope.connection_ids)
            for pb in personal_bindings:
                merged_connection_ids[pb.config.name] = pb.connection_id

            try:
                fresh_by_name = {
                    entry.config.name: (entry, canonical, persisted_server, schema_version)
                    for entry, canonical, persisted_server, schema_version in ready_entries
                }
                catalog_configs: list[ServerMcpServerConfig] = []
                catalog_sources: list[SourceMcpServerCatalog] = []
                existing_servers: list[PersistedMcpServerCatalog] = []
                for config in all_server_configs:
                    found = fresh_by_name.get(config.name)
                    if found is None:
                        catalog_configs.append(
                            config.model_copy(update={"enabled_capabilities": None})
                        )
                        catalog_sources.append(
                            SourceMcpServerCatalog(
                                name=config.name,
                                tools=[],
                                resources=[],
                                resource_templates=[],
                                prompts=[],
                            )
                        )
                        prev = previous_by_name.get(config.name)
                        if prev is not None:
                            existing_servers.append(prev)
                        continue
                    entry, canonical, persisted_server, _ = found
                    catalog_configs.append(_filtered_catalog_config(entry.config, canonical))
                    catalog_sources.append(canonical)
                    existing_servers.append(persisted_server)

                seeded_existing = (
                    _existing_catalog_for(existing_servers) if existing_servers else None
                )
                catalog = build_server_persisted_catalog(
                    catalog_configs,
                    SourceMcpCatalog(version=1, servers=catalog_sources),
                    existing_catalog=seeded_existing,
                    entry_id_factory=new_uuid7,
                    already_canonical=True,
                )
                private = envelope.model_copy(
                    update={
                        "mcp_servers": all_server_configs,
                        "mcp_catalog": catalog,
                        "connection_ids": merged_connection_ids,
                    }
                )
                retire_detached: list[_Entry] = []
                async with self._lock:
                    if (
                        self._closed
                        or conversation in self._forgotten
                        or not self._runs.get(conversation)
                    ):
                        raise _config_error(
                            ErrorCode.TOOL_MCP_UNAVAILABLE, "Server MCP conversation is unavailable"
                        )
                    if not self._authority_matches(envelope):
                        raise _config_error(
                            ErrorCode.SERVER_MCP_CONFIG_CONFLICT, "Server MCP configuration changed"
                        )
                    if any(
                        self._entries.get(entry.pool_key) is not entry or entry.state != "ready"
                        for entry, _, _, _ in ready_entries
                    ):
                        raise _config_error(
                            ErrorCode.TOOL_MCP_UNAVAILABLE, "Server MCP runtime changed"
                        )
                    old_map = dict(self._conv_entries.get(conversation, {}))
                    new_map: dict[str, tuple[PoolKey, int]] = {
                        entry.config.name: (entry.pool_key, schema_version)
                        for entry, _, _, schema_version in ready_entries
                    }
                    if new_map:
                        self._conv_entries[conversation] = new_map
                    else:
                        self._conv_entries.pop(conversation, None)
                    now = self._clock.now()
                    for old_name, (old_key, _) in old_map.items():
                        new_binding = new_map.get(old_name)
                        if new_binding is not None and new_binding[0] == old_key:
                            continue
                        old_entry = self._entries.get(old_key)
                        if old_entry is not None:
                            retired = self._detach_conversation_from_entry_locked(
                                conversation, old_entry, now=now
                            )
                            if retired is not None:
                                retire_detached.append(retired)
                    self._catalogs[conversation] = catalog
                    generations = {
                        entry.config.name: entry.runtime.generation
                        for entry, _, _, _ in ready_entries
                    }
                for old_entry in retire_detached:
                    await self._close_entry(old_entry)
                return private, MappingProxyType(generations)
            except ConfigError:
                raise
            except (ValueError, RuntimeError) as exc:
                raise _config_error(
                    ErrorCode.CONFIG_VALIDATION_FAILED, "Server MCP catalog validation failed"
                ) from exc

    async def preflight(
        self, *, configs: tuple[ServerMcpServerConfig, ...], changed_names: tuple[str, ...]
    ) -> None:
        del configs, changed_names
        if self._closed:
            raise _config_error(ErrorCode.SERVER_MCP_CONFIG_CONFLICT, "Server MCP is shutting down")

    async def validate(
        self,
        *,
        configs: tuple[ServerMcpServerConfig, ...],
        changed_names: tuple[str, ...],
        validate_servers: tuple[str, ...],
        client_factory: RuntimeClientFactory | None = None,
        connect_timeout: float | None = None,
    ) -> ValidatedServerMcpCandidate:
        if self._closed:
            raise _config_error(ErrorCode.SERVER_MCP_CONFIG_CONFLICT, "Server MCP is shutting down")
        changed, selected = frozenset(changed_names), frozenset(validate_servers)
        if (
            not changed
            or len(changed) != len(changed_names)
            or len(selected) != len(validate_servers)
            or not selected.issubset(changed)
            or not selected.issubset({config.name for config in configs})
        ):
            raise _config_error(
                ErrorCode.CONFIG_VALIDATION_FAILED, "Server MCP validation selection is invalid"
            )
        sources = []
        for config in configs:
            if config.name not in selected:
                continue
            await self._retry_blocked()
            while True:
                async with self._lock:
                    if self._closed:
                        raise _config_error(
                            ErrorCode.SERVER_MCP_CONFIG_CONFLICT, "Server MCP is shutting down"
                        )
                    if self._fits_locked(config):
                        runtime = self._new_runtime(
                            config, client_factory=client_factory, connect_timeout=connect_timeout
                        )
                        self._candidates.add(runtime)
                        self._candidate_opening += 1
                        break
                    if self._counts_locked()[2] >= self._max_starting:
                        raise _config_error(
                            ErrorCode.TOOL_MCP_BUSY, "Server MCP startup capacity is exhausted"
                        )
                    victim = self._lru_idle_locked(config)
                    if victim is None:
                        raise _config_error(
                            ErrorCode.TOOL_MCP_BUSY, "Server MCP client capacity is exhausted"
                        )
                    victim.state = "closing"
                await self._close_entry(victim)
                if self._entries.get(victim.pool_key) is victim:
                    raise _config_error(
                        ErrorCode.TOOL_MCP_BUSY, "Server MCP client cleanup is incomplete"
                    )
            try:
                source = await runtime.open()
                sources.append(source)
            except RuntimeOpenError as exc:
                if client_factory is None:
                    async with self._lock:
                        self._last_errors[config.name] = exc.failure
                raise _config_error(
                    ErrorCode.CONFIG_VALIDATION_FAILED, exc.failure.message
                ) from None
            finally:
                async with self._lock:
                    self._candidate_opening -= 1
                close = asyncio.create_task(runtime.close())
                await await_future_cancellation_safe(close)
                async with self._lock:
                    if runtime.cleanup_complete:
                        self._candidates.discard(runtime)
                    else:
                        self._last_errors[config.name] = (
                            runtime.last_error
                            or RuntimeFailure(
                                "mcp_cleanup_incomplete", "MCP cleanup did not converge", False
                            )
                        )
            if not runtime.cleanup_complete:
                raise _config_error(
                    ErrorCode.TOOL_MCP_BUSY,
                    f"Server MCP validation cleanup is incomplete for '{config.name}'",
                )
        if self._closed:
            raise _config_error(ErrorCode.SERVER_MCP_CONFIG_CONFLICT, "Server MCP is shutting down")
        return ValidatedServerMcpCandidate(
            canonicalize_source_catalog(SourceMcpCatalog(version=1, servers=sources)),
            configs,
            changed,
        )

    async def probe(
        self,
        config: ServerMcpServerConfig,
        client_factory: RuntimeClientFactory,
        *,
        connect_timeout: float | None = None,
    ) -> SourceMcpServerCatalog:
        candidate = await self.validate(
            configs=(config,),
            changed_names=(config.name,),
            validate_servers=(config.name,),
            client_factory=client_factory,
            connect_timeout=connect_timeout,
        )
        return candidate.source_catalog.servers[0]

    async def probe_interactive(
        self,
        config: ServerMcpServerConfig,
        client_factory: RuntimeClientFactory,
        *,
        connect_timeout: float | None = None,
    ) -> SourceMcpServerCatalog:
        """Open a temporary interactive OAuth probe without occupying MAX_STARTING slots."""
        async with self._lock:
            if self._closed:
                raise _config_error(
                    ErrorCode.SERVER_MCP_CONFIG_CONFLICT, "Server MCP is shutting down"
                )
            if len(self._interactive_probes) >= MAX_INTERACTIVE_PROBES:
                raise _config_error(
                    ErrorCode.TOOL_MCP_BUSY, "Server MCP authorization capacity is exhausted"
                )
            runtime = self._new_runtime(
                config, client_factory=client_factory, connect_timeout=connect_timeout
            )
            self._interactive_probes.add(runtime)
        try:
            source = await runtime.open()
            return canonicalize_source_catalog(
                SourceMcpCatalog(version=1, servers=[source])
            ).servers[0]
        except RuntimeOpenError as exc:
            raise _config_error(
                ErrorCode.CONFIG_VALIDATION_FAILED, exc.failure.message
            ) from None
        finally:
            close = asyncio.create_task(runtime.close())
            await await_future_cancellation_safe(close)
            async with self._lock:
                self._interactive_probes.discard(runtime)
                if not runtime.cleanup_complete:
                    self._candidates.add(runtime)

    async def discard(self, candidate: ValidatedServerMcpCandidate) -> None:
        candidate.consumed = True

    async def publish(
        self, candidate: ValidatedServerMcpCandidate, envelope: ServerMcpEnvelope
    ) -> None:
        candidate.consumed = True
        await self._set_authority(envelope, candidate.claimed_names)

    async def reconcile(self, envelope: ServerMcpEnvelope) -> None:
        async with self._lock:
            current = self._authority
            if (
                current is not None
                and current.config_revision == envelope.config_revision
                and current.mcp_catalog.digest == envelope.mcp_catalog.digest
            ):
                return
            changed = frozenset(config.name for config in envelope.mcp_servers) | (
                frozenset(config.name for config in current.mcp_servers)
                if current is not None
                else frozenset()
            )
        await self._set_authority(envelope, changed)

    async def start(self, envelope: ServerMcpEnvelope) -> None:
        await self._set_authority(envelope, frozenset())

    async def _set_authority(self, envelope: ServerMcpEnvelope, changed: frozenset[str]) -> None:
        async with self._lock:
            self._authority = envelope
            configured_names = {config.name for config in envelope.mcp_servers}
            for stale_name in [name for name in self._last_errors if name not in configured_names]:
                self._last_errors.pop(stale_name, None)
            retire = []
            for entry in self._entries.values():
                if entry.config.name in changed:
                    entry.stale = True
                    entry.retire_on_idle = True
                    if not self._entry_is_active_locked(entry) and entry.state == "ready":
                        retire.append(entry)
        for entry in retire:
            await self._close_entry(entry)

    def refresh_names(self, envelope: ServerMcpEnvelope) -> tuple[str, ...]:
        return tuple(config.name for config in envelope.mcp_servers)

    def _authority_matches(self, envelope: ServerMcpEnvelope) -> bool:
        authority = self._authority
        return bool(
            authority is not None
            and authority.config_revision == envelope.config_revision
            and authority.mcp_catalog.digest == envelope.mcp_catalog.digest
        )

    def runtime_snapshot(
        self, envelope: ServerMcpEnvelope | None
    ) -> dict[str, ServerMcpRuntimeSlot]:
        configured_names = (
            {config.name for config in envelope.mcp_servers} if envelope is not None else set()
        )
        names = set(configured_names)
        names.update(entry.config.name for entry in self._entries.values())
        result = {}
        for name in sorted(names):
            entries = [entry for entry in self._entries.values() if entry.config.name == name]
            failure = self._last_errors.get(name)
            result[name] = ServerMcpRuntimeSlot(
                configured=envelope is not None and name in configured_names,
                active_sessions=sum(
                    entry.state == "ready" and self._entry_is_active_locked(entry)
                    for entry in entries
                ),
                idle_sessions=sum(
                    entry.state == "ready" and not self._entry_is_active_locked(entry)
                    for entry in entries
                ),
                closing_sessions=sum(entry.state == "closing" for entry in entries),
                active_calls=sum(entry.runtime.admission.active_count for entry in entries),
                last_error=ServerMcpRuntimeError(code=failure.code, message=failure.message)
                if failure
                else None,
            )
        return result

    def coordinator_snapshot(self) -> CoordinatorSnapshot:
        return self._coordinator.snapshot()

    async def forget_session(self, user_id: UUID, session_id: UUID) -> None:
        conversation = (user_id, session_id)
        to_close: list[_Entry] = []
        async with self._lock:
            self._forgotten.add(conversation)
            self._catalogs.pop(conversation, None)
            if not self._runs.get(conversation):
                now = self._clock.now()
                attached = self._conv_entries.pop(conversation, {})
                for pool_key, _ in attached.values():
                    entry = self._entries.get(pool_key)
                    if entry is None:
                        continue
                    retired = self._detach_conversation_from_entry_locked(
                        conversation, entry, now=now
                    )
                    if retired is not None:
                        to_close.append(retired)
                self._purge_conversation_locked(conversation)
        for entry in to_close:
            await self._close_entry(entry)

    async def forget_user(self, user_id: UUID) -> None:
        async with self._lock:
            sessions = {session for owner, session in self._conv_entries if owner == user_id}
            sessions.update(session for owner, session in self._catalogs if owner == user_id)
            sessions.update(session for owner, session in self._runs if owner == user_id)
        for session_id in sessions:
            await self.forget_session(user_id, session_id)
        async with self._lock:
            owned_idle = [
                entry
                for entry in self._entries.values()
                if entry.owner_user_id == user_id and not self._entry_is_active_locked(entry)
            ]
        for entry in owned_idle:
            await self._close_entry(entry)

    async def invalidate_connection(self, connection_id: UUID, subject: str | None = None) -> None:
        async with self._lock:
            entries = [
                entry
                for entry in self._entries.values()
                if entry.binding
                and entry.binding.connection_id == connection_id
                and (subject is None or entry.binding.subject == subject)
            ]
            for entry in entries:
                entry.stale = True
                entry.retire_on_idle = True
        for entry in entries:
            await self._close_entry(entry)

    async def wait_background(self) -> None:
        await asyncio.gather(*tuple(self._waitable_tasks), return_exceptions=True)

    async def begin_shutdown(self) -> None:
        async with self._lock:
            self._closed = True
            runtimes = (
                [entry.runtime for entry in self._entries.values()]
                + list(self._candidates)
                + list(self._interactive_probes)
            )
        for runtime in runtimes:
            await runtime.admission.retire()

    async def shutdown(self) -> None:
        if self._shutdown_task is None:
            self._shutdown_task = asyncio.create_task(self._shutdown_impl())
        await await_future_cancellation_safe(self._shutdown_task)

    async def _shutdown_impl(self) -> None:
        if self.connections:
            await self.connections.shutdown()
        await self.begin_shutdown()
        current = asyncio.current_task()
        bg_tasks = [task for task in tuple(self._tasks) if task is not current]
        for task in bg_tasks:
            task.cancel()
        async with self._lock:
            entries = tuple(self._entries.values())
            candidates = tuple(self._candidates)
            probes = tuple(self._interactive_probes)

        async def _close_candidate(runtime: RuntimeGeneration) -> None:
            await runtime.close()
            if runtime.cleanup_complete:
                async with self._lock:
                    self._candidates.discard(runtime)
                    self._interactive_probes.discard(runtime)

        close_coros: list[Coroutine[Any, Any, None]] = [
            *(self._close_entry(entry) for entry in entries),
            *(_close_candidate(runtime) for runtime in candidates),
            *(_close_candidate(runtime) for runtime in probes),
        ]
        if close_coros:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(SHUTDOWN_CLOSE_TIMEOUT_SECONDS):
                    await asyncio.gather(*close_coros, return_exceptions=True)

        remaining_runtimes = [
            *(entry.runtime for entry in entries if not entry.runtime.cleanup_complete),
            *(runtime for runtime in candidates if not runtime.cleanup_complete),
            *(runtime for runtime in probes if not runtime.cleanup_complete),
        ]
        if remaining_runtimes:
            await asyncio.gather(
                *(runtime.cancel_pending_cleanup() for runtime in remaining_runtimes),
                return_exceptions=True,
            )
        if bg_tasks:
            await asyncio.gather(*bg_tasks, return_exceptions=True)
        await self._coordinator.close()

    def _entry_for_conversation_locked(
        self, conversation: tuple[UUID, UUID], server_name: str
    ) -> tuple[_Entry | None, int | None]:
        binding = self._conv_entries.get(conversation, {}).get(server_name)
        if binding is None:
            return None, None
        pool_key, schema_version = binding
        return self._entries.get(pool_key), schema_version

    def _route_is_current(
        self,
        entry: _Entry | None,
        recorded_schema_version: int | None,
        route: FrozenServerMcpEntryRoute,
        name: str,
        user_id: UUID,
        session_id: UUID,
    ) -> bool:
        conversation = (user_id, session_id)
        conv_catalog = self._catalogs.get(conversation)
        if (
            entry is None
            or recorded_schema_version is None
            or recorded_schema_version != entry.schema_version
            or conv_catalog is None
            or conversation not in entry.conversations
            or (entry.owner_user_id is not None and entry.owner_user_id != user_id)
            or entry.state != "ready"
            or entry.stale
            or entry.runtime.state is not RuntimeState.READY
            or conversation in self._forgotten
            or not self._runs.get(conversation)
            or route.runtime_generation != entry.runtime.generation
            or route.config_revision != entry.runtime.config_revision
            or route.catalog_digest != conv_catalog.digest
            or route.config_revision
            != (self._authority.config_revision if self._authority else None)
            or route.final_name != name
        ):
            return False
        bound = entry.runtime.routes.get(route.entry_id)
        return bool(
            bound is not None
            and bound.enabled
            and bound.server == route.server
            and bound.surface == route.surface
            and bound.raw_name == route.raw_name
            and bound.invocation_identity == route.invocation_identity
            and bound.final_name == route.final_name
        )

    @staticmethod
    def _outcome_unknown() -> ToolResult:
        return _tool_error(
            ErrorCode.TOOL_EXECUTION_OUTCOME_UNKNOWN,
            "MCP call may have executed, but its outcome is unknown; do not replay it blindly",
        )

    async def _close_failed(self, entry: _Entry, lease: AdmissionLease) -> None:
        async with self._lock:
            entry.stale = True
            entry.retire_on_idle = True
            self._retained_leases.setdefault(entry.runtime, set()).add(lease)
        await self._close_entry(entry)

    async def _drain_late(
        self, entry: _Entry, invocation: asyncio.Task[ToolResult], lease: AdmissionLease
    ) -> None:
        deadline = asyncio.create_task(
            self._clock.sleep_until(self._clock.now() + REMOTE_RESULT_DRAIN_SECONDS)
        )
        try:
            done, _ = await asyncio.wait(
                {invocation, deadline}, return_when=asyncio.FIRST_COMPLETED
            )
            if invocation in done:
                with contextlib.suppress(BaseException):
                    await invocation
            else:
                await self._close_failed(entry, lease)
        finally:
            deadline.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await deadline
            if entry.runtime.cleanup_complete or entry.state == "ready":
                await lease.aclose()
            else:
                async with self._lock:
                    self._retained_leases.setdefault(entry.runtime, set()).add(lease)

    async def dispatch_server_mcp(
        self,
        *,
        route: FrozenServerMcpEntryRoute,
        user_id: UUID,
        session_id: UUID,
        name: str,
        args: dict[str, object],
        on_issued: Callable[[], None] | None = None,
        issue_guard: Callable[[], bool] | None = None,
    ) -> ToolResult:
        conversation = (user_id, session_id)
        entry, _ = self._entry_for_conversation_locked(conversation, route.server)
        if self.connections and (
            entry is None
            or entry.binding is None
            or not await self.connections.current(entry.binding, session_id, user_id=user_id)
        ):
            return _tool_error(ErrorCode.TOOL_MCP_UNAVAILABLE, "Connection authorization changed")
        async with self._lock:
            entry, recorded_schema_version = self._entry_for_conversation_locked(
                conversation, route.server
            )
            if not self._route_is_current(
                entry, recorded_schema_version, route, name, user_id, session_id
            ):
                return _tool_error(
                    ErrorCode.TOOL_MCP_UNAVAILABLE,
                    "Server MCP capability changed before it could be called",
                )
            assert entry is not None
            runtime = entry.runtime

            def start(lease: AdmissionLease) -> object:
                del lease
                if (issue_guard is not None and not issue_guard()) or not self._route_is_current(
                    entry, recorded_schema_version, route, name, user_id, session_id
                ):
                    raise ServerMcpUnavailableError
                task = asyncio.create_task(runtime.invoke(route.entry_id, args))
                runtime.track_invocation(task)
                try:
                    if on_issued is not None:
                        on_issued()
                except BaseException:
                    task.cancel()
                    raise
                return task

            try:
                issued = await runtime.admission.admit_now(user_id, start)
            except ServerMcpBusyError:
                return _tool_error(ErrorCode.TOOL_MCP_BUSY, "Server MCP runtime is busy")
            except ServerMcpUnavailableError:
                return _tool_error(
                    ErrorCode.TOOL_MCP_UNAVAILABLE, "Server MCP runtime is unavailable"
                )
        invocation = cast(asyncio.Task[ToolResult], issued.invocation)
        deadline = asyncio.create_task(
            runtime.interaction_budget.wait_until(issued.public_deadline, self._clock.sleep_until)
        )
        try:
            done, _ = await asyncio.wait(
                {invocation, deadline}, return_when=asyncio.FIRST_COMPLETED
            )
            if invocation in done:
                deadline.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await deadline
                try:
                    result = invocation.result()
                except RuntimeMessageTooLargeError:
                    await self._close_failed(entry, issued.lease)
                    return _tool_error(
                        ErrorCode.TOOL_MCP_MESSAGE_TOO_LARGE,
                        "The MCP response exceeded the raw message limit",
                    )
                except RuntimeTransportError:
                    await self._close_failed(entry, issued.lease)
                    return self._outcome_unknown()
                except asyncio.CancelledError:
                    await self._close_failed(entry, issued.lease)
                    return self._outcome_unknown()
                await issued.lease.aclose()
                if (
                    self.connections
                    and entry.binding
                    and not await self.connections.current(
                        entry.binding, session_id, user_id=user_id
                    )
                ):
                    return _tool_error(
                        ErrorCode.TOOL_MCP_UNAVAILABLE, "Connection authorization changed"
                    )
                return result
            if runtime.is_remote:
                await issued.lease.mark_draining()
                self._spawn(self._drain_late(entry, invocation, issued.lease), waitable=True)
            else:
                await self._close_failed(entry, issued.lease)
            return self._outcome_unknown()
        except asyncio.CancelledError:
            if runtime.is_remote:
                await issued.lease.mark_draining()
                self._spawn(self._drain_late(entry, invocation, issued.lease), waitable=True)
            else:
                await await_future_cancellation_safe(
                    asyncio.create_task(self._close_failed(entry, issued.lease))
                )
            raise
        finally:
            deadline.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await deadline
