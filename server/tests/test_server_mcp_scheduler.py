from __future__ import annotations

import asyncio
from collections.abc import Callable
from uuid import UUID

import pytest

from openctopus_server.mcp.scheduler import (
    GLOBAL_MAX_RESERVED,
    PER_USER_MAX_RESERVED,
    PUBLIC_DEADLINE_SECONDS,
    AdmissionClock,
    AdmissionLease,
    IssuedAdmission,
    RuntimeAdmission,
    ServerMcpBusyError,
    ServerMcpCoordinator,
    ServerMcpUnavailableError,
)

_USER_A = UUID("01890f7c-bb80-7000-8000-000000000001")
_USER_B = UUID("01890f7c-bb80-7000-8000-000000000002")
_USER_C = UUID("01890f7c-bb80-7000-8000-000000000003")


class FatalStart(BaseException):
    pass


class FakeClock(AdmissionClock):
    def __init__(self) -> None:
        self.current = 0.0
        self._sleepers: list[tuple[float, asyncio.Future[None]]] = []

    def now(self) -> float:
        return self.current

    async def sleep_until(self, deadline: float) -> None:
        if deadline <= self.current:
            return
        future = asyncio.get_running_loop().create_future()
        item = (deadline, future)
        self._sleepers.append(item)
        try:
            await future
        finally:
            if item in self._sleepers:
                self._sleepers.remove(item)

    def advance(self, seconds: float) -> None:
        self.current += seconds
        for deadline, future in tuple(self._sleepers):
            if deadline <= self.current and not future.done():
                future.set_result(None)


def _start_recorder(started: list[str], label: str) -> Callable[[AdmissionLease], object]:
    def start(_lease: AdmissionLease) -> object:
        started.append(label)
        return label

    return start


async def _issue(
    runtime: RuntimeAdmission,
    user_id: UUID,
    started: list[str],
    label: str,
) -> IssuedAdmission:
    return await runtime.admit_now(user_id, _start_recorder(started, label))


def test_fixed_limits_and_runtime_validation() -> None:
    assert GLOBAL_MAX_RESERVED == 64
    assert PER_USER_MAX_RESERVED == 16
    assert PUBLIC_DEADLINE_SECONDS == 60.0

    coordinator = ServerMcpCoordinator(clock=FakeClock())
    with pytest.raises(ValueError, match="1..32"):
        coordinator.create_runtime(max_concurrent_calls=0)
    with pytest.raises(ValueError, match="1..32"):
        coordinator.create_runtime(max_concurrent_calls=33)
    with pytest.raises(ValueError, match="1..32"):
        coordinator.create_runtime(max_concurrent_calls=True)


async def test_admit_now_enforces_runtime_capacity_and_releases_on_close() -> None:
    coordinator = ServerMcpCoordinator(clock=FakeClock())
    runtime = coordinator.create_runtime(max_concurrent_calls=1)
    started: list[str] = []
    holder = await _issue(runtime, _USER_A, started, "holder")

    with pytest.raises(ServerMcpBusyError):
        await _issue(runtime, _USER_B, started, "overflow")
    assert started == ["holder"]

    await holder.lease.aclose()
    next_call = await _issue(runtime, _USER_B, started, "next")
    assert started == ["holder", "next"]
    await next_call.lease.aclose()


async def test_retire_rejects_new_calls_and_keeps_active_reservations() -> None:
    coordinator = ServerMcpCoordinator(clock=FakeClock())
    runtime = coordinator.create_runtime(max_concurrent_calls=2)
    started: list[str] = []
    holder = await _issue(runtime, _USER_A, started, "holder")

    await runtime.retire()

    with pytest.raises(ServerMcpUnavailableError):
        await _issue(runtime, _USER_B, started, "new")
    assert runtime.reserved_count == 1
    assert coordinator.snapshot().reserved == 1

    await holder.lease.aclose()
    assert runtime.reserved_count == 0
    assert coordinator.snapshot().reserved == 0


async def test_one_user_cap_is_atomic_across_runtimes() -> None:
    coordinator = ServerMcpCoordinator(clock=FakeClock())
    runtimes = [coordinator.create_runtime(max_concurrent_calls=4) for _ in range(5)]
    started: list[str] = []

    leases = [
        await _issue(runtimes[index], _USER_A, started, f"r-{index}")
        for index in range(4)
        for _ in range(4)
    ]
    assert len(started) == PER_USER_MAX_RESERVED
    assert coordinator.snapshot().reserved_by_user == {_USER_A: PER_USER_MAX_RESERVED}

    with pytest.raises(ServerMcpBusyError):
        await _issue(runtimes[4], _USER_A, started, "overflow")

    await leases[0].lease.aclose()
    replacement = await _issue(runtimes[0], _USER_A, started, "replacement")
    await replacement.lease.aclose()
    for item in leases[1:]:
        await item.lease.aclose()


async def test_global_cap_applies_across_runtimes() -> None:
    coordinator = ServerMcpCoordinator(clock=FakeClock())
    first = coordinator.create_runtime(max_concurrent_calls=32)
    second = coordinator.create_runtime(max_concurrent_calls=32)
    third = coordinator.create_runtime(max_concurrent_calls=1)
    started: list[str] = []
    holders = []
    for index in range(GLOBAL_MAX_RESERVED):
        user_id = UUID(int=100 + index)
        target = first if index < 32 else second
        holders.append(await _issue(target, user_id, started, f"holder-{index}"))

    assert coordinator.snapshot().reserved == GLOBAL_MAX_RESERVED
    with pytest.raises(ServerMcpBusyError):
        await _issue(third, _USER_C, started, "overflow")

    await holders[0].lease.aclose()
    peer = await _issue(third, _USER_C, started, "peer")
    assert started[-1] == "peer"
    assert coordinator.snapshot().reserved == GLOBAL_MAX_RESERVED

    await peer.lease.aclose()
    for holder in holders[1:]:
        await holder.lease.aclose()


