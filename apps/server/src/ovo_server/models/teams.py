"""Team / Personal-Space multi-tenancy model (Phase 1).

A Personal Space is simply a one-member ``is_personal=True`` team: every user
gets one automatically at registration, and may additionally create real teams
and invite colleagues via invite codes.

Tables: ``teams``, ``team_members`` (composite PK ``(team_id, user_id)``),
``team_invites``, ``team_model_configs`` (AES-GCM encrypted keys at rest),
``instance_trial_policies`` (platform trial pool), ``trial_usage_daily``.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ovo_server.models.core import Base, TimestampMixin, _uuid4


class TeamRole(enum.StrEnum):
    """ACL role inside a team (Owner > Admin > Member)."""

    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"


class Team(Base, TimestampMixin):
    """A workspace; ``is_personal=True`` marks the automatic 1-person space."""

    __tablename__ = "teams"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    slug: Mapped[str] = mapped_column(String(64), nullable=False)
    is_personal: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    # Whether members may apply their own BYOK keys (personal resolver tier).
    allow_member_byok: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true"), default=True
    )
    enable_native_search: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true"), default=True
    )
    searxng_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # Permission policy for agent runs inside this team.
    permission_mode: Mapped[str] = mapped_column(
        String(32), nullable=False, default="request_review"
    )
    # v2.1: whether org model connections are visible to regular members
    # (admins/owners always see them; org groups may further restrict).
    share_org_models: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true"), default=True
    )

    __table_args__ = (
        Index("uq_teams_slug", "slug", unique=True),
        Index("ix_teams_is_personal", "is_personal"),
    )


class TeamMember(Base):
    """Composite-key membership: who belongs to which team, with which role."""

    __tablename__ = "team_members"

    team_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    role: Mapped[TeamRole] = mapped_column(
        Enum(
            TeamRole,
            name="team_role",
            values_callable=lambda roles: [role.value for role in roles],
        ),
        nullable=False,
        default=TeamRole.MEMBER,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_team_members_user_id", "user_id"),
    )


class TeamInvite(Base):
    """Redeemable invite code granting a role inside a team."""

    __tablename__ = "team_invites"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    role: Mapped[TeamRole] = mapped_column(
        Enum(
            TeamRole,
            name="team_role",
            values_callable=lambda roles: [role.value for role in roles],
        ),
        nullable=False,
        default=TeamRole.MEMBER,
    )
    max_uses: Mapped[int | None] = mapped_column(Integer, nullable=True)
    uses_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("uq_team_invites_code", "code", unique=True),
        Index("ix_team_invites_team_id", "team_id"),
    )


class TeamModelConfig(Base, TimestampMixin):
    """Team-level model configuration (tier 2 of the resolver).

    ``api_key`` is stored AES-GCM encrypted at the application layer; the
    plaintext never leaves memory during model construction.
    """

    __tablename__ = "team_model_configs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    api_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    base_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    is_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    daily_budget_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)

    __table_args__ = (
        Index(
            "uq_team_model_configs_team_provider_model",
            "team_id",
            "provider",
            "model_name",
            unique=True,
        ),
        Index("ix_team_model_configs_team_id", "team_id"),
    )


class InstanceTrialPolicy(Base, TimestampMixin):
    """Platform trial pool (tier 3 of the resolver) — public-beta fallback.

    Exactly one row is maintained (idempotent upsert at first use). When
    ``enabled=False`` (private deployments) the trial tier is never consulted.
    """

    __tablename__ = "instance_trial_policies"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true"), default=True
    )
    allow_user_org_creation: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true"), default=True
    )
    max_rounds_per_user_per_day: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("20"), default=20
    )
    max_cost_usd_per_user_per_day: Mapped[Decimal] = mapped_column(
        Numeric(12, 4), nullable=False, server_default=text("1.0"), default=Decimal("1.0")
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="openai")
    model_name: Mapped[str] = mapped_column(String(128), nullable=False, default="gpt-4o-mini")
    api_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    base_url: Mapped[str | None] = mapped_column(String(512), nullable=True)

    __table_args__ = (
        Index("uq_instance_trial_policies_singleton", "id", unique=True),
    )


class TrialUsageDaily(Base):
    """Per-user daily consumption against the trial pool (rounds + cost)."""

    __tablename__ = "trial_usage_daily"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    usage_date: Mapped[date] = mapped_column(Date, nullable=False)
    rounds: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(12, 6), nullable=False, server_default=text("0"), default=Decimal("0")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    __table_args__ = (
        Index("uq_trial_usage_daily_user_date", "user_id", "usage_date", unique=True),
    )
