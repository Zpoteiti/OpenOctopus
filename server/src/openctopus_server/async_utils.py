from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Hashable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field


@dataclass(slots=True)
class _KeyedLockEntry:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    leases: int = 0


class KeyedLockManager[K: Hashable]:
    """Ref-counted per-key asyncio.Lock pool that auto-evicts idle entries.

    Dictionary lookups and refcount updates execute synchronously without any
    intervening ``await`` points on the single asyncio event loop, so idle
    entries never leak even when waiters are cancelled before acquiring.
    """

    def __init__(self) -> None:
        self._entries: dict[K, _KeyedLockEntry] = {}

    @property
    def entry_count(self) -> int:
        return len(self._entries)

    @property
    def size(self) -> int:
        return len(self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    @asynccontextmanager
    async def hold(self, key: K) -> AsyncIterator[None]:
        entry = self._entries.get(key)
        if entry is None:
            entry = _KeyedLockEntry()
            self._entries[key] = entry
        entry.leases += 1
        acquired = False
        try:
            await entry.lock.acquire()
            acquired = True
            yield
        finally:
            if acquired:
                entry.lock.release()
            entry.leases -= 1
            if entry.leases == 0 and self._entries.get(key) is entry:
                self._entries.pop(key, None)

    @asynccontextmanager
    async def hold_many(self, keys: tuple[K, ...]) -> AsyncIterator[None]:
        ordered = sorted(set(keys), key=lambda key: (type(key).__qualname__, repr(key)))
        async with AsyncExitStack() as stack:
            for key in ordered:
                await stack.enter_async_context(self.hold(key))
            yield


async def await_future_cancellation_safe[T](future: asyncio.Future[T]) -> T:
    """Wait for a started future before propagating any caller cancellation."""
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(future)
        except asyncio.CancelledError:
            cancelled = True
            if future.done():
                break
        except BaseException:
            if not cancelled:
                raise
            break
        else:
            if cancelled:
                raise asyncio.CancelledError
            return result

    try:
        future.exception()
    except BaseException:
        pass
    raise asyncio.CancelledError


async def await_future_uninterruptible[T](future: asyncio.Future[T]) -> T:
    """Wait for a started future to finish without letting repeated cancellation interrupt it.

    Use only inside ``except asyncio.CancelledError:`` or ``finally:`` cleanup blocks
    where the caller itself re-raises cancellation after cleanup completes.
    """
    while not future.done():
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            continue
    return await future
