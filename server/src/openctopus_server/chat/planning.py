"""Adapt OpenOctopus' SQLAlchemy engine for the harness PostgreSQL plan store."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import cast
from uuid import UUID

from pydantic_ai_harness.planning import PostgresConnection, PostgresPlanStore
from sqlalchemy.ext.asyncio import AsyncEngine

PLAN_TABLE = "agent_plans"


class PlanningDatabase:
    """Expose the shared SQLAlchemy AsyncEngine as a PostgresPool for Planning."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[PostgresConnection]:
        async with self.engine.connect() as sa_conn:
            raw = await sa_conn.get_raw_connection()
            yield cast(PostgresConnection, raw.driver_connection)

    def store_for_session(self, session_id: UUID) -> PostgresPlanStore:
        return PostgresPlanStore(
            self,
            session=str(session_id),
            table=PLAN_TABLE,
        )
