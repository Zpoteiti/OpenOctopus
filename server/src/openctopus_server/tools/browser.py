"""Isolated, resource-bounded cloud browser capability backed by Playwright."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import socket
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from time import monotonic
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.toolsets import CombinedToolset, FunctionToolset, WrapperToolset
from pydantic_ai_harness.playwright import EgressPolicy, EgressRequest, PlaywrightBrowser
from pydantic_ai_harness.playwright._toolset import PlaywrightBrowserSession

from openctopus_server.network_policy import SsrfPolicy, compile_ssrf_policy

if TYPE_CHECKING:
    from pydantic_ai.toolsets import AbstractToolset, ToolsetTool

BROWSER_BUSY_MESSAGE = (
    "[browser_busy] Cloud browser capacity is currently full; try again shortly or use web_fetch."
)
BROWSER_SESSION_TIMEOUT_MESSAGE = (
    "[browser_timeout] Cloud browser session exceeded its maximum lifetime; "
    "start a new turn to open a fresh browser session."
)
BROWSER_NOT_LOADED_MESSAGE = "Browser capability is not loaded; call load_browser first."
BROWSER_CAPABILITY_DESCRIPTION = (
    "Cloud browser powered by a shared Chromium sidecar. Load it with load_browser to open "
    "JavaScript-heavy pages, click, type, take screenshots, and inspect console and network activity."
)
INTERNAL_BROWSER_BLOCKED_HOSTS: frozenset[str] = frozenset(
    {
        "localhost",
        "postgres",
        "rustfs",
        "browser",
        "converter",
        "searxng",
        "host.docker.internal",
    }
)


class BrowserBusyError(RuntimeError):
    """Raised when no browser capacity becomes available before the queue timeout."""


@dataclass
class _Waiter:
    user_id: UUID
    future: asyncio.Future[bool]


class BrowserAdmissionLease:
    """Idempotent slot lease held for one active browser session."""

    def __init__(self, controller: BrowserAdmissionController, user_id: UUID) -> None:
        self._controller = controller
        self._user_id = user_id
        self._released = False

    @property
    def released(self) -> bool:
        return self._released

    async def release(self) -> None:
        if self._released:
            return
        self._released = True
        await self._controller._release(self._user_id)

    async def __aenter__(self) -> BrowserAdmissionLease:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.release()


class BrowserAdmissionController:
    """Process-wide FIFO browser admission with global and per-user caps."""

    def __init__(
        self,
        *,
        max_concurrency: int = 2,
        max_concurrency_per_user: int = 1,
        queue_timeout_seconds: float = 15.0,
    ) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        if max_concurrency_per_user < 1:
            raise ValueError("max_concurrency_per_user must be at least 1")
        if max_concurrency_per_user > max_concurrency:
            raise ValueError("max_concurrency_per_user must not exceed max_concurrency")
        if queue_timeout_seconds < 0:
            raise ValueError("queue_timeout_seconds must not be negative")
        self._max_concurrency = max_concurrency
        self._max_concurrency_per_user = max_concurrency_per_user
        self._queue_timeout_seconds = queue_timeout_seconds
        self._lock = asyncio.Lock()
        self._active = 0
        self._active_by_user: dict[UUID, int] = {}
        self._waiters: deque[_Waiter] = deque()

    @property
    def active_sessions(self) -> int:
        return self._active

    @property
    def waiting_sessions(self) -> int:
        return len(self._waiters)

    @property
    def max_concurrency(self) -> int:
        return self._max_concurrency

    @property
    def max_concurrency_per_user(self) -> int:
        return self._max_concurrency_per_user

    @property
    def queue_timeout_seconds(self) -> float:
        return self._queue_timeout_seconds

    def metrics(self) -> dict[str, int]:
        return {
            "active_sessions": self._active,
            "waiting_sessions": len(self._waiters),
            "max_concurrency": self._max_concurrency,
        }

    def _can_grant_locked(self, user_id: UUID) -> bool:
        return (
            self._active < self._max_concurrency
            and self._active_by_user.get(user_id, 0) < self._max_concurrency_per_user
        )

    def _grant_locked(self, user_id: UUID) -> None:
        self._active += 1
        self._active_by_user[user_id] = self._active_by_user.get(user_id, 0) + 1

    def _grant_waiters_locked(self) -> None:
        while self._active < self._max_concurrency:
            index = next(
                (
                    i
                    for i, waiter in enumerate(self._waiters)
                    if not waiter.future.done()
                    and self._active_by_user.get(waiter.user_id, 0)
                    < self._max_concurrency_per_user
                ),
                None,
            )
            if index is None:
                return
            waiter = self._waiters[index]
            del self._waiters[index]
            self._grant_locked(waiter.user_id)
            waiter.future.set_result(True)

    async def acquire(self, user_id: UUID) -> BrowserAdmissionLease:
        async with self._lock:
            if not self._waiters and self._can_grant_locked(user_id):
                self._grant_locked(user_id)
                return BrowserAdmissionLease(self, user_id)
            waiter = _Waiter(
                user_id=user_id,
                future=asyncio.get_running_loop().create_future(),
            )
            self._waiters.append(waiter)
        try:
            await asyncio.wait_for(
                waiter.future,
                timeout=self._queue_timeout_seconds,
            )
        except TimeoutError:
            await self._abandon_waiter(waiter)
            raise BrowserBusyError(BROWSER_BUSY_MESSAGE) from None
        except asyncio.CancelledError:
            await self._abandon_waiter(waiter)
            raise
        return BrowserAdmissionLease(self, user_id)

    async def _abandon_waiter(self, waiter: _Waiter) -> None:
        async with self._lock:
            with contextlib.suppress(ValueError):
                self._waiters.remove(waiter)
            granted = waiter.future.done() and not waiter.future.cancelled()
            if granted and waiter.future.result():
                self._release_locked(waiter.user_id)
            self._grant_waiters_locked()

    async def _release(self, user_id: UUID) -> None:
        async with self._lock:
            self._release_locked(user_id)
            self._grant_waiters_locked()

    def _release_locked(self, user_id: UUID) -> None:
        self._active = max(0, self._active - 1)
        remaining = self._active_by_user.get(user_id, 0) - 1
        if remaining > 0:
            self._active_by_user[user_id] = remaining
        else:
            self._active_by_user.pop(user_id, None)

    @contextlib.asynccontextmanager
    async def slot(self, user_id: UUID) -> Any:
        lease = await self.acquire(user_id)
        try:
            yield lease
        finally:
            await lease.release()


class BrowserRunState:
    """Per-run admission, lazy activation, and hard-lifetime cleanup."""

    def __init__(
        self,
        *,
        admission: BrowserAdmissionController,
        user_id: UUID,
        max_session_seconds: int,
        session: PlaywrightBrowserSession,
        active: bool = False,
    ) -> None:
        self._admission = admission
        self._user_id = user_id
        self._max_session_seconds = max_session_seconds
        self._session = session
        self._active = active
        self._lease: BrowserAdmissionLease | None = None
        self._started_at: float | None = None
        self._expiry_task: asyncio.Task[None] | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._expired = False
        self._closed = False

    @property
    def active(self) -> bool:
        return self._active

    @property
    def expired(self) -> bool:
        return self._expired

    @property
    def lease_held(self) -> bool:
        return self._lease is not None

    def activate(self) -> None:
        self._active = True

    async def run_tool(self, call: Callable[[], Awaitable[Any]]) -> Any:
        if self._expired or self._closed:
            raise ToolFailed(BROWSER_SESSION_TIMEOUT_MESSAGE)
        if not self._active:
            raise ToolFailed(BROWSER_NOT_LOADED_MESSAGE)
        await self._ensure_lease()
        if self._expired or self._closed:
            raise ToolFailed(BROWSER_SESSION_TIMEOUT_MESSAGE)
        if (
            self._started_at is not None
            and monotonic() - self._started_at >= self._max_session_seconds
        ):
            await self._expire()
            raise ToolFailed(BROWSER_SESSION_TIMEOUT_MESSAGE)
        return await call()

    async def _ensure_lease(self) -> None:
        if self._lease is not None:
            return
        async with self._lifecycle_lock:
            if self._lease is not None or self._expired or self._closed:
                return
            try:
                lease = await self._admission.acquire(self._user_id)
            except BrowserBusyError as exc:
                raise ToolFailed(str(exc)) from None
            if self._expired or self._closed:
                await lease.release()
                raise ToolFailed(BROWSER_SESSION_TIMEOUT_MESSAGE)
            self._lease = lease
            self._started_at = monotonic()
            self._expiry_task = asyncio.create_task(
                self._expire_after(self._max_session_seconds),
                name=f"browser-session-expiry-{self._user_id}",
            )

    async def _expire_after(self, seconds: int) -> None:
        try:
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            return
        await self._expire()

    async def _expire(self) -> None:
        lease: BrowserAdmissionLease | None = None
        session: PlaywrightBrowserSession | None = None
        async with self._lifecycle_lock:
            if self._closed or self._expired:
                return
            self._expired = True
            self._active = False
            task = self._expiry_task
            self._expiry_task = None
            if task is not None and task is not asyncio.current_task():
                task.cancel()
            lease = self._lease
            self._lease = None
            session = self._session
        if lease is not None:
            await lease.release()
        if session is not None:
            with contextlib.suppress(BaseException):
                await session.__aexit__(None, None, None)

    async def aclose(self) -> None:
        lease: BrowserAdmissionLease | None = None
        task: asyncio.Task[None] | None = None
        async with self._lifecycle_lock:
            if self._closed:
                return
            self._closed = True
            self._active = False
            task = self._expiry_task
            self._expiry_task = None
            lease = self._lease
            self._lease = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        if lease is not None:
            await lease.release()


class _BrowserGateToolset(WrapperToolset[str]):
    def __init__(self, *, wrapped: AbstractToolset[str], state: BrowserRunState) -> None:
        self.wrapped = wrapped
        self.state = state

    async def get_tools(self, ctx: RunContext[str]) -> dict[str, ToolsetTool[str]]:
        if not self.state.active or self.state.expired:
            return {}
        return await self.wrapped.get_tools(ctx)

    async def call_tool(
        self,
        name: str,
        tool_args: dict[str, Any],
        ctx: RunContext[str],
        tool: ToolsetTool[str],
    ) -> Any:
        if not self.state.active:
            raise ToolFailed(BROWSER_NOT_LOADED_MESSAGE)
        return await self.state.run_tool(
            lambda: self.wrapped.call_tool(name, tool_args, ctx, tool)
        )


class _DisabledBrowserCapability(AbstractCapability[str]):
    """No-op replacement when browser access is unavailable or disabled."""


@dataclass(frozen=True)
class ServerBrowserEgressPolicy(EgressPolicy):
    """Egress policy combining Playwright's guards with OO's web_fetch denylist."""

    ssrf_policy: SsrfPolicy = field(default_factory=lambda: compile_ssrf_policy(None))

    def refuse(self, request: EgressRequest) -> str | None:
        reason = super().refuse(request)
        if reason is not None:
            return reason
        try:
            parsed = urlsplit(request.url)
        except ValueError:
            return "invalid URL"
        host = parsed.hostname
        if host is None:
            return None
        host_key = _canonical_host(host)
        if _is_internal_browser_host(host_key):
            return "internal service host is blocked for the cloud browser"
        try:
            port = parsed.port or (443 if parsed.scheme in {"https", "wss"} else 80)
        except ValueError:
            return "invalid URL port"
        if self.ssrf_policy.denies_host(host_key, port):
            return "domain blocked by server web_fetch denylist"
        for address_text in request.resolved_addresses:
            try:
                address = ipaddress.ip_address(address_text)
            except ValueError:
                continue
            if self.ssrf_policy.denies_address(address, port):
                return "address blocked by server web_fetch denylist"
        return None


def _canonical_host(host: str) -> str:
    normalized = host.strip().rstrip(".").lower()
    try:
        return normalized.encode("idna").decode("ascii")
    except UnicodeError:
        return normalized


def _is_internal_browser_host(host: str) -> bool:
    return any(
        host == blocked or host.endswith("." + blocked)
        for blocked in INTERNAL_BROWSER_BLOCKED_HOSTS
    )


def build_browser_egress_policy(ssrf_policy: SsrfPolicy) -> ServerBrowserEgressPolicy:
    return ServerBrowserEgressPolicy(
        ssrf_policy=ssrf_policy,
        blocked_domains=list(INTERNAL_BROWSER_BLOCKED_HOSTS),
        block_private_addresses=True,
    )


async def resolve_browser_cdp_url(cdp_url: str) -> str:
    """Resolve a CDP service hostname to an IP literal for Chromium's Host-header check.

    Chromium's DevTools HTTP server only accepts ``Host`` headers that are IP
    literals or localhost, so connecting to ``http://browser:9222`` by Compose
    service name would be rejected. Resolve the host once per run and keep the
    numeric address; resolution failures preserve the configured URL.
    """
    try:
        parsed = urlsplit(cdp_url)
        host = parsed.hostname
        if host is None or host == "localhost":
            return cdp_url
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            return cdp_url
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(
            host,
            port,
            type=socket.SOCK_STREAM,
        )
        addresses = [
            info[4][0]
            for info in infos
            if isinstance(info[4][0], str)
        ]
        if not addresses:
            return cdp_url
        selected = next(
            (address for address in addresses if ":" not in address),
            addresses[0],
        )
        rendered_host = f"[{selected}]" if ":" in selected else selected
        netloc = rendered_host
        if parsed.port is not None:
            netloc = f"{rendered_host}:{parsed.port}"
        if parsed.username is not None:
            credentials = parsed.username
            if parsed.password is not None:
                credentials += f":{parsed.password}"
            netloc = f"{credentials}@{netloc}"
        return urlunsplit(
            (parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment)
        )
    except (OSError, ValueError, UnicodeError):
        return cdp_url


class BrowserCapability(AbstractCapability[str]):
    """Mount PlaywrightBrowser lazily with admission control and hard cleanup."""

    def __init__(
        self,
        *,
        runtime: Any,
        admission: BrowserAdmissionController,
        cdp_url: str,
        action_timeout_ms: int,
        session_max_seconds: int,
        browser: PlaywrightBrowser[str] | None = None,
        state: BrowserRunState | None = None,
    ) -> None:
        self.id = "browser"
        self.description = BROWSER_CAPABILITY_DESCRIPTION
        self.defer_loading = False
        self._runtime = runtime
        self._admission = admission
        self._cdp_url = cdp_url
        self._action_timeout_ms = action_timeout_ms
        self._session_max_seconds = session_max_seconds
        self._browser = browser
        self._state = state

    async def for_run(self, ctx: RunContext[str]) -> AbstractCapability[str]:
        from openctopus_server.services.system_config import load_web_fetch_policy

        run = self._runtime._agent_runs.get(ctx.deps)
        if run is None or run.turn.tool_profile != "owner_full":
            return _DisabledBrowserCapability()
        if not getattr(run, "browser_enabled", False):
            return _DisabledBrowserCapability()
        try:
            ssrf_policy = await load_web_fetch_policy(self._runtime.engine)
        except Exception:
            return _DisabledBrowserCapability()
        policy = build_browser_egress_policy(ssrf_policy)
        cdp_url = await resolve_browser_cdp_url(self._cdp_url)
        browser = PlaywrightBrowser[str](
            cdp_url=cdp_url,
            policy=policy,
            action_timeout_ms=self._action_timeout_ms,
            navigation_timeout_ms=self._action_timeout_ms,
            auto_install_chromium=False,
        )
        state = BrowserRunState(
            admission=self._admission,
            user_id=run.user_id,
            max_session_seconds=self._session_max_seconds,
            session=browser._session,
            active=bool(getattr(run, "browser_preloaded", False)),
        )
        return BrowserCapability(
            runtime=self._runtime,
            admission=self._admission,
            cdp_url=self._cdp_url,
            action_timeout_ms=self._action_timeout_ms,
            session_max_seconds=self._session_max_seconds,
            browser=browser,
            state=state,
        )

    def get_toolset(self) -> AbstractToolset[str] | None:
        if self._browser is None or self._state is None:
            return None
        browser = self._browser
        state = self._state

        async def load_browser(ctx: RunContext[str]) -> str:
            """Load the cloud browser tools for this conversation."""
            if state.expired or state._closed:
                raise ToolFailed(BROWSER_SESSION_TIMEOUT_MESSAGE)
            state.activate()
            instructions = browser.get_instructions()
            rendered = instructions(ctx) if callable(instructions) else instructions
            return (
                "Cloud browser loaded. The browser tools are now available.\n\n"
                f"{rendered or ''}"
            ).strip()

        loader: AbstractToolset[str] = FunctionToolset(
            [load_browser],
            id="oo-browser-loader",
        )
        gate = _BrowserGateToolset(wrapped=browser.get_toolset(), state=state)
        return CombinedToolset([loader, gate])

    def get_instructions(self) -> Any:
        def instructions(ctx: RunContext[str]) -> str | None:
            state = self._state
            browser = self._browser
            if state is None or browser is None or not state.active:
                return None
            render = browser.get_instructions()
            if callable(render):
                return render(ctx)
            return render

        return instructions

    async def wrap_run(
        self,
        ctx: RunContext[str],
        *,
        handler: Callable[[], Awaitable[Any]],
    ) -> Any:
        if self._browser is None or self._state is None:
            return await handler()
        session = self._browser._session
        session.tracer = ctx.tracer
        try:
            async with session:
                return await handler()
        finally:
            await self._state.aclose()


__all__ = [
    "BROWSER_BUSY_MESSAGE",
    "BROWSER_CAPABILITY_DESCRIPTION",
    "BROWSER_NOT_LOADED_MESSAGE",
    "BROWSER_SESSION_TIMEOUT_MESSAGE",
    "BrowserAdmissionController",
    "BrowserAdmissionLease",
    "BrowserBusyError",
    "BrowserCapability",
    "BrowserRunState",
    "INTERNAL_BROWSER_BLOCKED_HOSTS",
    "ServerBrowserEgressPolicy",
    "build_browser_egress_policy",
    "resolve_browser_cdp_url",
]
