"""Alembic migration tests against the real PG17 + pgvector instance.

Verifies the full idempotent cycle ``upgrade head -> downgrade base -> upgrade
head`` and the shape of the resulting schema (pgvector extension, composite
primary key on session_members, vector column on memory_items).

The cycle runs against a **dedicated test database** (``ovo_migrations_test``)
so the shared application database never drops/recreates enum types — which
would otherwise invalidate asyncpg's prepared-statement type cache for every
pooled connection (``cache lookup failed for type N``).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import create_async_engine

from ovo_server.core.config import Settings

SERVER_DIR = Path(__file__).resolve().parents[1]

MIGRATIONS_DB_NAME = "ovo_migrations_test"

CORE_TABLES = {
    "users",
    "sessions",
    "session_members",
    "devices",
    "api_tokens",
    "audit_logs",
    "memory_items",
}

TEAM_TABLES = {
    "teams",
    "team_members",
    "team_invites",
}

DROPPED_TRIAL_TABLES = {
    "instance_trial_policies",
    "trial_usage_daily",
}

DEVICE_PHASE2_TABLES = {
    "device_pairing_codes",
    "device_credentials",
    "device_shares",
}

LEGACY_TABLES = {
    "user_model_configs",
    "team_model_configs",
    "device_grants",
}

AUTOMATION_TABLES = {
    "automation_jobs",
    "automation_runs",
    "inbound_webhooks",
}

STEP7_TABLES = {
    "oauth_identities",
    "auth_action_tokens",
}

V21_TABLES = {
    "org_groups",
    "org_group_members",
}


def _maintenance_url(settings: Settings) -> str:
    """asyncpg URL pointing at the ``postgres`` maintenance database."""
    base = settings.database_url.replace("postgresql+asyncpg://", "postgresql://")
    root, _, _ = base.rpartition("/")
    return root + "/postgres"


def _migrations_url(settings: Settings) -> str:
    base = settings.database_url.replace("postgresql+asyncpg://", "postgresql://")
    root, _, _ = base.rpartition("/")
    return root + "/" + MIGRATIONS_DB_NAME


async def _ensure_migrations_database(settings: Settings) -> str:
    """Create (or reset) the dedicated migrations database; returns its URL."""
    engine = create_async_engine(_maintenance_url(settings), isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            existing = await conn.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": MIGRATIONS_DB_NAME},
            )
            if existing.fetchone() is None:
                await conn.execute(text(f"CREATE DATABASE {MIGRATIONS_DB_NAME}"))
    finally:
        await engine.dispose()
    return _migrations_url(settings)


def _alembic(*args: str, env_url: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["OVO_DATABASE_URL"] = env_url
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=SERVER_DIR,
        capture_output=True,
        text=True,
        timeout=180,
        env=env,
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
    url = await _ensure_migrations_database(settings)

    _alembic("upgrade", "head", env_url=url)
    _alembic("downgrade", "base", env_url=url)

    names_mid = await _table_names(url)
    assert CORE_TABLES.isdisjoint(names_mid), "core tables survived downgrade base"
    assert TEAM_TABLES.isdisjoint(names_mid), "team tables survived downgrade base"
    assert DEVICE_PHASE2_TABLES.isdisjoint(names_mid), (
        "Phase 2 device tables survived downgrade base"
    )
    assert AUTOMATION_TABLES.isdisjoint(names_mid), (
        "automation tables survived downgrade base"
    )
    assert STEP7_TABLES.isdisjoint(names_mid), "Step 7 tables survived downgrade base"
    assert V21_TABLES.isdisjoint(names_mid), "v2.1 tables survived downgrade base"

    _alembic("upgrade", "head", env_url=url)
    names = await _table_names(url)
    assert names >= CORE_TABLES, f"missing core tables: {CORE_TABLES - names}"
    assert names >= TEAM_TABLES, f"missing team tables: {TEAM_TABLES - names}"
    assert names >= DEVICE_PHASE2_TABLES, (
        f"missing Phase 2 device tables: {DEVICE_PHASE2_TABLES - names}"
    )
    assert names >= AUTOMATION_TABLES, (
        f"missing automation tables: {AUTOMATION_TABLES - names}"
    )
    assert names >= STEP7_TABLES, f"missing Step 7 tables: {STEP7_TABLES - names}"
    assert names >= V21_TABLES, f"missing v2.1 tables: {V21_TABLES - names}"
    assert LEGACY_TABLES.isdisjoint(names), f"legacy tables present: {LEGACY_TABLES & names}"
    assert DROPPED_TRIAL_TABLES.isdisjoint(names), (
        f"dropped trial tables present: {DROPPED_TRIAL_TABLES & names}"
    )


async def test_schema_shape(settings: Settings) -> None:
    """pgvector extension, composite PKs and vector column are all present."""
    url = await _ensure_migrations_database(settings)
    _alembic("upgrade", "head", env_url=url)

    engine = create_async_engine(url)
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

    from collections.abc import Callable

    def _pk_factory(table: str) -> Callable[[object], list[str]]:
        def _inner(sync_conn: object) -> list[str]:
            inspector = inspect(sync_conn)
            constraint = inspector.get_pk_constraint(table)
            return list(constraint["constrained_columns"])

        return _inner

    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            session_pk = await conn.run_sync(_pk_factory("session_members"))
            team_pk = await conn.run_sync(_pk_factory("team_members"))
    finally:
        await engine.dispose()

    assert session_pk == ["session_id", "user_id"], f"session_members PK is {session_pk}"
    assert team_pk == ["team_id", "user_id"], f"team_members PK is {team_pk}"

    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            ver = (
                await conn.exec_driver_sql("SELECT version_num FROM alembic_version")
            ).scalar_one()
            team_cols = set(
                await conn.run_sync(
                    lambda sc: [c["name"] for c in inspect(sc).get_columns("teams")]
                )
            )
            user_cols = set(
                await conn.run_sync(
                    lambda sc: [c["name"] for c in inspect(sc).get_columns("users")]
                )
            )
            member_cols = set(
                await conn.run_sync(
                    lambda sc: [c["name"] for c in inspect(sc).get_columns("session_members")]
                )
            )
            group_cols = set(
                await conn.run_sync(
                    lambda sc: [c["name"] for c in inspect(sc).get_columns("org_groups")]
                )
            )
            auto_cols = set(
                await conn.run_sync(
                    lambda sc: [c["name"] for c in inspect(sc).get_columns("automation_jobs")]
                )
            )
            session_cols = set(
                await conn.run_sync(
                    lambda sc: [c["name"] for c in inspect(sc).get_columns("sessions")]
                )
            )
            message_cols = set(
                await conn.run_sync(
                    lambda sc: [c["name"] for c in inspect(sc).get_columns("messages")]
                )
            )
            device_cols = set(
                await conn.run_sync(
                    lambda sc: [c["name"] for c in inspect(sc).get_columns("devices")]
                )
            )
            model_connection_cols = set(
                await conn.run_sync(
                    lambda sc: [
                        c["name"] for c in inspect(sc).get_columns("model_connections")
                    ]
                )
            )
    finally:
        await engine.dispose()
    assert ver == "0008"
    assert {"allow_screen", "allow_input"}.issubset(device_cols)
    assert "model_capabilities" in model_connection_cols
    assert "is_platform_admin" not in user_cols
    assert {"kind", "active_thread_id", "parent_session_id"}.issubset(session_cols)
    assert {"thread_id", "checkpoint_id"}.issubset(message_cols)
    assert "permission_mode" not in team_cols
    assert "allow_member_byok" not in team_cols
    assert "share_org_models" not in team_cols
    assert {
        "last_model_connection_id",
        "last_model_name",
        "last_model_variant",
        "favorite_models",
        "timezone",
    }.issubset(user_cols)
    assert {
        "model_connection_id",
        "model_name",
        "model_variant",
        "permission_mode",
        "pending_command",
    }.issubset(member_cols)
    assert {"allowed_device_ids", "allowed_workspace_ids"}.issubset(group_cols)
    assert {"model_connection_id", "model_name", "model_variant"}.issubset(auto_cols)
