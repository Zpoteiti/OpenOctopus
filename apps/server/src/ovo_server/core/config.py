"""Application settings for ovo-server.

Configuration is resolved with `pydantic-settings`:

    environment variables (``OVO_*``)  >  ``.env`` file  >  defaults below

Defaults are *local development* values matching ``deploy/docker-compose.yml``;
every production secret must be provided via the environment.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration for the stateless server core."""

    model_config = SettingsConfigDict(
        env_prefix="OVO_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # -- service identity -----------------------------------------------------
    app_name: str = "ovo-server"
    environment: str = "local"
    log_level: str = "INFO"
    host: str = "127.0.0.1"
    port: int = 8090
    # Test mode: install the deterministic load-test chat model factory.
    test_mode: bool = False

    # -- persistence (PostgreSQL 17 + pgvector, asyncpg) ----------------------
    database_url: str = (
        "postgresql+asyncpg://ovo:ovo_local_dev_only@127.0.0.1:5433/openoctopus_v2"
    )
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_recycle_seconds: int = 3600

    # -- messaging bus (NATS JetStream) ----------------------------------------
    nats_url: str = "nats://127.0.0.1:4222"
    nats_connect_timeout_seconds: float = 10.0
    nats_prefix: str = "ovo"
    jobs_stream: str = "OVO_JOBS"
    dlq_stream: str = "OVO_DLQ"

    # -- CORS ------------------------------------------------------------------
    cors_origins: str = (
        "http://127.0.0.1:8090,http://localhost:8090,"
        "http://127.0.0.1:5173,http://localhost:5173"
    )

    # -- object storage (S3-compatible: RustFS / MinIO) -----------------------
    s3_endpoint: str = "http://127.0.0.1:9000"
    s3_access_key: str = "ovos3localadmin"
    s3_secret_key: str = Field(default="ovos3localsecret123", repr=False)
    s3_bucket: str = "openoctopus-v2"
    s3_region: str = "us-east-1"
    s3_force_path_style: bool = True
    # Optional externally reachable S3 endpoint for presigned file_transfer URLs.
    s3_public_endpoint: str = ""

    # -- web search & attachments (Step 5 Wave 5A) ----------------------------
    searxng_url: str = "http://searxng:8080"
    attachment_max_bytes: int = 25 * 1024 * 1024
    # Public origin used in OAuth callbacks and stranger DM bind links.
    public_base_url: str = "http://127.0.0.1:8090"

    # -- observability: Langfuse only (single tracing channel, no LangSmith) --
    langfuse_public_key: str = ""
    langfuse_secret_key: str = Field(default="", repr=False)
    langfuse_host: str = "http://127.0.0.1:3005"
    # Optional override for Langfuse's `environment` dimension (defaults to
    # `settings.environment`). Lets dev share one Langfuse project with prod
    # while keeping OVO_ENVIRONMENT=production for secret validation.
    langfuse_environment: str = ""

    # -- auth ------------------------------------------------------------------
    # HS256 signing secret. Replicas must share the same value in production;
    # the default is deterministic (and >= 32 bytes per RFC 7518) so local/dev
    # and CI work with zero setup.
    jwt_secret: str = Field(default="ovo-v2-dev-jwt-secret-change-me-0123456789", repr=False)
    jwt_ttl_seconds: int = 24 * 3600
    pat_prefix: str = "ovo_pat_"
    # Invite-only signup gate (OVO_SIGNUP_INVITE_CODE). Empty = open signup;
    # non-empty = both /register/send-code and /register require this code.
    signup_invite_code: str = Field(default="", repr=False)
    # Optional Cloudflare Turnstile protection on the public email/signup
    # endpoints. Disabled when either site key or secret key is empty.
    turnstile_site_key: str = ""
    turnstile_secret_key: str = Field(default="", repr=False)
    # Comma-separated allowlist of expected Turnstile hostnames (e.g.
    # "app.helloovo.com"). Empty while Turnstile is enabled fails closed.
    turnstile_hostnames: str = ""
    # Persistent device credential minted at pairing time (QA P1-5): an opaque
    # ``ovo_dev_<48 hex>`` bound to ONE (device_id, team_id); reconnects resume
    # the same device record — never a Personal-Space drift, never duplicates.
    device_credential_prefix: str = "ovo_dev_"

    # -- server identity (M4 remote-control security baseline) -------------------
    # Ed25519 key used to sign device-identity challenges. Derived statelessly
    # from the replica-shared root secret (every replica derives the SAME key),
    # or pinned explicitly with a raw 32-byte base64 Ed25519 seed.
    server_identity_key_b64: str | None = None
    # -- abuse protection -------------------------------------------------------
    # Per-replica in-memory sliding-window rate limits on sensitive auth and
    # pairing endpoints. Disabled in tests so load/concurrency suites never see
    # synthetic 429s.
    rate_limit_enabled: bool = True

    # -- email delivery (Step 7: verification + password reset) ------------------
    # none: no delivery (logs a warning) | smtp: direct SMTP | resend: Resend API.
    email_provider: str = "none"
    email_from: str = "openoctopus.noreply@gmail.com"
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = Field(default="", repr=False)
    smtp_use_tls: bool = True
    resend_api_key: str = Field(default="", repr=False)

    # -- OAuth login (Step 7) ------------------------------------------------------
    # Each provider needs BOTH id and secret to be offered; unset = disabled.
    google_oauth_client_id: str = ""
    google_oauth_client_secret: str = Field(default="", repr=False)
    discord_oauth_client_id: str = ""
    discord_oauth_client_secret: str = Field(default="", repr=False)

    # -- static encryption for model API keys (AES-256-GCM) --------------------
    # Empty -> deterministic local-dev key (fine for single-machine tests).
    # Production MUST set OVO_MODEL_SECRET_KEY (>= 32 chars).
    model_secret_key: str = Field(default="", repr=False)

    # -- deployment shape -------------------------------------------------------
    # multi_team: many teams, full ACL isolation. team_single: one shared team.
    deployment_mode: str = "multi_team"
    # Background 24h refresh of models.dev metadata (disabled automatically in tests).
    model_catalog_refresh_enabled: bool = True

    # -- cloud sandbox (OpenSandbox) ----------------------------------------------
    # Set OVO_OPENSANDBOX_DOMAIN (e.g. "127.0.0.1:8080" or "sandbox.internal:8080")
    # to enable container execution via OpenSandbox. Empty = cloud execute disabled
    # (S3 workspace file operations and paired-device execution still work).
    opensandbox_domain: str = ""
    opensandbox_api_key: str = Field(default="", repr=False)
    opensandbox_protocol: str = "http"
    opensandbox_image: str = "python:3.12-slim"
    opensandbox_use_server_proxy: bool = True
    opensandbox_ttl_seconds: int = 600
    opensandbox_max_active: int = 16
    opensandbox_pool_enabled: bool = True
    # Optional host root path on the OpenSandbox server (e.g. "/var/lib/ovo/sandboxes").
    # When set, each tenant container mounts `{root}/{tenant_id}` to `/workspace`
    # via OpenSandbox Volume(host=Host(...), sub_path=...) for warm persistence
    # across TTL evictions; when empty, falls back to S3 hydrate/sync only.
    opensandbox_workspace_root: str = ""
    sandbox_timeout_seconds: int = 30

    # -- embeddings (memory retrieval) -------------------------------------------
    # auto: OpenAI embeddings when an API key is available, else a deterministic
    # local hash embedder (zero network, tests and air-gapped deployments).
    embedding_provider: str = "auto"
    openai_api_key: str = Field(default="", repr=False)
    openai_base_url: str = ""
    embedding_model: str = "text-embedding-3-small"

    # -- MCP (Phase 2: three-tier remote MCP governance) -------------------------
    # Self-hosted opt-in: allow private/loopback remote MCP URLs (LAN servers).
    # Strict public-only guard by default.
    mcp_allow_private_urls: bool = False

    # -- automations (Phase 2: JetStream cron / dream / heartbeat / webhooks) ----
    # Kill switch for the per-replica dispatch + consume loops.
    automation_enabled: bool = True
    automation_dispatch_interval_seconds: float = 1.0
    automation_fetch_timeout_seconds: float = 1.0
    # A run stuck "running" longer than this belongs to a dead worker.
    automation_stale_run_seconds: float = 120.0
    # Exponential backoff between failed attempts (capped).
    automation_backoff_base_seconds: float = 30.0
    automation_backoff_cap_seconds: float = 3600.0
    # Consecutive failures before dead-lettering into ovo.dlq.{kind}.
    automation_max_failures_default: int = 5

    # -- web UI static hosting (Phase 3 P3-PR1) ----------------------------------
    # Directory of the built React app (apps/web/dist). Empty = auto-detect
    # (repo checkout layout, then /app/web-dist inside the Docker image).
    # When no build output exists the server runs API-only.
    web_dist_dir: str = ""

    @property
    def psycopg_dsn(self) -> str:
        """psycopg DSN derived from the asyncpg database URL.

        LangGraph's ``AsyncPostgresSaver`` speaks psycopg, not asyncpg, so the
        scheme is translated once here instead of duplicating a second secret.
        """
        return self.database_url.replace("postgresql+asyncpg://", "postgresql://", 1)

    @property
    def secret_key(self) -> str:
        """Replica-shared root secret every replica is configured with.

        Currently the JWT signing secret (``OVO_JWT_SECRET``); exposed under a
        generic name so derived keys (e.g. the server identity keypair) do not
        depend on the JWT-specific field. Rotating it rotates every derived key.
        """
        return self.jwt_secret

    @property
    def langfuse_enabled(self) -> bool:
        """Tracing is enabled only when both project keys are present."""
        return bool(self.langfuse_public_key and self.langfuse_secret_key)

    @property
    def effective_jobs_stream(self) -> str:
        """JetStream jobs stream name isolated per ``nats_prefix``."""
        if self.nats_prefix != "ovo" and self.jobs_stream == "OVO_JOBS":
            return f"{self.nats_prefix.upper()}_JOBS"
        return self.jobs_stream

    @property
    def effective_dlq_stream(self) -> str:
        """JetStream DLQ stream name isolated per ``nats_prefix``."""
        if self.nats_prefix != "ovo" and self.dlq_stream == "OVO_DLQ":
            return f"{self.nats_prefix.upper()}_DLQ"
        return self.dlq_stream

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]

    def validate_production_secrets(self) -> None:
        """Fail fast outside local/test when dev secrets are left configured."""
        if self.environment.lower() in ("local", "test"):
            return
        if (
            self.jwt_secret == "ovo-v2-dev-jwt-secret-change-me-0123456789"
            or len(self.jwt_secret) < 32
        ):
            raise RuntimeError(
                "OVO_JWT_SECRET must be set to a strong secret (>= 32 chars) outside local/test"
            )
        if (
            not self.model_secret_key
            or self.model_secret_key == "ovo-v2-local-dev-model-secret-key"
        ):
            raise RuntimeError(
                "OVO_MODEL_SECRET_KEY must be explicitly set outside local/test"
            )


@lru_cache
def get_settings() -> Settings:
    """Process-wide cached settings instance."""
    return Settings()
