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
    jobs_stream: str = "OVO_JOBS"
    dlq_stream: str = "OVO_DLQ"

    # -- object storage (S3-compatible: RustFS / MinIO) -----------------------
    s3_endpoint: str = "http://127.0.0.1:9000"
    s3_access_key: str = "ovos3localadmin"
    s3_secret_key: str = Field(default="ovos3localsecret123", repr=False)
    s3_bucket: str = "openoctopus-v2"
    s3_region: str = "us-east-1"
    s3_force_path_style: bool = True

    # -- observability: Langfuse only (single tracing channel, no LangSmith) --
    langfuse_public_key: str = ""
    langfuse_secret_key: str = Field(default="", repr=False)
    langfuse_host: str = "http://127.0.0.1:3005"

    # -- auth ------------------------------------------------------------------
    # HS256 signing secret. Replicas must share the same value in production;
    # the default is deterministic (and >= 32 bytes per RFC 7518) so local/dev
    # and CI work with zero setup.
    jwt_secret: str = Field(default="ovo-v2-dev-jwt-secret-change-me-0123456789", repr=False)
    jwt_ttl_seconds: int = 24 * 3600
    pat_prefix: str = "ovo_pat_"
    # Persistent device credential minted at pairing time (QA P1-5): an opaque
    # ``ovo_dev_<48 hex>`` bound to ONE (device_id, team_id); reconnects resume
    # the same device record — never a Personal-Space drift, never duplicates.
    device_credential_prefix: str = "ovo_dev_"

    # -- static encryption for model API keys (AES-256-GCM) --------------------
    # Empty -> deterministic local-dev key (fine for single-machine tests).
    # Production MUST set OVO_MODEL_SECRET_KEY (>= 32 chars).
    model_secret_key: str = Field(default="", repr=False)

    # -- deployment shape -------------------------------------------------------
    # multi_team: many teams, full ACL isolation. team_single: one shared team.
    deployment_mode: str = "multi_team"

    # -- cloud sandbox (BaseSandbox provider slot) --------------------------------
    # monty (implemented) | docker | daytona | e2b | modal (declared slots).
    # "none" disables sandbox backends for agent runs entirely.
    sandbox_provider: str = "monty"
    sandbox_max_concurrency: int = 8
    sandbox_max_processes: int = 4
    sandbox_timeout_seconds: int = 10
    sandbox_max_memory_bytes: int = 64 * 1024 * 1024

    # -- embeddings (memory retrieval) -------------------------------------------
    # auto: OpenAI embeddings when an API key is available, else a deterministic
    # local hash embedder (zero network, tests and air-gapped deployments).
    embedding_provider: str = "auto"
    openai_api_key: str = Field(default="", repr=False)
    openai_base_url: str = ""
    embedding_model: str = "text-embedding-3-small"

    # -- platform trial pool (public-beta fallback tier) ------------------------
    trial_enabled: bool = True
    trial_default_provider: str = "openai"
    trial_default_model: str = "gpt-4o-mini"
    trial_default_api_key: str = Field(default="", repr=False)
    trial_default_base_url: str = ""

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
    def langfuse_enabled(self) -> bool:
        """Tracing is enabled only when both project keys are present."""
        return bool(self.langfuse_public_key and self.langfuse_secret_key)


@lru_cache
def get_settings() -> Settings:
    """Process-wide cached settings instance."""
    return Settings()
