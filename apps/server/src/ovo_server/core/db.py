"""Async PostgreSQL foundation: engine, session factory, LangGraph checkpointer.

Two independent, stateless connection pools are owned per process:

1. ``asyncpg`` via a SQLAlchemy async engine — business data (Alembic tables).
2. ``psycopg`` via ``AsyncConnectionPool`` — LangGraph ``AsyncPostgresSaver``
   checkpoints (the saver speaks psycopg, not asyncpg).

Zero in-process state: any replica can start, crash or scale independently.
"""

from __future__ import annotations

import logging
from typing import Any, cast

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from ovo_server.core.config import Settings

logger = logging.getLogger(__name__)

_CONNECT_TIMEOUT_SECONDS = 30.0


class Database:
    """Lifecycle owner for the async engine, session factory and checkpointer."""

    def __init__(
        self,
        engine: AsyncEngine,
        session_factory: async_sessionmaker[AsyncSession],
        saver: AsyncPostgresSaver,
        saver_pool: AsyncConnectionPool[AsyncConnection[dict[str, Any]]],
    ) -> None:
        self._engine = engine
        self._session_factory = session_factory
        self._saver = saver
        self._saver_pool = saver_pool

    @classmethod
    async def connect(cls, settings: Settings) -> Database:
        """Build the engine, open the checkpoint pool and run saver ``setup()``."""
        engine = create_async_engine(
            settings.database_url,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_recycle=settings.db_pool_recycle_seconds,
            pool_pre_ping=True,
        )
        session_factory = async_sessionmaker(
            bind=engine, expire_on_commit=False, autoflush=False
        )

        saver_pool = cast(
            AsyncConnectionPool[AsyncConnection[dict[str, Any]]],
            AsyncConnectionPool(
                conninfo=settings.psycopg_dsn,
                open=False,
                min_size=1,
                max_size=settings.db_pool_size,
                kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
                timeout=_CONNECT_TIMEOUT_SECONDS,
            ),
        )
        await saver_pool.open(wait=True, timeout=_CONNECT_TIMEOUT_SECONDS)
        saver = AsyncPostgresSaver(conn=saver_pool)
        await saver.setup()  # idempotent: creates/migrates checkpoint tables
        logger.info("Database connected; LangGraph checkpoint saver ready")
        return cls(engine, session_factory, saver, saver_pool)

    @property
    def engine(self) -> AsyncEngine:
        return self._engine

    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession]:
        return self._session_factory

    @property
    def saver(self) -> AsyncPostgresSaver:
        """LangGraph ``AsyncPostgresSaver`` (pass to ``graph.compile(checkpointer=...)``)."""
        return self._saver

    def session(self) -> AsyncSession:
        """New ``AsyncSession`` (use as ``async with database.session() as s:``)."""
        return self._session_factory()

    async def check(self) -> None:
        """Readiness probe: real ``SELECT 1`` round-trip against PostgreSQL."""
        async with self._engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    async def close(self) -> None:
        """Dispose both pools; safe to call more than once."""
        try:
            await self._saver_pool.close()
        finally:
            await self._engine.dispose()
        logger.info("Database connections disposed")
