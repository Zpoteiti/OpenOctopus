from __future__ import annotations

from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from openctopus_server.devices.mcp_models import SourceMcpServerCatalog
from openctopus_server.dto.device import GrantSubjectKind
from openctopus_server.dto.server_mcp import ServerMcpRuntimeSlot
from openctopus_server.mcp.models import (
    ServerMcpServerConfig,
    ServerStdioMcpServerConfig,
    parse_server_mcp_configs,
)


class ConnectionModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class ConnectionAuth(ConnectionModel):
    method: Literal["none", "static", "oauth"] = "none"
    ownership: Literal["personal", "shared"] = "personal"
    scopes: list[str] = Field(default_factory=list, max_length=64)
    credential_keys: list[str] = Field(default_factory=list, max_length=64)
    client_id: str | None = Field(default=None, max_length=2048)
    issuer: str | None = Field(default=None, max_length=4096)
    token_endpoint_auth_method: Literal["none", "client_secret_basic", "client_secret_post"] = (
        "none"
    )

    @model_validator(mode="after")
    def validate_registration(self) -> ConnectionAuth:
        if self.client_id and not self.issuer:
            raise ValueError("A pre-registered client requires its authorization server issuer")
        if self.issuer:
            parsed = urlsplit(self.issuer)
            if (
                (
                    parsed.scheme != "https"
                    and not (
                        parsed.scheme == "http"
                        and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
                    )
                )
                or parsed.username
                or parsed.password
                or parsed.fragment
                or parsed.query
                or not parsed.hostname
            ):
                raise ValueError("Issuer must be HTTPS (HTTP is permitted only on loopback)")
        if any(not scope or any(c.isspace() for c in scope) for scope in self.scopes):
            raise ValueError("Scopes must be individual non-empty scope names")
        return self


class SecretChange(ConnectionModel):
    action: Literal["keep", "replace", "clear"] = "keep"
    values: dict[str, SecretStr] = Field(default_factory=dict, max_length=64)

    @model_validator(mode="after")
    def validate_action(self) -> SecretChange:
        if self.action != "replace" and self.values:
            raise ValueError("Only replace accepts secret values")
        return self


class ConnectionWrite(ConnectionModel):
    config: ServerMcpServerConfig
    auth: ConnectionAuth = Field(default_factory=ConnectionAuth)
    enabled: bool = False
    device_id: UUID | None = None
    personal_server: bool = False
    client_secret: SecretChange = Field(default_factory=SecretChange)
    # One-step static credentials: encrypted into the creator's grant in the same
    # transaction as the connection definition.
    credential_values: dict[str, SecretStr] | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def validate_auth(self) -> ConnectionWrite:
        secrets = (
            self.config.env
            if isinstance(self.config, ServerStdioMcpServerConfig)
            else self.config.headers
        )
        if secrets:
            raise ValueError("Submit credentials through the separate credentials action")
        if self.credential_values is not None:
            if self.auth.method != "static":
                raise ValueError("credential_values requires static authentication")
            if not self.credential_values:
                raise ValueError("credential_values must not be empty")
            values = {
                key: value.get_secret_value() for key, value in self.credential_values.items()
            }
            if isinstance(self.config, ServerStdioMcpServerConfig):
                if set(values) != set(self.auth.credential_keys):
                    raise ValueError(
                        "credential_values must match the declared credential keys"
                    )
                field = "env"
            else:
                field = "headers"
            parse_server_mcp_configs([{**self.config.storage_dict(), field: values}])
        if self.auth.method == "oauth" and isinstance(self.config, ServerStdioMcpServerConfig):
            raise ValueError("Managed OAuth requires HTTP; stdio servers may request browser login")
        if (
            self.auth.method == "static"
            and isinstance(self.config, ServerStdioMcpServerConfig)
            and not self.auth.credential_keys
        ):
            raise ValueError("Declare the credential environment variable names for stdio")
        return self


class ConnectionUpdate(ConnectionWrite):
    revision: int = Field(ge=1)


class ConnectionRevision(ConnectionModel):
    revision: int = Field(ge=1)


class ConnectionCredentials(ConnectionRevision):
    secrets: SecretChange


class ConnectionCapability(ConnectionModel):
    surface: Literal["tool", "resource", "resource_template", "prompt"]
    raw_name: str
    final_name: str
    enabled: bool


class ConnectionView(ConnectionModel):
    id: UUID
    device_id: UUID | None
    owner_user_id: UUID | None = None
    scope: Literal["org_server", "personal_server", "device"] = "org_server"
    name: str
    revision: int
    enabled: bool
    config: ServerMcpServerConfig
    auth: ConnectionAuth
    has_client_secret: bool
    can_manage: bool
    can_authorize: bool
    authorization: Literal["not_required", "login_required", "authorizing", "authorized"]
    availability: Literal["unchecked", "checking", "ready", "unavailable", "offline"]
    clear_pending: bool
    provider_revocation: Literal["revoked", "failed", "not_supported", "pending"] | None
    checked_at: datetime | None
    error: str | None
    catalog: SourceMcpServerCatalog | None
    capabilities: list[ConnectionCapability]
    attempt_id: UUID | None
    runtime: ServerMcpRuntimeSlot | None = None


class AuthorizationStarted(ConnectionModel):
    attempt_id: UUID


class AuthorizationView(ConnectionModel):
    kind: Literal["oauth", "browser"]
    id: UUID
    url: str | None


class DisconnectResult(ConnectionModel):
    local: Literal["cleared", "pending"]
    provider_revocation: Literal["revoked", "failed", "not_supported", "pending"]


class BrowserReply(ConnectionModel):
    accepted: bool


class McpConnectionGrantRequest(ConnectionModel):
    subject_kind: GrantSubjectKind
    subject_id: UUID


class McpConnectionGrantResponse(ConnectionModel):
    subject_kind: GrantSubjectKind
    subject_id: UUID
    subject_label: str | None = None
    granted_by: UUID | None = None
    created_at: datetime
