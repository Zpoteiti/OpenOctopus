"""automations, inbound webhooks and the dream pipeline

Phase 2 automation layer:

- ``automation_jobs``   — durable schedule state (cron / dream / heartbeat).
  PG is the single source of truth: ``scheduled_at``, ``attempts``,
  ``consecutive_failures``, ``max_failures``, ``locked_by``/``locked_at``.
  Dispatch claims due rows with ``FOR UPDATE SKIP LOCKED`` so N replicas
  never dispatch the same job twice.
- ``automation_runs``   — one row per execution attempt. The worker claims a
  run with ``UPDATE ... WHERE status='queued'`` (rowcount 1 = winner), which
  makes execution exactly-once even if JetStream ever redelivers.
- ``inbound_webhooks``  — team/session-level inbound hooks. The signing
  secret is AES-256-GCM encrypted at rest (``v1:<nonce|ct|tag>``); GET/audit
  never expose the plaintext.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-20

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "automation_jobs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("payload", JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("cron_expression", sa.String(length=64), nullable=True),
        sa.Column("scheduled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("max_failures", sa.Integer(), server_default=sa.text("5"), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "consecutive_failures", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("locked_by", sa.Uuid(), nullable=True),
        sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_automation_jobs")),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["teams.id"],
            name=op.f("fk_automation_jobs_team_id_teams"),
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_automation_jobs_team_id", "automation_jobs", ["team_id"])
    op.create_index(
        "ix_automation_jobs_dispatch",
        "automation_jobs",
        ["enabled", "scheduled_at"],
    )

    op.create_table(
        "automation_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=True),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("attempt", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("detail", JSONB(), nullable=True),
        sa.Column(
            "queued_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_automation_runs")),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["automation_jobs.id"],
            name=op.f("fk_automation_runs_job_id_automation_jobs"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["teams.id"],
            name=op.f("fk_automation_runs_team_id_teams"),
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_automation_runs_job_id", "automation_runs", ["job_id"])
    op.create_index("ix_automation_runs_team_id", "automation_runs", ["team_id"])
    op.create_index("ix_automation_runs_status", "automation_runs", ["status"])

    op.create_table(
        "inbound_webhooks",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=True),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("secret", sa.Text(), nullable=False),
        sa.Column(
            "events",
            JSONB(),
            server_default=sa.text("""'["*"]'::jsonb"""),
            nullable=False,
        ),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("last_triggered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_inbound_webhooks")),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["teams.id"],
            name=op.f("fk_inbound_webhooks_team_id_teams"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["sessions.id"],
            name=op.f("fk_inbound_webhooks_session_id_sessions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_inbound_webhooks_created_by_users"),
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_inbound_webhooks_team_id", "inbound_webhooks", ["team_id"])
    op.create_index("ix_inbound_webhooks_session_id", "inbound_webhooks", ["session_id"])


def downgrade() -> None:
    op.drop_index("ix_inbound_webhooks_session_id", table_name="inbound_webhooks")
    op.drop_index("ix_inbound_webhooks_team_id", table_name="inbound_webhooks")
    op.drop_table("inbound_webhooks")

    op.drop_index("ix_automation_runs_status", table_name="automation_runs")
    op.drop_index("ix_automation_runs_team_id", table_name="automation_runs")
    op.drop_index("ix_automation_runs_job_id", table_name="automation_runs")
    op.drop_table("automation_runs")

    op.drop_index("ix_automation_jobs_dispatch", table_name="automation_jobs")
    op.drop_index("ix_automation_jobs_team_id", table_name="automation_jobs")
    op.drop_table("automation_jobs")
