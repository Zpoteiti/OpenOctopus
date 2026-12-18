"""Request/response models for the unified Plugins API."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from openctopus_server.plugins.catalog import PluginKind

type PluginStatus = Literal[
    "not_installed",
    "ready",
    "login_required",
    "needs_key",
    "disabled",
    "unavailable",
]


class PluginModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class PluginOptionView(PluginModel):
    key: str = Field(description="Option key sent on enable/patch (api_key, services, read_only, region).")
    label: str
    kind: Literal["secret", "multiselect", "bool", "choice"]
    choices: list[str] = Field(default_factory=list)
    default: str | list[str] | bool | None = None
    required: bool = False


class PluginCatalogItem(PluginModel):
    plugin_id: str
    display_name: str
    kind: PluginKind
    category: str
    summary: str
    auth_kind: Literal["oauth", "static", "none"]
    admin_only: bool
    options: list[PluginOptionView]
    enabled: bool = Field(description="Whether this plugin is active for the current user.")
    installed: bool = Field(description="Whether a connection or installation exists.")
    status: PluginStatus
    available: bool = Field(description="Whether the plugin can work right now (e.g. sidecar configured).")
    connection_ids: list[UUID] = Field(default_factory=list)
    detail: str | None = Field(default=None, description="Human-readable state detail, when useful.")


class PluginEnableRequest(PluginModel):
    api_key: SecretStr | None = Field(
        default=None, max_length=4096, description="Static token or API key for the plugin."
    )
    services: list[str] | None = Field(
        default=None,
        max_length=8,
        description="Google Workspace sub-services to enable (google_workspace only).",
    )
    read_only: bool | None = Field(default=None, description="Restrict to read-only tools.")
    region: str | None = Field(default=None, max_length=32, description="Regional endpoint (logfire).")
    enabled: bool = Field(default=True, description="Set false to install in a disabled state.")

    @model_validator(mode="after")
    def validate_options(self) -> PluginEnableRequest:
        if self.services is not None and not self.services:
            raise ValueError("services must not be empty when provided")
        if self.region is not None and not self.region.strip():
            raise ValueError("region must not be blank")
        return self


class PluginPatchRequest(PluginModel):
    enabled: bool | None = None
    api_key: SecretStr | None = Field(default=None, max_length=4096)
    read_only: bool | None = None
    region: str | None = Field(default=None, max_length=32)
    services: list[str] | None = Field(default=None, max_length=8)

    @model_validator(mode="after")
    def validate_any_change(self) -> PluginPatchRequest:
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update")
        return self


class PluginEnableResult(PluginModel):
    plugin_id: str
    enabled: bool
    installed: bool
    status: PluginStatus
    connection_ids: list[UUID] = Field(default_factory=list)
    requires_login: bool = Field(
        default=False, description="True when an OAuth connection was created and needs login."
    )
    detail: str | None = None
