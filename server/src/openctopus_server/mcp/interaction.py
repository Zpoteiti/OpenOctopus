"""URL-only MCP interaction with a separate, bounded human response deadline."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastmcp import Client
from fastmcp.client.transports import ClientTransport
from mcp import ClientSession, types


class UrlClientSession(ClientSession):
    def _build_capabilities(self, version: str) -> types.ClientCapabilities:
        capabilities = super()._build_capabilities(version)
        if capabilities.elicitation is not None:
            capabilities.elicitation.form = None
        return capabilities


class InteractiveSession:
    """Use the SDK continuation driver for modern in-band input requests."""

    def __init__(self, client: Client[ClientTransport]) -> None:
        self.client = client

    def __getattr__(self, name: str) -> Any:
        return getattr(self.client.session, name)

    async def send_request(
        self, request: types.ClientRequest, result_type: type[types.CallToolResult]
    ) -> types.CallToolResult:
        if not isinstance(request, types.CallToolRequest):
            raise TypeError("Expected a tool call")
        return await self.client.call_tool_mcp(request.params.name, request.params.arguments or {})

    async def read_resource(self, uri: str) -> types.ReadResourceResult:
        return await self.client.read_resource_mcp(uri)

    async def get_prompt(
        self, name: str, arguments: dict[str, str] | None = None
    ) -> types.GetPromptResult:
        return await self.client.get_prompt_mcp(name, arguments)


class InteractiveClient:
    def __init__(self, client: Client[ClientTransport]) -> None:
        self.client = client
        self.session = InteractiveSession(client)
        self.transport = client.transport

    async def __aenter__(self) -> object:
        return await self.client.__aenter__()  # type: ignore[no-untyped-call]

    async def close(self) -> None:
        await self.client.close()  # type: ignore[no-untyped-call]


class InteractionBudget:
    def __init__(self) -> None:
        self._deadlines: dict[asyncio.Timeout, float] = {}
        self._interaction = asyncio.Lock()
        self._allowed = 0
        self._changed = asyncio.Event()
        self._spent = 0.0

    def _notify(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    @asynccontextmanager
    async def interactive(self) -> AsyncIterator[None]:
        self._allowed += 1
        try:
            yield
        finally:
            self._allowed -= 1

    async def wait_until(
        self, deadline: float, sleep_until: Callable[[float], Awaitable[None]]
    ) -> None:
        initial = self._spent
        while True:
            changed = self._changed
            if self._interaction.locked():
                await changed.wait()
                continue
            spent = self._spent
            timer = asyncio.ensure_future(sleep_until(deadline + spent - initial))
            signal = asyncio.create_task(changed.wait())
            try:
                done, _ = await asyncio.wait({timer, signal}, return_when=asyncio.FIRST_COMPLETED)
                if timer in done and not self._interaction.locked() and spent == self._spent:
                    return
            finally:
                timer.cancel()
                signal.cancel()
                await asyncio.gather(timer, signal, return_exceptions=True)

    @asynccontextmanager
    async def deadline(self, seconds: float, *, interactive: bool = False) -> AsyncIterator[None]:
        async with asyncio.timeout(None if self._interaction.locked() else seconds) as deadline:
            self._deadlines[deadline] = seconds
            self._allowed += int(interactive)
            try:
                yield
            finally:
                self._allowed -= int(interactive)
                self._deadlines.pop(deadline, None)

    @asynccontextmanager
    async def wait_for_user(self) -> AsyncIterator[None]:
        if not self._allowed:
            raise RuntimeError("Start a connection check or tool request before signing in")
        async with asyncio.timeout(600), self._interaction:
            started = asyncio.get_running_loop().time()
            self._notify()
            now = started
            for deadline in self._deadlines:
                expires = deadline.when()
                if expires is not None:
                    self._deadlines[deadline] = max(0, expires - now)
                    deadline.reschedule(None)
            try:
                yield
            finally:
                now = asyncio.get_running_loop().time()
                for deadline, remaining in self._deadlines.items():
                    deadline.reschedule(now + remaining)
                self._spent += now - started
                asyncio.get_running_loop().call_soon(self._notify)
