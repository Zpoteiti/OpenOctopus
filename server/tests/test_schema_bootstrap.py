"""Schema bootstrap tests against a real PostgreSQL database."""

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

EXPECTED_COLUMNS = {
    "system_config": 3,
    "users": 8,
    "discord_configs": 12,
    "telegram_configs": 10,
    "slack_configs": 13,
    "sessions": 15,
    "session_user_settings": 4,
    "auth_email_tokens": 7,
    "session_read_states": 3,
    "messages": 16,
    "pending_messages": 15,
    "turn_runs": 13,
    "channel_message_receipts": 9,
    "channel_deliveries": 19,
    "channel_delivery_actions": 11,
    "devices": 19,
    "device_grants": 6,
    "mcp_connections": 8,
    "mcp_grants": 10,
    "mcp_connection_grants": 5,
    "mcp_auth_attempts": 9,
    "workspaces": 6,
    "workspace_grants": 6,
    "workspace_deletions": 3,
    "cron_jobs": 11,
    "dream_runs": 13,
    "dream_progress": 3,
    "session_loaded_mcp_tools": 4,
    "session_loaded_skills": 4,
    "agent_plans": 8,
    "plugin_installations": 8,
    "user_platform_identities": 7,
    "platform_link_tokens": 11,
    "platform_oauth_states": 7,
    "channel_bindings": 10,
    "channel_memberships": 4,
    "user_api_tokens": 10,
    "agent_self_audit_logs": 10,
    "turn_interactions": 11,
    "tool_overflow": 4,
}

EXPECTED_INDEXES = {
    ("users_email_key", "users"),
    ("discord_configs_application_id_key", "discord_configs"),
    ("telegram_configs_bot_user_id_key", "telegram_configs"),
    ("slack_configs_team_id_key", "slack_configs"),
    ("idx_sessions_user_id", "sessions"),
    ("idx_sessions_channel_binding_id", "sessions"),
    ("idx_sessions_personal_user_session_key", "sessions"),
    ("idx_sessions_channel_session_key", "sessions"),
    ("idx_messages_session_created", "messages"),
    ("idx_messages_invoker_user_id", "messages"),
    ("idx_pending_messages_session_received", "pending_messages"),
    ("idx_pending_messages_session_key_received", "pending_messages"),
    ("idx_turn_runs_one_running_per_session", "turn_runs"),
    ("idx_turn_runs_session_started", "turn_runs"),
    ("uq_channel_receipt_source", "channel_message_receipts"),
    ("uq_channel_delivery_key", "channel_deliveries"),
    ("idx_channel_deliveries_status", "channel_deliveries"),
    ("uq_channel_delivery_action_index", "channel_delivery_actions"),
    ("idx_devices_user_id", "devices"),
    ("uq_devices_user_name", "devices"),
    ("idx_device_grants_subject", "device_grants"),
    ("idx_workspace_grants_subject", "workspace_grants"),
    ("idx_mcp_connection_grants_subject", "mcp_connection_grants"),
    ("idx_cron_jobs_user_id", "cron_jobs"),
    ("idx_cron_jobs_channel_binding_id", "cron_jobs"),
    ("idx_cron_jobs_next_fire", "cron_jobs"),
    ("idx_dream_runs_user_started", "dream_runs"),
    ("idx_dream_runs_channel_started", "dream_runs"),
    ("idx_dream_runs_one_pending", "dream_runs"),
    ("idx_dream_runs_channel_one_pending", "dream_runs"),
    ("uq_user_platform_identity_platform_user", "user_platform_identities"),
    ("uq_user_platform_identity_user_platform", "user_platform_identities"),
    ("idx_user_platform_identities_user", "user_platform_identities"),
    ("uq_plugin_installation_scope", "plugin_installations"),
    ("platform_link_tokens_token_hash_key", "platform_link_tokens"),
    ("idx_platform_link_tokens_lookup", "platform_link_tokens"),
    ("uq_channel_binding_platform_chat", "channel_bindings"),
    ("idx_channel_memberships_user", "channel_memberships"),
    ("ix_auth_email_tokens_user_purpose", "auth_email_tokens"),
    ("ix_session_read_states_session_id", "session_read_states"),
    ("ix_user_api_tokens_user_id", "user_api_tokens"),
    ("user_api_tokens_token_hash_key", "user_api_tokens"),
    ("ix_agent_self_audit_logs_user_id", "agent_self_audit_logs"),
    ("ix_agent_self_audit_logs_created_at", "agent_self_audit_logs"),
    ("ix_turn_interactions_session_id", "turn_interactions"),
    ("ix_turn_interactions_turn_id", "turn_interactions"),
    ("uq_turn_interaction_pending_tool_use", "turn_interactions"),
}


