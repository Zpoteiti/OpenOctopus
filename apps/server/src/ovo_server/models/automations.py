"""Automations and inbound webhooks (Phase 2).

- ``AutomationJob``  — durable schedule state; PG is the single source of
  truth for cron/dream/heartbeat scheduling (``FOR UPDATE SKIP LOCKED``
  dispatch across replicas).
- ``AutomationRun``  — one row per execution attempt; the ``queued -> running``
  transition is the exactly-once arbitration token.
- ``InboundWebhook`` — team/session-level inbound hooks; the signing secret is
  AES-256-GCM encrypted at rest (never returned in plaintext).
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ovo_server.models.core import Base, TimestampMixin, _uuid4


class AutomationKind(enum.StrEnum):
    """Registered job kinds routed over ``ovo.jobs.{kind}``."""

    CRON = "cron"
    DREAM = "dream"
    HEARTBEAT = "heartbeat"
    WEBHOOK = "webhook"


class AutomationRunStatus(enum.StrEnum):
    """Run lifecycle; ``queued -> running`` is the exactly-once claim."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    DEAD_LETTERED = "dead_lettered"


class AutomationJob(Base, TimestampMixin):
    """A durable scheduled job (cron prompt, dream cycle, heartbeat tick)."""

    __tablename__ = "automation_jobs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    payload: Mapped[dict[str, object]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb"), default=dict
    )
    cron_expression: Mapped[str | None] = mapped_column(String(64), nullable=True)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true"), default=True
    )
    # Consecutive-failure budget: at ``max_failures`` the job is dead-lettered
    # into ``ovo.dlq.{kind}`` and disabled (halted) — never spins forever.
    max_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("5"), default=5
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    consecutive_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Dispatch lock (observability + stale-run reaping).
    locked_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    model_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("model_connections.id", ondelete="SET NULL"), nullable=True
    )
    model_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    model_variant: Mapped[str | None] = mapped_column(String(32), nullable=True)

    __table_args__ = (
        Index("ix_automation_jobs_team_id", "team_id"),
        Index("ix_automation_jobs_dispatch", "enabled", "scheduled_at"),
    )


class AutomationRun(Base):
    """One execution attempt; ``status`` transitions arbitrate exactly-once."""

    __tablename__ = "automation_runs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    # NULL for webhook-triggered runs (no scheduled job behind them).
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("automation_jobs.id", ondelete="CASCADE"), nullable=True
    )
    team_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    attempt: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1"), default=1
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    detail: Mapped[dict[str, object] | None] = mapped_column(JSONB, nullable=True)
    queued_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_automation_runs_job_id", "job_id"),
        Index("ix_automation_runs_team_id", "team_id"),
        Index("ix_automation_runs_status", "status"),
    )


class InboundWebhook(Base, TimestampMixin):
    """A team/session-level inbound hook; HMAC-SHA256 verified ingress.

    ``secret`` stores the AES-256-GCM encrypted signing secret
    (``v1:<nonce|ct|tag>``); every response carries ``secret_set`` /
    ``secret_masked`` — never the plaintext.
    """

    __tablename__ = "inbound_webhooks"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    # NULL = team-level hook (a fresh session is created per trigger).
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    secret: Mapped[str] = mapped_column(Text, nullable=False)
    events: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("""'["*"]'::jsonb"""), default=lambda: ["*"]
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true"), default=True
    )
    last_triggered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )

    __table_args__ = (
        Index("ix_inbound_webhooks_team_id", "team_id"),
        Index("ix_inbound_webhooks_session_id", "session_id"),
    )
