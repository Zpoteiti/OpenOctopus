"""Three-tier MCP server registry (Phase 2).

Tiers (blueprint moat #6):

- ``server``          — team-shared MCP, managed by Admins, available to every
  member of the team.
- ``personal_remote`` — per-user remote MCP; **speaker-isolated**: in a group
  chat, only the speaking user's personal servers are mounted for that turn,
  so speaker A can never see speaker B's credentials or tools.
- ``device``          — MCP surface backed by a paired device, reached through
  the NATS Device RPC bridge (cross-node, capability-gated, audited).

Remote credentials (``credentials``) are AES-256-GCM encrypted at rest; GET
surfaces ``credentials_set`` / masked forms only.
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
    String,
    Text,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ovo_server.models.core import Base, TimestampMixin, _uuid4


class McpTier(enum.StrEnum):
    SERVER = "server"
    PERSONAL_REMOTE = "personal_remote"
    DEVICE = "device"


class McpTransport(enum.StrEnum):
    """Transport slots; ``device`` rides the NATS bridge, others speak MCP."""

    HTTP = "http"  # streamable HTTP
    SSE = "sse"  # server-sent events (legacy MCP)
    DEVICE = "device"  # via the Device RPC v4 bridge


class McpServer(Base, TimestampMixin):
    __tablename__ = "mcp_servers"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    # Owner for ``personal_remote``; NULL for team ``server`` tier.
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    tier: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    transport: Mapped[str] = mapped_column(String(32), nullable=False)
    url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # Set for the ``device`` tier.
    device_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("devices.id", ondelete="CASCADE"), nullable=True
    )
    # AES-256-GCM encrypted JSON (auth headers / tokens); never plaintext out.
    credentials: Mapped[str | None] = mapped_column(Text, nullable=True)
    # "static" (shared headers/API key) | "oauth" (per-user OAuth tokens).
    auth_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'static'"), default="static"
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true"), default=True
    )
    created_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        Index("ix_mcp_servers_team_id", "team_id"),
        Index("ix_mcp_servers_user_id", "user_id"),
        Index("uq_mcp_servers_team_name", "team_id", "name", unique=True),
    )


class McpOAuthToken(Base, TimestampMixin):
    """Per-user encrypted OAuth client registration and token storage (Wave 5B)."""

    __tablename__ = "mcp_oauth_tokens"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=_uuid4)
    server_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("mcp_servers.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # AES-256-GCM encrypted OAuthClientInformationFull JSON.
    client_info: Mapped[str | None] = mapped_column(Text, nullable=True)
    # AES-256-GCM encrypted OAuthToken JSON.
    tokens: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Pending CSRF state while the user completes browser authorization.
    pending_state: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # AES-256-GCM encrypted PKCE code_verifier for the pending authorization.
    pending_verifier: Mapped[str | None] = mapped_column(Text, nullable=True)
    pending_redirect_uri: Mapped[str | None] = mapped_column(String(512), nullable=True)
    pending_token_endpoint: Mapped[str | None] = mapped_column(String(512), nullable=True)

    __table_args__ = (
        Index("uq_mcp_oauth_tokens_server_user", "server_id", "user_id", unique=True),
        Index("ix_mcp_oauth_tokens_pending_state", "pending_state"),
    )
