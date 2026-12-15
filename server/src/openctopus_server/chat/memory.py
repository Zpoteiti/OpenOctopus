"""Connection ownership and authenticated paths for the official memory store."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any, cast
from uuid import UUID

from pydantic_ai_harness.memory import PostgresConnection, PostgresMemoryStore
from sqlalchemy.ext.asyncio import AsyncEngine

from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import WorkspaceError

MEMORY_MAX_CHARS = 65_536


def _validate_memory_relative_path(path: str) -> None:
    if any(
        ".." in part
        or part == "."
        or re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", part) is None
        for part in path.split("/")
    ):
        raise ValueError("Invalid memory path")


def memory_path(user_id: UUID, path: str = "MEMORY.md") -> str:
    # Namespace is always supplied by authentication, never by model arguments.
    _validate_memory_relative_path(path)
    return f"{user_id}/main/{path}"


def channel_memory_path(binding_id: UUID, path: str = "MEMORY.md") -> str:
    # Channel namespace uses "/" instead of ":" because harness validates [A-Za-z0-9_.-] per segment.
    _validate_memory_relative_path(path)
    return f"channel/{binding_id}/main/{path}"


class MemoryDatabase:
    """Adapts the application's single SQLAlchemy AsyncEngine for PostgresMemoryStore.

    Avoids creating a second asyncpg pool and prevents dual-pool lock inversion
    by executing owner-lock checks and memory store SQL on the exact same
    borrowed asyncpg connection and transaction.
    """

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self._bound_connection: ContextVar[PostgresConnection | None] = ContextVar(
            f"memory_connection_{id(self)}", default=None
        )
        self.store = OwnedMemoryStore(self)

    async def purge(self, user_id: UUID) -> None:
        await self._purge_prefix(f"{user_id}/")

    async def purge_channel(self, binding_id: UUID) -> None:
        await self._purge_prefix(f"channel/{binding_id}/")

    async def _purge_prefix(self, prefix: str) -> None:
        # Deletion uses the official CAS API after the owner lock has excluded
        # concurrent writers. Operation receipts contain no note text.
        store = PostgresMemoryStore(self)
        while paths := await store.list_paths(prefix, limit=100):
            for path in paths:
                note = await store.read(path, max_chars=1)
                if note is not None:
                    await store.delete(path, expected_version=note.version)

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[PostgresConnection]:
        bound = self._bound_connection.get()
        if bound is not None:
            yield bound
            return
        async with self.engine.connect() as sa_conn:
            raw = await sa_conn.get_raw_connection()
            yield cast(PostgresConnection, raw.driver_connection)

    async def close(self) -> None:
        # Pool ownership belongs to the shared SQLAlchemy AsyncEngine.
        return None


class OwnedMemoryStore(PostgresMemoryStore):
    """Keep account and channel deletion atomic with respect to notebook operations."""

    def __init__(self, database: MemoryDatabase) -> None:
        super().__init__(database)
        self.database = database

    @asynccontextmanager
    async def owner(self, path: str) -> AsyncIterator[None]:
        await self._ensure_schema()
        parts = path.split("/")
        async with self.database.engine.connect() as sa_conn:
            raw = await sa_conn.get_raw_connection()
            driver_conn: Any = raw.driver_connection
            async with driver_conn.transaction():
                if len(parts) >= 2 and parts[0] == "channel":
                    binding_id = UUID(parts[1])
                    row = await driver_conn.fetchval(
                        "SELECT id FROM channel_bindings WHERE id = $1 FOR KEY SHARE",
                        binding_id,
                    )
                    if row is None:
                        raise WorkspaceError(
                            ErrorCode.NOT_FOUND,
                            "Channel memory owner no longer exists",
                        )
                else:
                    owner_id = UUID(parts[0])
                    row = await driver_conn.fetchval(
                        "SELECT id FROM users WHERE id = $1 FOR KEY SHARE",
                        owner_id,
                    )
                    if row is None:
                        raise WorkspaceError(ErrorCode.NOT_FOUND, "Memory owner no longer exists")
                token = self.database._bound_connection.set(cast(PostgresConnection, driver_conn))
                try:
                    yield
                finally:
                    self.database._bound_connection.reset(token)

    async def read(self, path: str, **kwargs: Any) -> Any:
        async with self.owner(path):
            return await super().read(path, **kwargs)

    async def write(self, path: str, content: str, **kwargs: Any) -> Any:
        async with self.owner(path):
            return await super().write(path, content, **kwargs)

    async def delete(self, path: str, **kwargs: Any) -> Any:
        async with self.owner(path):
            return await super().delete(path, **kwargs)

    async def list_paths(self, prefix: str = "", **kwargs: Any) -> list[str]:
        async with self.owner(prefix):
            return await super().list_paths(prefix, **kwargs)

    async def search(self, prefix: str, query: str, **kwargs: Any) -> Any:
        async with self.owner(prefix):
            return await super().search(prefix, query, **kwargs)
