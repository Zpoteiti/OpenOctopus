from __future__ import annotations

import asyncio
from collections import deque
from typing import Protocol


class TextWebSocket(Protocol):
    async def send(self, payload: str) -> None: ...


class WriterOverflowError(RuntimeError):
    """A connection cannot retain another outbound frame safely."""


class SerializedWriter:
    """Bounded single writer for JSON text control frames on /ws/device.

    Critical control frames (pongs, errors, MCP connection results) are drained
    ahead of normal control frames so heartbeats are never delayed behind tool
    results.
    """

    _CRITICAL_MAX = 16
    _NORMAL_MAX = 64
    _NORMAL_BYTES_MAX = 32 * 1024 * 1024

    def __init__(self) -> None:
        self._critical: deque[str] = deque()
        self._normal: deque[str] = deque()
        self._normal_bytes = 0
        self._available = asyncio.Event()
        self._idle = asyncio.Event()
        self._idle.set()
        self._stopping = False

    def enqueue_critical(self, payload: str) -> None:
        if self._stopping or len(self._critical) >= self._CRITICAL_MAX:
            raise WriterOverflowError("Critical writer lane is full")
        self._critical.append(payload)
        self._idle.clear()
        self._available.set()

    def enqueue_normal(self, payload: str) -> None:
        payload_bytes = len(payload.encode("utf-8"))
        if (
            self._stopping
            or len(self._normal) >= self._NORMAL_MAX
            or self._normal_bytes + payload_bytes > self._NORMAL_BYTES_MAX
        ):
            raise WriterOverflowError("Normal writer lane is full")
        self._normal.append(payload)
        self._normal_bytes += payload_bytes
        self._idle.clear()
        self._available.set()

    def _set_idle_if_empty(self) -> None:
        if not self._critical and not self._normal:
            self._available.clear()
            self._idle.set()

    async def run(self, websocket: TextWebSocket) -> None:
        try:
            while True:
                await self._available.wait()
                while self._critical or self._normal:
                    if self._critical:
                        payload = self._critical.popleft()
                    else:
                        payload = self._normal.popleft()
                        self._normal_bytes -= len(payload.encode("utf-8"))
                    await websocket.send(payload)
                self._set_idle_if_empty()
                if self._stopping:
                    return
        except BaseException:
            self._critical.clear()
            self._normal.clear()
            self._normal_bytes = 0
            self._available.clear()
            self._idle.set()
            raise

    async def drain(self) -> None:
        await self._idle.wait()

    async def stop(self) -> None:
        self._stopping = True
        self._available.set()
        await self._idle.wait()