async def test_five_hundred_call_pressure_bounds_active_permits() -> None:
    coordinator = ServerMcpCoordinator(clock=FakeClock())
    runtime = coordinator.create_runtime(max_concurrent_calls=8)
    started: list[str] = []

    async def attempt(index: int) -> IssuedAdmission | None:
        try:
            return await runtime.admit_now(
                UUID(int=1_000 + index),
                _start_recorder(started, f"call-{index}"),
            )
        except ServerMcpBusyError:
            return None

    results = await asyncio.gather(*(attempt(index) for index in range(500)))
    issued = [item for item in results if item is not None]
    assert len(issued) == 8
    assert sum(item is None for item in results) == 492
    assert runtime.reserved_count == 8

    for call in issued:
        await call.lease.aclose()
    assert runtime.reserved_count == 0


async def test_remote_drain_keeps_all_permits_until_the_lease_is_closed() -> None:
    coordinator = ServerMcpCoordinator(clock=FakeClock())
    runtime = coordinator.create_runtime(max_concurrent_calls=1)
    started: list[str] = []
    issued = await _issue(runtime, _USER_A, started, "remote")

    await issued.lease.mark_draining()

    assert runtime.active_count == 0
    assert runtime.draining_count == 1
    assert runtime.reserved_count == 1
    assert coordinator.snapshot().draining == 1
    with pytest.raises(ServerMcpBusyError):
        await _issue(runtime, _USER_B, started, "while-draining")

    await issued.lease.aclose()
    after_drain = await _issue(runtime, _USER_B, started, "after-drain")
    assert started == ["remote", "after-drain"]
    assert runtime.draining_count == 0
    await after_drain.lease.aclose()


async def test_start_failure_rolls_back_all_counters() -> None:
    coordinator = ServerMcpCoordinator(clock=FakeClock())
    runtime = coordinator.create_runtime(max_concurrent_calls=1)

    def fail(_lease: AdmissionLease) -> object:
        raise RuntimeError("start failed")

    with pytest.raises(RuntimeError, match="start failed"):
        await runtime.admit_now(_USER_A, fail)
    assert runtime.reserved_count == 0
    assert coordinator.snapshot().reserved == 0

    started: list[str] = []
    next_call = await _issue(runtime, _USER_B, started, "next")
    assert started == ["next"]
    await next_call.lease.aclose()


@pytest.mark.parametrize(
    "error",
    [SystemExit(7), FatalStart("fatal start")],
    ids=["system-exit", "custom-base-exception"],
)
async def test_start_base_exception_rolls_back_every_reservation(
    error: BaseException,
) -> None:
    coordinator = ServerMcpCoordinator(clock=FakeClock())
    runtime = coordinator.create_runtime(max_concurrent_calls=1)

    def fail(_lease: AdmissionLease) -> object:
        raise error

    with pytest.raises(type(error)) as raised:
        await runtime.admit_now(_USER_A, fail)

    assert raised.value is error
    assert runtime.reserved_count == 0
    assert coordinator.snapshot().reserved == 0

    started: list[str] = []
    next_call = await _issue(runtime, _USER_B, started, "next")
    await next_call.lease.aclose()


async def test_repeated_cancellation_waits_for_lease_release_before_propagating() -> None:
    coordinator = ServerMcpCoordinator(clock=FakeClock())
    runtime = coordinator.create_runtime(max_concurrent_calls=1)
    started: list[str] = []
    issued = await _issue(runtime, _USER_A, started, "issued")

    await coordinator._lock.acquire()
    close_task = asyncio.create_task(issued.lease.aclose())
    try:
        await asyncio.sleep(0)
        close_task.cancel()
        await asyncio.sleep(0)
        close_task.cancel()
        await asyncio.sleep(0)

        assert close_task.done() is False
        assert coordinator.snapshot().reserved == 1
    finally:
        coordinator._lock.release()

    with pytest.raises(asyncio.CancelledError):
        await close_task
    assert runtime.reserved_count == 0
    assert coordinator.snapshot().reserved == 0


async def test_coordinator_honors_configured_reservation_limits() -> None:
    with pytest.raises(ValueError, match="per-user"):
        ServerMcpCoordinator(global_max_reserved=4, per_user_max_reserved=5)

    coordinator = ServerMcpCoordinator(
        clock=FakeClock(), global_max_reserved=8, per_user_max_reserved=2
    )
    runtime = coordinator.create_runtime(max_concurrent_calls=8)
    started: list[str] = []
    leases = [
        await _issue(runtime, _USER_A, started, f"a-{index}") for index in range(2)
    ]
    with pytest.raises(ServerMcpBusyError):
        await _issue(runtime, _USER_A, started, "a-overflow")

    for index in range(6):
        leases.append(
            await _issue(runtime, UUID(int=300 + index), started, f"other-{index}")
        )
    assert coordinator.snapshot().reserved == 8
    with pytest.raises(ServerMcpBusyError):
        await _issue(runtime, _USER_B, started, "global-overflow")

    for item in leases:
        await item.lease.aclose()
