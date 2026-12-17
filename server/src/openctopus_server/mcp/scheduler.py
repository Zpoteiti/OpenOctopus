"""Process-wide bounded Server MCP admission counters (immediate admit_now)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from enum import Enum, StrEnum
from types import MappingProxyType
from typing import Protocol
from uuid import UUID

from openctopus_server.async_utils import await_future_cancellation_safe

GLOBAL_MAX_RESERVED = 64
PER_USER_MAX_RESERVED = 16
PUBLIC_DEADLINE_SECONDS = 60.0


class AdmissionClock(Protocol):
    """The small clock surface needed for deterministic admission deadlines."""

    def now(self) -> float: ...

    async def sleep_until(self, deadline: float) -> None: ...


class EventLoopAdmissionClock:
    def now(self) -> float:
        return asyncio.get_running_loop().time()

    async def sleep_until(self, deadline: float) -> None:
        delay = deadline - self.now()
        if delay > 0:
            await asyncio.sleep(delay)


class AdmissionFailure(StrEnum):
    BUSY = "busy"
    UNAVAILABLE = "unavailable"


class ServerMcpAdmissionError(RuntimeError):
    code: AdmissionFailure


class ServerMcpBusyError(ServerMcpAdmissionError):
    code = AdmissionFailure.BUSY

    def __init__(self) -> None:
        super().__init__("server MCP admission is busy")


class ServerMcpUnavailableError(ServerMcpAdmissionError):
    code = AdmissionFailure.UNAVAILABLE

    def __init__(self) -> None:
        super().__init__("server MCP runtime is unavailable")


def _validate_runtime_limit(max_concurrent_calls: int) -> None:
    if isinstance(max_concurrent_calls, bool) or not 1 <= max_concurrent_calls <= 32:
        raise ValueError("max_concurrent_calls must be an integer in 1..32")


class _LeasePhase(Enum):
    ACTIVE = "active"
    DRAINING = "draining"
    RELEASED = "released"


@dataclass(frozen=True, slots=True)
class CoordinatorSnapshot:
    active: int
    draining: int
    reserved: int
    reserved_by_user: Mapping[UUID, int]


@dataclass(frozen=True, slots=True)
class IssuedAdmission:
    invocation: object
    lease: AdmissionLease
    enqueued_at: float
    issued_at: float
    public_deadline: float

    def remaining_public_seconds(self, now: float) -> float:
        return max(0.0, self.public_deadline - now)


class AdmissionLease:
    """One atomic runtime/global/user reservation.

    Remote invocations call ``mark_draining`` at their public timeout and keep
    this lease until the late result is consumed or the generation is closed.
    """

    __slots__ = ("_coordinator", "_phase", "_runtime", "_user_id")

    def __init__(
        self,
        coordinator: ServerMcpCoordinator,
        runtime: RuntimeAdmission,
        user_id: UUID,
    ) -> None:
        self._coordinator = coordinator
        self._runtime = runtime
        self._user_id = user_id
        self._phase = _LeasePhase.ACTIVE

    @property
    def active(self) -> bool:
        return self._phase is _LeasePhase.ACTIVE

    @property
    def draining(self) -> bool:
        return self._phase is _LeasePhase.DRAINING

    @property
    def released(self) -> bool:
        return self._phase is _LeasePhase.RELEASED

    async def mark_draining(self) -> None:
        await _finish_cancellation_safely(self._coordinator._mark_draining(self))

    async def aclose(self) -> None:
        await _finish_cancellation_safely(self._coordinator._release(self))

    async def __aenter__(self) -> AdmissionLease:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()


async def _finish_cancellation_safely[T](awaitable: Awaitable[T]) -> T:
    task = asyncio.ensure_future(awaitable)
    return await await_future_cancellation_safe(task)


class ServerMcpCoordinator:
    """Atomically owns all process-wide Server MCP admission counters."""

    def __init__(
        self,
        *,
        clock: AdmissionClock | None = None,
        global_max_reserved: int = GLOBAL_MAX_RESERVED,
        per_user_max_reserved: int = PER_USER_MAX_RESERVED,
    ) -> None:
        if (
            global_max_reserved < 1
            or per_user_max_reserved < 1
            or per_user_max_reserved > global_max_reserved
        ):
            raise ValueError(
                "Server MCP reservation limits must satisfy 1 <= per-user <= global"
            )
        self.clock = clock or EventLoopAdmissionClock()
        self._global_max_reserved = global_max_reserved
        self._per_user_max_reserved = per_user_max_reserved
        self._lock = asyncio.Lock()
        self._active = 0
        self._draining = 0
        self._reserved_by_user: dict[UUID, int] = {}
        self._slots: set[RuntimeAdmission] = set()
        self._closed = False

    def create_runtime(self, *, max_concurrent_calls: int) -> RuntimeAdmission:
        _validate_runtime_limit(max_concurrent_calls)
        runtime = RuntimeAdmission(
            coordinator=self,
            max_concurrent_calls=max_concurrent_calls,
            accepting=not self._closed,
        )
        if not self._closed:
            self._slots.add(runtime)
        return runtime

    def snapshot(self) -> CoordinatorSnapshot:
        return CoordinatorSnapshot(
            active=self._active,
            draining=self._draining,
            reserved=self._active + self._draining,
            reserved_by_user=MappingProxyType(dict(self._reserved_by_user)),
        )

    async def close(self) -> None:
        async with self._lock:
            if self._closed:
                return
            self._closed = True
            for runtime in tuple(self._slots):
                runtime._accepting = False
            self._slots.clear()

    def _can_reserve_for_user_locked(self, user_id: UUID) -> bool:
        return self._reserved_by_user.get(user_id, 0) < self._per_user_max_reserved

    def _reserve_locked(self, runtime: RuntimeAdmission, user_id: UUID) -> AdmissionLease:
        self._active += 1
        self._reserved_by_user[user_id] = self._reserved_by_user.get(user_id, 0) + 1
        runtime._active_count += 1
        return AdmissionLease(self, runtime, user_id)

    def _rollback_start_locked(self, lease: AdmissionLease) -> None:
        self._release_counters_locked(lease)

    def _release_counters_locked(self, lease: AdmissionLease) -> None:
        if lease._phase is _LeasePhase.RELEASED:
            return
        if lease._phase is _LeasePhase.ACTIVE:
            self._active -= 1
            lease._runtime._active_count -= 1
        else:
            self._draining -= 1
            lease._runtime._draining_count -= 1
        current = self._reserved_by_user[lease._user_id]
        if current == 1:
            del self._reserved_by_user[lease._user_id]
        else:
            self._reserved_by_user[lease._user_id] = current - 1
        lease._phase = _LeasePhase.RELEASED

    async def _mark_draining(self, lease: AdmissionLease) -> None:
        async with self._lock:
            if lease._phase is not _LeasePhase.ACTIVE:
                return
            self._active -= 1
            self._draining += 1
            lease._runtime._active_count -= 1
            lease._runtime._draining_count += 1
            lease._phase = _LeasePhase.DRAINING

    async def _release(self, lease: AdmissionLease) -> None:
        async with self._lock:
            if lease._phase is _LeasePhase.RELEASED:
                return
            self._release_counters_locked(lease)


class RuntimeAdmission:
    """One generation's bounded active and draining call reservation counters."""

    def __init__(
        self,
        *,
        coordinator: ServerMcpCoordinator,
        max_concurrent_calls: int,
        accepting: bool,
    ) -> None:
        self._coordinator = coordinator
        self.max_concurrent_calls = max_concurrent_calls
        self._accepting = accepting
        self._active_count = 0
        self._draining_count = 0

    @property
    def accepting(self) -> bool:
        return self._accepting

    @property
    def active_count(self) -> int:
        return self._active_count

    @property
    def draining_count(self) -> int:
        return self._draining_count

    @property
    def reserved_count(self) -> int:
        return self._active_count + self._draining_count

    async def admit_now(
        self,
        user_id: UUID,
        start: Callable[[AdmissionLease], object],
    ) -> IssuedAdmission:
        """Issue a call immediately or reject it without queueing."""

        async with self._coordinator._lock:
            if not self._accepting or self._coordinator._closed:
                raise ServerMcpUnavailableError
            if (
                self.reserved_count >= self.max_concurrent_calls
                or self._coordinator._active + self._coordinator._draining
                >= self._coordinator._global_max_reserved
                or not self._coordinator._can_reserve_for_user_locked(user_id)
            ):
                raise ServerMcpBusyError
            lease = self._coordinator._reserve_locked(self, user_id)
            now = self._coordinator.clock.now()
            try:
                invocation = start(lease)
            except BaseException:
                self._coordinator._rollback_start_locked(lease)
                raise
            return IssuedAdmission(invocation, lease, now, now, now + PUBLIC_DEADLINE_SECONDS)

    async def retire(self) -> None:
        async with self._coordinator._lock:
            if not self._accepting:
                return
            self._accepting = False
            self._coordinator._slots.discard(self)