async def test_all_tables_exist(pg_engine):
    async with pg_engine.connect() as conn:
        tables = set(await conn.run_sync(lambda sync_conn: inspect(sync_conn).get_table_names()))
    assert set(EXPECTED_COLUMNS).issubset(tables)


async def test_column_counts(pg_engine):
    async with pg_engine.connect() as conn:
        for table, expected in EXPECTED_COLUMNS.items():
            cols = await conn.run_sync(lambda sync_conn: inspect(sync_conn).get_columns(table))
            assert len(cols) == expected, f"{table}: expected {expected}, got {len(cols)}"


async def test_indexes_exist(pg_engine):
    def _collect_indexes(sync_conn):
        indexes = set()
        for table in EXPECTED_COLUMNS:
            for idx in inspect(sync_conn).get_indexes(table):
                indexes.add((idx["name"], table))
        return indexes

    async with pg_engine.connect() as conn:
        indexes = await conn.run_sync(_collect_indexes)
    assert EXPECTED_INDEXES.issubset(indexes)


async def test_device_schema_hashes_tokens_and_rejects_invalid_names(pg_engine):
    async with pg_engine.begin() as conn:
        user_id = (
            await conn.execute(
                text(
                    "INSERT INTO users (email, password_hash, name) "
                    "VALUES ('device-schema@test.com', 'hash', 'Schema') RETURNING id"
                )
            )
        ).scalar_one()

    with pytest.raises(IntegrityError):
        async with pg_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO devices (user_id, name, token_hash, token_hint, workspace_path) "
                    "VALUES (:user_id, 'server', decode(repeat('00', 32), 'hex'), 'hint', '/path')"
                ),
                {"user_id": user_id},
            )

    with pytest.raises(IntegrityError):
        async with pg_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO devices (user_id, name, token_hash, token_hint, workspace_path) "
                    "VALUES (:user_id, :name, decode(repeat('01', 32), 'hex'), 'hint', '/path')"
                ),
                {"user_id": user_id, "name": "a" * 65},
            )

    with pytest.raises(IntegrityError):
        async with pg_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO devices (user_id, name, token_hash, token_hint, workspace_path) "
                    "VALUES (:user_id, 'laptop', decode('00', 'hex'), 'hint', '/path')"
                ),
                {"user_id": user_id},
            )


async def test_device_schema_uses_py7_config_defaults(pg_engine):
    async with pg_engine.begin() as conn:
        user_id = (
            await conn.execute(
                text(
                    "INSERT INTO users (email, password_hash, name) "
                    "VALUES ('device-defaults@test.com', 'hash', 'Defaults') RETURNING id"
                )
            )
        ).scalar_one()
        row = (
            await conn.execute(
                text(
                    "INSERT INTO devices (user_id, name, token_hash, token_hint) "
                    "VALUES (:user_id, 'laptop', decode(repeat('02', 32), 'hex'), 'hint') "
                    "RETURNING restrict_to_workspace, allow_exec, allow_file_write, "
                    "allow_web_fetch, mcp_servers, mcp_catalog, config_revision"
                ),
                {"user_id": user_id},
            )
        ).one()

    assert row.restrict_to_workspace is True
    assert row.allow_exec is True
    assert row.allow_file_write is True
    assert row.allow_web_fetch is True
    assert row.mcp_servers == []
    assert row.mcp_catalog == {
        "version": 1,
        "digest": "d5f4bb30627f342c5625dfe6a6d7a282874bd8121b32dbdd2004756e4b1ad8cf",
        "servers": [],
    }
    assert row.config_revision == 1
