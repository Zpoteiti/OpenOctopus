"""Alembic migration tests against the real PG17 + pgvector instance.

Verifies the full idempotent cycle ``upgrade head -> downgrade base -> upgrade
head`` and the shape of the resulting schema (pgvector extension, composite
primary key on session_members, vector column on memory_items).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import create_async_engine

from ovo_server.core.config import Settings

SERVER_DIR = Path(__file__).resolve().parents[1]

CORE_TABLES = {
    "users",
    "user_model_configs",
    "sessions",
    "session_members",
    "devices",
    "api_tokens",
    "audit_logs",
    "memory_items",
}


def _alembic(*args: str) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=SERVER_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, f"alembic {' '.join(args)} failed:\n{result.stderr}"
    return result


async def _table_names(url: str) -> set[str]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:

            def _names(sync_conn: object) -> list[str]:
                return inspect(sync_conn).get_table_names(schema="public")

            return set(await conn.run_sync(_names))
    finally:
        await engine.dispose()


async def test_alembic_roundtrip_is_idempotent(settings: Settings) -> None:
    """upgrade head -> downgrade base -> upgrade head, all green."""
    _alembic("upgrade", "head")
    _alembic("downgrade", "base")

    names_mid = await _table_names(settings.database_url)
    assert CORE_TABLES.isdisjoint(names_mid), "tables survived downgrade base"

    _alembic("upgrade", "head")
    names = await _table_names(settings.database_url)
    assert names >= CORE_TABLES, f"missing tables after re-upgrade: {CORE_TABLES - names}"


async def test_schema_shape(settings: Settings) -> None:
    """pgvector extension, composite PK and vector column are all present."""
    _alembic("upgrade", "head")

    engine = create_async_engine(settings.database_url)
    try:
        async with engine.connect() as conn:
            # pgvector extension exists
            result = await conn.exec_driver_sql(
                "SELECT extname FROM pg_extension WHERE extname = 'vector'"
            )
            assert len(result.fetchall()) == 1, "pgvector extension missing"

            # memory_items.embedding is a real vector column
            result = await conn.exec_driver_sql(
                "SELECT atttypid::regtype::text FROM pg_attribute "
                "WHERE attrelid = 'memory_items'::regclass AND attname = 'embedding'"
            )
            row = result.fetchone()
            assert row is not None and row[0] == "vector", (
                f"embedding column type is {row[0] if row else None!r}, expected 'vector'"
            )
    finally:
        await engine.dispose()

    def _pk_columns(sync_conn: object) -> list[str]:
        inspector = inspect(sync_conn)
        constraint = inspector.get_pk_constraint("session_members")
        return list(constraint["constrained_columns"])

    engine = create_async_engine(settings.database_url)
    try:
        async with engine.connect() as conn:
            pk_columns = await conn.run_sync(_pk_columns)
    finally:
        await engine.dispose()

    assert pk_columns == ["session_id", "user_id"], (
        f"session_members PK columns are {pk_columns}"
    )
