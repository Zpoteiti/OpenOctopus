import os
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from openctopus_server.devices.protocol import MAX_TOOL_CALL_RESERVATION_BYTES

_ENV_FILE = Path(__file__).resolve().parent.parent.parent / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_ENV_FILE,
        env_file_encoding="utf-8",
        extra="forbid",
        env_prefix="OPENOCTOPUS_",
    )

    # PostgreSQL (Py0) — all required, no defaults
    database_url: str
    database_pool_size: int
    database_max_overflow: int
    database_pool_timeout: int
    database_pool_pre_ping: bool

    # Server — required
    host: str
    port: int

    # Auth (Py1 — read, Py0 placeholder)
    jwt_secret: str
    cookie_secure: bool
    admin_token: Annotated[str, Field(min_length=1)]

    # Object Storage (Py4 — read, Py0 placeholder)
    object_storage_endpoint: str
    object_storage_bucket: str
    object_storage_region: Annotated[str, Field(min_length=1, pattern=r".*\S.*")]
    object_storage_access_key: str
    object_storage_secret_key: str
    object_storage_max_connections: Annotated[int, Field(ge=5, le=256)]

    # REST workspace transfer admission — all required
    rest_upload_max_concurrency: Annotated[int, Field(ge=2, le=256)]
    rest_download_max_concurrency: Annotated[int, Field(ge=2, le=255)]
    rest_transfer_max_concurrency_per_user: Annotated[int, Field(ge=1, le=255)]
    rest_transfer_queue_timeout_seconds: Annotated[float, Field(ge=0.1, le=300)]
    rest_transfer_idle_timeout_seconds: Annotated[float, Field(ge=1, le=600)]

    # Isolated content conversion sidecar
    converter_url: str | None = None
    content_conversion_timeout_seconds: Annotated[int, Field(ge=1, le=120)]
    content_conversion_max_concurrency: Annotated[int, Field(ge=1, le=32)]
    content_conversion_queue_timeout_seconds: Annotated[float, Field(ge=0.1, le=60)]

    # Web-fetch admission — all required
    web_fetch_max_concurrency: Annotated[int, Field(ge=2, le=256)]
    web_fetch_max_concurrency_per_user: Annotated[int, Field(ge=1, le=255)]
    web_fetch_queue_timeout_seconds: Annotated[float, Field(ge=0.1, le=30)]

    # Native SearXNG web_search (optional endpoint; defaults cover unit/dev environments)
    searxng_url: str | None = None
    web_search_max_concurrency: Annotated[int, Field(ge=2, le=128)] = 12
    web_search_max_concurrency_per_user: Annotated[int, Field(ge=1, le=64)] = 2
    web_search_queue_timeout_seconds: Annotated[float, Field(ge=0.1, le=30)] = 8.0

    # Isolated cloud browser sidecar (optional CDP endpoint; unset disables @browser)
    browser_cdp_url: str | None = None
    browser_max_concurrency: Annotated[int, Field(ge=1, le=16)] = 2
    browser_max_concurrency_per_user: Annotated[int, Field(ge=1, le=4)] = 1
    browser_queue_timeout_seconds: Annotated[float, Field(ge=0.5, le=60.0)] = 15.0
    browser_action_timeout_ms: Annotated[int, Field(ge=1000, le=120_000)] = 30_000
    browser_session_max_seconds: Annotated[int, Field(ge=15, le=600)] = 180

    # Provider-context memory admission — all required
    chat_context_max_concurrency: Annotated[int, Field(ge=2, le=4096)]
    chat_context_max_concurrency_per_user: Annotated[int, Field(ge=1, le=4095)]
    chat_context_queue_timeout_seconds: Annotated[float, Field(ge=0.1, le=300)]

    # Conversation-scoped Server MCP clients; opening and cleanup count toward these caps.
    server_mcp_max_clients: Annotated[int, Field(ge=1, le=4096)] = 256
    server_mcp_max_stdio_clients: Annotated[int, Field(ge=1, le=1024)] = 32
    server_mcp_max_starting: Annotated[int, Field(ge=1, le=256)] = 8
    server_mcp_global_max_reserved: Annotated[int, Field(ge=8, le=512)] = 64
    server_mcp_per_user_max_reserved: Annotated[int, Field(ge=1, le=256)] = 16
    mcp_secret_key: SecretStr | None = None
    mcp_oauth_callback_origin: str | None = None
    public_base_url: str | None = None

    # Outbound email for account verification and password reset. The default
    # keeps self-hosted and local deployments fully functional without a mail
    # provider; configuring one activates the flows.
    email_provider: Literal["none", "smtp", "resend"] = "none"
    email_from: str | None = None
    resend_api_key: SecretStr | None = None
    smtp_host: str | None = None
    smtp_port: Annotated[int, Field(ge=1, le=65535)] = 587
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    smtp_use_tls: bool = True
    require_email_verification: bool = False

    # Device pending-call admission — all required
    device_pending_calls_max: Annotated[int, Field(ge=64, le=65536)]
    device_pending_calls_max_per_user: Annotated[int, Field(ge=1, le=1024)]
    device_pending_bytes_max: Annotated[
        int, Field(gt=MAX_TOOL_CALL_RESERVATION_BYTES, le=1024 * 1024 * 1024)
    ]
    device_pending_bytes_max_per_user: Annotated[
        int, Field(ge=MAX_TOOL_CALL_RESERVATION_BYTES, le=256 * 1024 * 1024)
    ]

    # Device transfer admission — all required
    device_transfer_max_concurrency: Annotated[int, Field(ge=2, le=256)]
    device_transfer_max_concurrency_per_user: Annotated[int, Field(ge=1, le=32)]
    device_transfer_queue_timeout_seconds: Annotated[float, Field(ge=0.1, le=60)]
    device_transfer_idle_timeout_seconds: Annotated[float, Field(ge=1, le=600)]

    # Runtime workspace deletion — all required
    workspace_deletion_purge_timeout_seconds: Annotated[float, Field(ge=1, le=3600)]
    workspace_deletion_shutdown_grace_seconds: Annotated[float, Field(ge=0.1, le=60)]

    @field_validator("searxng_url")
    @classmethod
    def _validate_searxng_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            return None
        parsed = urlsplit(stripped)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("searxng_url must be a valid HTTP(S) base URL")
        return stripped.rstrip("/")

    @field_validator("browser_cdp_url")
    @classmethod
    def _validate_browser_cdp_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            return None
        parsed = urlsplit(stripped)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("browser_cdp_url must be a valid HTTP(S) CDP URL")
        return stripped.rstrip("/")

    @model_validator(mode="after")
    def _validate_capacity_relations(self) -> "Settings":
        if (
            self.rest_upload_max_concurrency + self.rest_download_max_concurrency
            >= self.object_storage_max_connections
        ):
            raise ValueError(
                "REST upload and download concurrency must leave a storage connection reserve"
            )
        per_user = self.rest_transfer_max_concurrency_per_user
        if per_user >= self.rest_upload_max_concurrency or per_user >= (
            self.rest_download_max_concurrency
        ):
            raise ValueError("per-user REST concurrency must be below both direction limits")
        if self.web_fetch_max_concurrency_per_user >= self.web_fetch_max_concurrency:
            raise ValueError("per-user web concurrency must be below the global limit")
        if self.web_search_max_concurrency_per_user >= self.web_search_max_concurrency:
            raise ValueError("per-user web search concurrency must be below the global limit")
        if self.browser_max_concurrency_per_user > self.browser_max_concurrency:
            raise ValueError("per-user browser concurrency must not exceed the global limit")
        if self.chat_context_max_concurrency_per_user >= self.chat_context_max_concurrency:
            raise ValueError("per-user context concurrency must be below the global limit")
        if self.server_mcp_max_stdio_clients > self.server_mcp_max_clients:
            raise ValueError("Server MCP stdio limit must not exceed the client limit")
        if self.server_mcp_max_starting > self.server_mcp_max_clients:
            raise ValueError("Server MCP starting limit must not exceed the client limit")
        if self.server_mcp_per_user_max_reserved > self.server_mcp_global_max_reserved:
            raise ValueError(
                "Server MCP per-user reservation limit must not exceed the global limit"
            )
        if self.device_pending_calls_max_per_user >= self.device_pending_calls_max:
            raise ValueError("per-user device pending calls must be below the global limit")
        if self.device_pending_bytes_max_per_user >= self.device_pending_bytes_max:
            raise ValueError("per-user device pending bytes must be below the global limit")
        if self.device_transfer_max_concurrency_per_user >= self.device_transfer_max_concurrency:
            raise ValueError("per-user device transfer concurrency must be below the global limit")
        return self

    @model_validator(mode="after")
    def _validate_email_settings(self) -> "Settings":
        if self.email_provider == "none":
            if self.require_email_verification:
                raise ValueError(
                    "Email verification requires a configured email provider"
                )
            return self
        if not self.email_from or "@" not in self.email_from:
            raise ValueError("Email sending requires OPENOCTOPUS_EMAIL_FROM")
        if self.email_provider == "resend" and self.resend_api_key is None:
            raise ValueError("Resend requires OPENOCTOPUS_RESEND_API_KEY")
        if self.email_provider == "smtp" and not self.smtp_host:
            raise ValueError("SMTP requires OPENOCTOPUS_SMTP_HOST")
        return self

    @model_validator(mode="after")
    def _reject_unknown_prefixed_env_vars(self) -> "Settings":
        """Enforce ``extra='forbid'`` for environment variables too."""
        prefix = self.model_config.get("env_prefix", "")
        if not prefix:
            return self
        allowed = {f"{prefix}{name.upper()}" for name in self.__class__.model_fields}
        for key in os.environ:
            if key.startswith(prefix) and key not in allowed:
                raise ValueError(f"Extra environment variable not permitted: {key}")
        return self


@lru_cache
def get_settings() -> Settings:
    # Settings values are populated from environment variables / .env at runtime.
    return Settings()  # type: ignore[call-arg,unused-ignore]


def resolve_public_base_url(base_url_fallback: str | None = None) -> str:
    """Return the configured public origin for invite/OAuth links."""
    settings = get_settings()
    for candidate in (settings.public_base_url, settings.mcp_oauth_callback_origin):
        if candidate is not None and candidate.strip():
            return candidate.strip().rstrip("/")
    if base_url_fallback is not None and base_url_fallback.strip():
        return base_url_fallback.strip().rstrip("/")
    host = "localhost" if settings.host in {"0.0.0.0", "::"} else settings.host
    return f"http://{host}:{settings.port}"
