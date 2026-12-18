"""Official built-in plugin catalog: the single source of truth for M3-PR3.

Category A plugins are Remote MCP presets that reuse the existing
``mcp_connections`` machinery (per-user OAuth DCR / encrypted credentials,
SSRF guard, progressive disclosure). Category B plugins are native
capabilities mounted by the chat runtime. Category C plugins are Admin
system-level safety and budget guardrails stored in ``system_config``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

type PluginKind = Literal["remote_mcp", "native", "guardrail"]
type PluginAuthKind = Literal["oauth", "static", "none"]
type PluginCategory = Literal[
    "browser_web",
    "productivity",
    "developer",
    "collaboration",
    "analytics",
    "crm",
    "meetings",
    "support",
    "content",
    "observability",
    "core",
    "safety",
]


@dataclass(frozen=True, slots=True)
class PluginService:
    """One selectable Google Workspace sub-service endpoint."""

    key: str
    label: str
    endpoint: str


@dataclass(frozen=True, slots=True)
class PluginRegion:
    """One selectable regional endpoint variant."""

    key: str
    label: str
    endpoint: str


@dataclass(frozen=True, slots=True)
class PluginSpec:
    """Static definition of one built-in plugin."""

    plugin_id: str
    display_name: str
    kind: PluginKind
    category: PluginCategory
    summary: str
    auth_kind: PluginAuthKind = "none"
    endpoint: str | None = None
    regions: tuple[PluginRegion, ...] = ()
    services: tuple[PluginService, ...] = ()
    default_services: tuple[str, ...] = ()
    supports_read_only: bool = False
    read_only_endpoint_suffix: str | None = None
    read_only_header: str | None = None
    credential_header: str = "Authorization"
    bearer_token: bool = False
    connection_name: str = ""
    admin_only: bool = False
    default_enabled: bool = False


GOOGLE_WORKSPACE_SERVICES: tuple[PluginService, ...] = (
    PluginService("gmail", "Gmail", "https://gmailmcp.googleapis.com/mcp/v1"),
    PluginService("drive", "Google Drive", "https://drivemcp.googleapis.com/mcp/v1"),
    PluginService("docs", "Google Docs", "https://docsmcp.googleapis.com/mcp/v1"),
    PluginService("sheets", "Google Sheets", "https://sheetsmcp.googleapis.com/mcp/v1"),
    PluginService("slides", "Google Slides", "https://slidesmcp.googleapis.com/mcp/v1"),
    PluginService("calendar", "Google Calendar", "https://calendarmcp.googleapis.com/mcp/v1"),
    PluginService("chat", "Google Chat", "https://chatmcp.googleapis.com/mcp/v1"),
    PluginService("people", "Google People", "https://people.googleapis.com/mcp/v1"),
)
"""Google Workspace sub-services, mirroring pydantic-ai-harness google_workspace."""

GOOGLE_WORKSPACE_DEFAULT_SERVICES: tuple[str, ...] = ("gmail", "drive", "calendar")

PLUGIN_CATALOG: tuple[PluginSpec, ...] = (
    # ---- Category A: Remote MCP official presets --------------------------
    PluginSpec(
        plugin_id="google_workspace",
        display_name="Google Workspace",
        kind="remote_mcp",
        category="productivity",
        summary=(
            "Gmail, Drive, Calendar, Docs, Sheets, Slides, Chat and People through "
            "Google's hosted MCP servers. Pick the products you want."
        ),
        auth_kind="oauth",
        services=GOOGLE_WORKSPACE_SERVICES,
        default_services=GOOGLE_WORKSPACE_DEFAULT_SERVICES,
        connection_name="google_",
    ),
    PluginSpec(
        plugin_id="github",
        display_name="GitHub",
        kind="remote_mcp",
        category="developer",
        summary="Read and change GitHub resources with the permissions of your token.",
        auth_kind="static",
        endpoint="https://api.githubcopilot.com/mcp/",
        supports_read_only=True,
        read_only_header="x-mcp-readonly",
        bearer_token=True,
        connection_name="github",
    ),
    PluginSpec(
        plugin_id="notion",
        display_name="Notion",
        kind="remote_mcp",
        category="productivity",
        summary="Search and change Notion workspace content.",
        auth_kind="oauth",
        endpoint="https://mcp.notion.com/mcp",
        supports_read_only=True,
        connection_name="notion",
    ),
    PluginSpec(
        plugin_id="linear",
        display_name="Linear",
        kind="remote_mcp",
        category="developer",
        summary="Manage Linear issues and projects.",
        auth_kind="oauth",
        endpoint="https://mcp.linear.app/mcp",
        supports_read_only=True,
        read_only_endpoint_suffix="/readonly",
        connection_name="linear",
    ),
    PluginSpec(
        plugin_id="slack_mcp",
        display_name="Slack Workspace",
        kind="remote_mcp",
        category="collaboration",
        summary=(
            "Actively search and post in Slack (distinct from the Slack channel "
            "bot binding)."
        ),
        auth_kind="oauth",
        endpoint="https://mcp.slack.com/mcp",
        supports_read_only=True,
        connection_name="slack",
    ),
    PluginSpec(
        plugin_id="posthog",
        display_name="PostHog",
        kind="remote_mcp",
        category="analytics",
        summary="Query product analytics from PostHog Cloud.",
        auth_kind="oauth",
        endpoint="https://mcp.posthog.com/mcp",
        connection_name="posthog",
    ),
    PluginSpec(
        plugin_id="day_ai",
        display_name="Day AI",
        kind="remote_mcp",
        category="crm",
        summary="Read and update your Day AI CRM notes and pipelines.",
        auth_kind="oauth",
        endpoint="https://day.ai/api/mcp",
        connection_name="day-ai",
    ),
    PluginSpec(
        plugin_id="grain",
        display_name="Grain",
        kind="remote_mcp",
        category="meetings",
        summary="Search meeting recordings, transcripts and notes in Grain.",
        auth_kind="oauth",
        endpoint="https://api.grain.com/_/mcp",
        connection_name="grain",
    ),
    PluginSpec(
        plugin_id="pylon",
        display_name="Pylon",
        kind="remote_mcp",
        category="support",
        summary="Look up and act on customer support tickets in Pylon.",
        auth_kind="oauth",
        endpoint="https://mcp.usepylon.com",
        connection_name="pylon",
    ),
    PluginSpec(
        plugin_id="ordinal",
        display_name="Ordinal",
        kind="remote_mcp",
        category="content",
        summary="Work with Ordinal content operations.",
        auth_kind="oauth",
        endpoint="https://app.tryordinal.com/mcp",
        connection_name="ordinal",
    ),
    PluginSpec(
        plugin_id="logfire",
        display_name="Pydantic Logfire",
        kind="remote_mcp",
        category="observability",
        summary="Query Logfire telemetry with a read token (US or EU region).",
        auth_kind="static",
        endpoint="https://logfire-us.pydantic.dev/mcp",
        regions=(
            PluginRegion("us", "United States", "https://logfire-us.pydantic.dev/mcp"),
            PluginRegion("eu", "European Union", "https://logfire-eu.pydantic.dev/mcp"),
        ),
        bearer_token=True,
        connection_name="logfire",
    ),
    # ---- Category B: native capabilities ----------------------------------
    PluginSpec(
        plugin_id="browser",
        display_name="Cloud Browser",
        kind="native",
        category="browser_web",
        summary=(
            "Cloud Chromium (@browser) for JavaScript-heavy pages, clicks, "
            "screenshots, and console/network inspection."
        ),
        auth_kind="none",
        default_enabled=True,
    ),
    PluginSpec(
        plugin_id="exa",
        display_name="Exa AI Search",
        kind="native",
        category="browser_web",
        summary=(
            "Neural web research via the Exa API: excerpted search, full-page "
            "reads, and optional deep search."
        ),
        auth_kind="static",
        credential_header="",
        bearer_token=False,
    ),
    PluginSpec(
        plugin_id="youdotcom",
        display_name="You.com Search",
        kind="native",
        category="browser_web",
        summary=(
            "Web search and page reads via the You.com API with query-relevant "
            "excerpts."
        ),
        auth_kind="static",
        credential_header="",
        bearer_token=False,
    ),
    PluginSpec(
        plugin_id="planning",
        display_name="Task Planning",
        kind="native",
        category="core",
        summary=(
            "Persistent task plans for complex multi-step work, stored per "
            "conversation."
        ),
        auth_kind="none",
        default_enabled=True,
    ),
    # ---- Category C: Admin guardrails -------------------------------------
    PluginSpec(
        plugin_id="prompt_injection_defender",
        display_name="Prompt Injection Defender",
        kind="guardrail",
        category="safety",
        summary=(
            "Classify tool results for indirect prompt injection and withhold "
            "high-risk results."
        ),
        auth_kind="none",
        admin_only=True,
    ),
    PluginSpec(
        plugin_id="spend_limits",
        display_name="Spend Limits",
        kind="guardrail",
        category="safety",
        summary=(
            "Per-user daily USD and token budgets that gracefully stop a run "
            "once a window is spent."
        ),
        auth_kind="none",
        admin_only=True,
    ),
)

_PLUGIN_INDEX: dict[str, PluginSpec] = {spec.plugin_id: spec for spec in PLUGIN_CATALOG}


def get_plugin_spec(plugin_id: str) -> PluginSpec | None:
    """Return the catalog spec for `plugin_id`, or None when unknown."""
    return _PLUGIN_INDEX.get(plugin_id)


NATIVE_PLUGINS: frozenset[str] = frozenset({"browser", "exa", "youdotcom"})
"""Plugins whose enablement state lives in ``plugin_installations``."""

GUARDRAIL_PLUGINS: frozenset[str] = frozenset(
    {"prompt_injection_defender", "spend_limits"}
)
"""Admin system-level guardrails stored in ``system_config``."""


def connection_name_for(spec: PluginSpec, service: str | None = None) -> str:
    """Return the MCP connection name an enable creates for `spec`."""
    if spec.plugin_id == "google_workspace":
        assert service is not None
        return f"{spec.connection_name}{service}"
    return spec.connection_name


def endpoint_for(spec: PluginSpec, *, region: str | None = None, read_only: bool = False) -> str:
    """Resolve the MCP endpoint URL for `spec`, applying region/read-only choices."""
    if spec.plugin_id == "google_workspace":
        raise ValueError("google_workspace resolves endpoints per service")
    if region:
        for candidate in spec.regions:
            if candidate.key == region:
                url = candidate.endpoint
                break
        else:
            raise ValueError(f"unknown region {region!r}")
    elif spec.endpoint:
        url = spec.endpoint
    else:
        raise ValueError("plugin has no endpoint")
    if read_only and spec.read_only_endpoint_suffix and not url.endswith(
        spec.read_only_endpoint_suffix
    ):
        url = url + spec.read_only_endpoint_suffix
    return url
