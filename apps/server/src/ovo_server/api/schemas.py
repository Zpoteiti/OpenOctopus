"""Pydantic request/response schemas for the v2 REST API.

Rule: model API keys are write-only inputs; every response carries the masked
form (``api_key_masked``) or a boolean (``api_key_set``) — never plaintext.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, EmailStr, Field, model_validator

# -- auth ----------------------------------------------------------------------


class SendRegisterCodeRequest(BaseModel):
    email: EmailStr
    invite_code: str = Field(default="", max_length=256)
    turnstile_token: str = Field(
        default="",
        validation_alias=AliasChoices("turnstile_token", "cf_turnstile_response"),
    )


class SendRegisterCodeResponse(BaseModel):
    sent: bool
    cooldown_seconds: int = 60
    expires_in_seconds: int = 600


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=256)
    display_name: str = Field(min_length=1, max_length=128)
    verification_code: str | None = Field(default=None, max_length=16)
    invite_code: str = Field(default="", max_length=256)
    turnstile_token: str = Field(
        default="",
        validation_alias=AliasChoices("turnstile_token", "cf_turnstile_response"),
    )


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class UserOut(BaseModel):
    id: uuid.UUID
    email: str
    display_name: str
    timezone: str | None = None
    enable_native_search: bool = True
    email_verified: bool = False
    default_permission_mode: str = "request_review"
    last_model_connection_id: uuid.UUID | None = None
    last_model_name: str | None = None
    last_model_variant: str | None = None
    favorite_models: list[str] = Field(default_factory=list)


class UserUpdateRequest(BaseModel):
    timezone: str | None = None


class UserPreferencesUpdateRequest(BaseModel):
    enable_native_search: bool | None = None
    default_permission_mode: Literal["read_only", "request_review", "turbo"] | None = None
    favorite_models: list[str] | None = None


class AuthResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    user: UserOut
    is_new_user: bool = False


# -- Step 7: OAuth login + email verification / password reset ----------------------


class OAuthProvidersOut(BaseModel):
    providers: list[str]
    email_enabled: bool


class OAuthStartOut(BaseModel):
    authorize_url: str
    state: str


class OAuthCodeRequest(BaseModel):
    code: str = Field(min_length=1, max_length=512)


class OAuthCompleteEmailRequest(BaseModel):
    pending_token: str = Field(min_length=1, max_length=512)
    email: EmailStr
    display_name: str | None = Field(default=None, max_length=128)


class OAuthVerifyLinkRequest(BaseModel):
    token: str = Field(min_length=1, max_length=512)


class VerifyEmailRequest(BaseModel):
    token: str = Field(min_length=1, max_length=512)


class ForgotPasswordRequest(BaseModel):
    email: EmailStr
    turnstile_token: str = Field(
        default="",
        validation_alias=AliasChoices("turnstile_token", "cf_turnstile_response"),
    )


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=1, max_length=512)
    new_password: str = Field(min_length=8, max_length=256)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1)
    new_password: str = Field(min_length=8, max_length=128)


class SendChangeEmailCodeRequest(BaseModel):
    new_email: EmailStr
    current_password: str = Field(min_length=1)


class ChangeEmailRequest(BaseModel):
    new_email: EmailStr
    current_password: str = Field(min_length=1)
    verification_code: str | None = Field(default=None, max_length=16)


# -- PATs ------------------------------------------------------------------------


class TokenCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    expires_at: datetime | None = None


class TokenOut(BaseModel):
    id: uuid.UUID
    name: str
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime | None


class TokenCreatedResponse(TokenOut):
    # Shown exactly once at creation; never retrievable afterwards.
    token: str


# -- teams ------------------------------------------------------------------------


class TeamCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    slug: str | None = Field(default=None, max_length=64)


class TeamUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    enable_native_search: bool | None = None
    searxng_url: str | None = Field(default=None, max_length=512)


class TeamOut(BaseModel):
    id: uuid.UUID
    name: str
    slug: str
    is_personal: bool
    created_at: datetime
    enable_native_search: bool = True
    searxng_url: str | None = None


class TeamMemberOut(BaseModel):
    user_id: uuid.UUID
    email: str
    display_name: str
    role: str


class SetMemberRoleRequest(BaseModel):
    role: Literal["owner", "admin", "member"]


class InviteCreateRequest(BaseModel):
    role: Literal["admin", "member"] = "member"
    max_uses: int | None = Field(default=None, ge=1)
    expires_at: datetime | None = None


class InviteOut(BaseModel):
    id: uuid.UUID
    team_id: uuid.UUID
    code: str
    role: str
    max_uses: int | None
    uses_count: int
    expires_at: datetime | None
    created_at: datetime


class JoinTeamRequest(BaseModel):
    code: str = Field(min_length=4, max_length=32)


# -- model configuration ------------------------------------------------------------


class ModelResolveOut(BaseModel):
    source: str
    provider: str
    model_name: str
    base_url: str | None
    api_key_set: bool


class ModelConfigTestRequest(BaseModel):
    """Payload of the lightweight connectivity probe (QA P2-10).

    Mirrors the Settings form: provider / model / optional key / optional base
    URL. When ``api_key`` is empty and ``team_id`` is given, the probe falls
    back to the team's resolved configuration. The plaintext key is used for
    ONE probe invocation and never echoed.
    """

    provider: str = Field(min_length=1, max_length=64)
    model_name: str = Field(default="", max_length=128)
    api_key: str | None = Field(default=None, max_length=512)
    base_url: str | None = Field(default=None, max_length=512)
    team_id: uuid.UUID | None = None
    connection_id: uuid.UUID | None = None


class ModelConfigTestOut(BaseModel):
    ok: bool
    provider: str
    model_name: str
    latency_ms: int | None = None
    reply_preview: str | None = None
    error: str | None = None


# -- sessions & conversations ------------------------------------------------------


class SessionCreateRequest(BaseModel):
    title: str = Field(default="New session", min_length=1, max_length=255)
    is_group: bool = False


class SessionUpdateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=255)


class SessionOut(BaseModel):
    id: uuid.UUID
    team_id: uuid.UUID
    title: str
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime
    unread_count: int = 0
    last_read_at: datetime | None = None
    is_group: bool = False
    kind: str = "session"
    parent_session_id: uuid.UUID | None = None


class SessionDetailOut(SessionOut):
    permission_mode: str
    session_permission_mode: str | None = None
    model_connection_id: uuid.UUID | None = None
    model_name: str | None = None
    model_variant: str | None = None
    is_running: bool = False
    active_thread_id: uuid.UUID | None = None


class SessionBatchDeleteRequest(BaseModel):
    session_ids: list[uuid.UUID] = Field(min_length=1, max_length=200)


class SessionBatchDeleteOut(BaseModel):
    deleted_ids: list[uuid.UUID]


class MessageOut(BaseModel):
    id: uuid.UUID
    session_id: uuid.UUID
    author_id: uuid.UUID | None
    role: str
    kind: str
    content: str
    tool_name: str | None
    tool_call_id: str | None
    detail: dict[str, Any] | None
    created_at: datetime


class OnboardingStartRequest(BaseModel):
    locale: str = Field(default="zh", max_length=16)


class OnboardingStartOut(BaseModel):
    started: bool
    awaiting_soul: bool
    messages: list[MessageOut]


class OnboardingCompleteRequest(BaseModel):
    assistant_name: str | None = Field(default=None, max_length=64)
    persona_notes: str | None = Field(default=None, max_length=1000)
    skipped: bool = False
    locale: str = Field(default="zh", max_length=16)
    connection_id: uuid.UUID | None = None
    model_name: str | None = None
    variant: str | None = None
    permission_mode: str | None = None


class OnboardingCompleteOut(BaseModel):
    completed: bool
    soul_updated: bool
    llm_triggered: bool
    has_model: bool
    messages: list[MessageOut]


class MessageCreateRequest(BaseModel):
    content: str = Field(min_length=1)
    connection_id: uuid.UUID | None = None
    model_name: str | None = Field(default=None, max_length=128)
    variant: str | None = Field(default=None, max_length=32)
    attachments: list[str] = Field(default_factory=list)
    # v2.1: per-message HITL override (falls back to the user default, then
    # the team policy, then "request_review").
    permission_mode: Literal["read_only", "request_review", "turbo"] | None = None
    # M4 browser brain: sanitized snapshot of the sender's Desktop Co-Browser
    # ({active_tab, tabs}); never merged into the visible message content.
    browser_context: dict[str, Any] | None = None


class ContextUsageOut(BaseModel):
    """Context-window usage snapshot for the composer meter."""

    used_tokens: int
    max_tokens: int
    percent: float
    auto_compact_threshold: float = 0.8


class AttachmentOut(BaseModel):
    path: str
    relative_path: str
    filename: str
    content_type: str
    size_bytes: int
    is_image: bool
    is_pdf: bool


class PendingMessageOut(BaseModel):
    id: uuid.UUID
    session_id: uuid.UUID
    user_id: uuid.UUID
    message_id: uuid.UUID | None
    content: str
    attachments: list[str]
    status: str
    priority: int
    created_at: datetime


class WithdrawPendingOut(BaseModel):
    id: uuid.UUID
    content: str
    attachments: list[str]


class InterruptOut(BaseModel):
    signalled: bool
    pending_id: uuid.UUID | None = None


class CompactSessionRequest(BaseModel):
    instructions: str | None = Field(default=None, max_length=2000)


class CompactSessionOut(BaseModel):
    compacted: bool
    reason: str | None = None
    messages_before: int
    summary_preview: str | None = None


class NewTopicRequest(BaseModel):
    label: str | None = Field(default=None, max_length=120)


class NewTopicOut(BaseModel):
    session_id: uuid.UUID
    active_thread_id: uuid.UUID
    message: MessageOut


class SideQuestCreateRequest(BaseModel):
    content: str = Field(min_length=1)
    connection_id: uuid.UUID | None = None
    model_name: str | None = Field(default=None, max_length=128)
    variant: str | None = Field(default=None, max_length=32)
    permission_mode: Literal["read_only", "request_review", "turbo"] | None = None


class SideQuestOut(BaseModel):
    session: SessionOut
    message: MessageOut


class RewindSessionRequest(BaseModel):
    message_id: uuid.UUID


class RewindSessionOut(BaseModel):
    rewound: bool
    deleted_count: int
    restored_content: str
    active_thread_id: uuid.UUID


class ChannelBindRedeemRequest(BaseModel):
    token: str = Field(min_length=1, max_length=256)


class ApprovalOut(BaseModel):
    session_id: uuid.UUID
    pending: bool
    actions: list[dict[str, Any]]
    allowed_decisions: list[str]


class ApprovalResolveRequest(BaseModel):
    decision: Literal["approve", "reject", "respond", "edit"]
    message: str | None = None
    secrets: dict[str, str] | None = None


# -- devices (Phase 2: pairing, capabilities, file browsing) ----------------------


class PairingCodeOut(BaseModel):
    """Pairing code shown exactly once; only the SHA-256 hash is persisted."""

    code: str
    expires_at: datetime
    ttl_seconds: int


class DeviceOut(BaseModel):
    id: uuid.UUID
    team_id: uuid.UUID
    user_id: uuid.UUID
    name: str
    platform: str
    allow_exec: bool
    allow_file_write: bool
    allow_web_fetch: bool
    allow_browser: bool
    allow_screen: bool = False
    allow_input: bool = False
    workspace_path: str | None = None
    last_seen_at: datetime | None
    online: bool
    effective_role: str | None = None
    display_name: str | None = None


class DeviceUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    allow_exec: bool | None = None
    allow_file_write: bool | None = None
    allow_web_fetch: bool | None = None
    allow_browser: bool | None = None
    allow_screen: bool | None = None
    allow_input: bool | None = None
    workspace_path: str | None = Field(default=None, max_length=512)


class FileEntryOut(BaseModel):
    path: str
    is_dir: bool
    size: int
    modified_at: str


class DeviceFileListOut(BaseModel):
    device_id: uuid.UUID
    # The normalized path actually queried — "" and "/" both surface as ".".
    path: str
    entries: list[FileEntryOut]


class DeviceFileReadOut(BaseModel):
    device_id: uuid.UUID
    path: str
    content: str | None
    start_line: int | None
    end_line: int | None
    total_lines: int | None
    next_offset: int | None
    no_lines_requested: bool


class FileWriteRequest(BaseModel):
    path: str
    content: str


class FileWriteOut(BaseModel):
    device_id: uuid.UUID
    path: str
    written: bool


# -- automations (Phase 2: cron / dream / heartbeat jobs) --------------------------


class AutomationCreateRequest(BaseModel):
    kind: Literal["cron", "dream", "heartbeat"] = "cron"
    name: str = Field(min_length=1, max_length=128)
    cron_expression: str = Field(min_length=5, max_length=64)
    prompt: str | None = Field(default=None, max_length=8000)
    session_id: uuid.UUID | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    model_connection_id: uuid.UUID | None = None
    model_name: str | None = Field(default=None, max_length=128)
    model_variant: str | None = Field(default=None, max_length=32)
    permission_mode: Literal["read_only", "request_review", "turbo"] | None = None


class AutomationUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    enabled: bool | None = None
    cron_expression: str | None = Field(default=None, min_length=5, max_length=64)
    prompt: str | None = Field(default=None, max_length=8000)
    model_connection_id: uuid.UUID | None = None
    model_name: str | None = Field(default=None, max_length=128)
    model_variant: str | None = Field(default=None, max_length=32)
    permission_mode: Literal["read_only", "request_review", "turbo"] | None = None


class AutomationOut(BaseModel):
    id: uuid.UUID
    team_id: uuid.UUID
    kind: str
    name: str
    cron_expression: str | None
    scheduled_at: datetime
    enabled: bool
    max_failures: int
    attempts: int
    consecutive_failures: int
    last_error: str | None
    last_run_at: datetime | None
    last_success_at: datetime | None
    created_at: datetime
    prompt: str | None = None
    model_connection_id: uuid.UUID | None = None
    model_name: str | None = None
    model_variant: str | None = None
    permission_mode: Literal["read_only", "request_review", "turbo"] | None = None


class AutomationRunOut(BaseModel):
    id: uuid.UUID
    job_id: uuid.UUID | None
    team_id: uuid.UUID
    kind: str
    status: str
    attempt: int
    error: str | None
    queued_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    detail: dict[str, Any] | None = None


class AutomationUnreadCountOut(BaseModel):
    count: int


class AutomationMarkReadRequest(BaseModel):
    job_id: uuid.UUID | None = None
    run_id: uuid.UUID | None = None


class AutomationApproveRequest(BaseModel):
    decision: Literal["approve", "reject", "respond", "edit"] = "approve"
    message: str | None = None
    secrets: dict[str, str] | None = None


# -- inbound webhooks (Phase 2) -------------------------------------------------------


class WebhookCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    session_id: uuid.UUID | None = None
    secret: str | None = Field(default=None, min_length=8, max_length=256)
    events: list[str] = Field(default_factory=lambda: ["*"])


class WebhookUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    events: list[str] | None = None
    enabled: bool | None = None


class WebhookOut(BaseModel):
    id: uuid.UUID
    team_id: uuid.UUID
    session_id: uuid.UUID | None
    name: str
    events: list[str]
    enabled: bool
    secret_set: bool
    secret_masked: str
    last_triggered_at: datetime | None
    created_at: datetime


class WebhookCreatedResponse(WebhookOut):
    # Shown exactly once at creation; GETs carry only the masked form.
    secret: str


class WebhookIngressAccepted(BaseModel):
    accepted: bool = True
    run_id: uuid.UUID
    hook_id: uuid.UUID


# -- IM channels (Phase 2) ----------------------------------------------------------


class ChannelConnectionCreateRequest(BaseModel):
    kind: Literal["discord", "telegram", "slack", "wecom", "wechat"]
    name: str = Field(min_length=1, max_length=128)
    credentials: dict[str, Any] = Field(default_factory=dict)
    group_policy: Literal["mention", "all", "ai_decides"] = "mention"


class ChannelConnectionUpdateRequest(BaseModel):
    """JSON body for PATCH connections — both fields optional."""

    enabled: bool | None = None
    group_policy: str | None = None


class ChannelConnectionOut(BaseModel):
    id: uuid.UUID
    team_id: uuid.UUID
    user_id: uuid.UUID
    kind: str
    name: str
    group_policy: str
    enabled: bool
    credentials_set: bool
    last_inbound_at: datetime | None
    created_at: datetime


class ChannelIdentityOut(BaseModel):
    id: uuid.UUID
    connection_id: uuid.UUID
    external_id: str
    display_name: str
    is_group: bool
    ovo_user_id: uuid.UUID | None
    last_seen_at: datetime | None


class ChannelIdentityLinkRequest(BaseModel):
    connection_id: uuid.UUID
    external_id: str = Field(min_length=1, max_length=255)
    display_name: str = Field(default="user", max_length=255)


class ChannelOutboundRequest(BaseModel):
    chat_id: str = Field(min_length=1, max_length=255)
    text: str = Field(min_length=1, max_length=8000)


class PersonalWeChatStatusOut(BaseModel):
    status: Literal["disconnected", "connected", "expired"]
    connection_id: uuid.UUID | None = None
    ilink_user_id: str | None = None
    ilink_bot_id: str | None = None
    last_error: str | None = None
    updated_at: datetime | None = None


class PersonalWeChatQRStartOut(BaseModel):
    session_id: uuid.UUID
    qrcode_data_uri: str
    qrcode_url: str
    expires_at: datetime


class PersonalWeChatQRPollOut(BaseModel):
    status: Literal["wait", "scaned", "confirmed", "expired"]
    connection: PersonalWeChatStatusOut | None = None


# -- three-tier MCP (Phase 2) ---------------------------------------------------------


class McpServerCreateRequest(BaseModel):
    tier: Literal["server", "personal_remote", "device"]
    name: str = Field(min_length=1, max_length=128)
    transport: str = "http"
    url: str | None = Field(default=None, max_length=512)
    device_id: uuid.UUID | None = None
    credentials: dict[str, Any] | None = None
    auth_mode: Literal["static", "oauth", "bearer", "none"] = "static"


class McpServerUpdateRequest(BaseModel):
    enabled: bool | None = None
    url: str | None = Field(default=None, max_length=512)
    credentials: dict[str, Any] | None = None
    auth_mode: Literal["static", "oauth", "bearer", "none"] | None = None


class McpServerOut(BaseModel):
    id: uuid.UUID
    team_id: uuid.UUID
    user_id: uuid.UUID | None
    tier: str
    name: str
    transport: str
    url: str | None
    device_id: uuid.UUID | None
    auth_mode: str = "static"
    credentials_set: bool
    credentials_masked: str
    enabled: bool
    created_at: datetime


class McpOAuthStartOut(BaseModel):
    authorization_url: str
    state: str


class McpOAuthStatusOut(BaseModel):
    server_id: uuid.UUID
    user_id: uuid.UUID
    authorized: bool


class DeviceExecRequest(BaseModel):
    command: str = Field(min_length=1)
    timeout: int | None = Field(default=None, ge=1, le=300)


class DeviceExecOut(BaseModel):
    device_id: uuid.UUID
    output: str
    exit_code: int
    truncated: bool


# -- per-workspace file CRUD + rich preview ----------------------------------------


class WorkspaceFileListOut(BaseModel):
    workspace_id: uuid.UUID
    path: str
    entries: list[FileEntryOut]


class WorkspaceFileReadOut(BaseModel):
    workspace_id: uuid.UUID
    path: str
    content: str | None
    start_line: int | None
    end_line: int | None
    total_lines: int | None
    next_offset: int | None
    no_lines_requested: bool


class WorkspaceFileWriteOut(BaseModel):
    workspace_id: uuid.UUID
    path: str
    written: bool


class WorkspaceMkdirRequest(BaseModel):
    path: str = Field(min_length=1, max_length=1024)


class WorkspacePathTransferRequest(BaseModel):
    source_path: str = Field(min_length=1, max_length=1024)
    destination_path: str = Field(min_length=1, max_length=1024)


class WorkspacePathTransferOut(BaseModel):
    workspace_id: uuid.UUID
    source_path: str
    destination_path: str


class WorkspaceFilePreviewOut(BaseModel):
    """Rich-preview descriptor for one workspace file (viewer-only reads)."""

    kind: Literal["markdown", "image", "pdf", "text", "binary"]
    filename: str
    content_type: str
    size_bytes: int
    raw_url: str
    markdown: str | None = None
    raw_text: str | None = None


# -- Step 4: multi-provider connections, usage, shares, workspaces, deletion ---


class ModelConnectionCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    provider: str = Field(min_length=1, max_length=64)
    api_key: str | None = None
    base_url: str | None = Field(default=None, max_length=512)
    default_model: str | None = Field(default=None, max_length=128)
    default_variant: str | None = Field(default=None, max_length=32)
    allowed_models: list[str] | None = None
    is_default: bool = False
    enabled: bool = True
    # v2.1: custom model metadata (declared by the owner; overrides catalog hints).
    context_window: int | None = Field(default=None, gt=0)
    supports_reasoning: bool | None = None
    reasoning_effort_levels: list[str] | None = None
    model_capabilities: list[str] | None = None
    cost_input_per_1m: float | None = Field(default=None, ge=0)
    cost_output_per_1m: float | None = Field(default=None, ge=0)
    cost_cache_read_per_1m: float | None = Field(default=None, ge=0)
    cost_cache_write_per_1m: float | None = Field(default=None, ge=0)


class ModelConnectionUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    api_key: str | None = None
    base_url: str | None = Field(default=None, max_length=512)
    default_model: str | None = Field(default=None, max_length=128)
    default_variant: str | None = Field(default=None, max_length=32)
    allowed_models: list[str] | None = None
    is_default: bool | None = None
    enabled: bool | None = None
    context_window: int | None = Field(default=None, gt=0)
    supports_reasoning: bool | None = None
    reasoning_effort_levels: list[str] | None = None
    model_capabilities: list[str] | None = None
    cost_input_per_1m: float | None = Field(default=None, ge=0)
    cost_output_per_1m: float | None = Field(default=None, ge=0)
    cost_cache_read_per_1m: float | None = Field(default=None, ge=0)
    cost_cache_write_per_1m: float | None = Field(default=None, ge=0)


class ModelConnectionOut(BaseModel):
    id: uuid.UUID
    owner_type: str
    owner_id: uuid.UUID
    name: str
    provider: str
    api_key_set: bool
    api_key_masked: str
    base_url: str | None
    default_model: str | None
    default_variant: str | None
    allowed_models: list[str] | None
    is_default: bool
    enabled: bool
    created_at: datetime
    updated_at: datetime
    # v2.1: custom model metadata + friendly owner label (org name / "Personal").
    context_window: int | None = None
    supports_reasoning: bool | None = None
    reasoning_effort_levels: list[str] | None = None
    model_capabilities: list[str] | None = None
    cost_input_per_1m: float | None = None
    cost_output_per_1m: float | None = None
    cost_cache_read_per_1m: float | None = None
    cost_cache_write_per_1m: float | None = None
    owner_name: str | None = None


class ConversationOut(BaseModel):
    id: uuid.UUID
    team_id: uuid.UUID
    team_name: str
    is_personal: bool
    is_group: bool
    channel_kind: str | None = None
    channel_name: str | None = None
    kind: str = "session"
    parent_session_id: uuid.UUID | None = None
    title: str
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime
    unread_count: int = 0


class ResourceShareCreateRequest(BaseModel):
    grantee_type: Literal["user", "org"]
    grantee_id: uuid.UUID | None = None
    grantee_email: str | None = Field(default=None, max_length=320)
    role: Literal["viewer", "editor", "owner"] = "viewer"

    @model_validator(mode="after")
    def _require_grantee_target(self) -> ResourceShareCreateRequest:
        if self.grantee_id is None and not (self.grantee_email and self.grantee_email.strip()):
            raise ValueError("grantee_id or grantee_email is required")
        return self


class ResourceShareOut(BaseModel):
    id: uuid.UUID
    resource_id: uuid.UUID
    grantee_type: str
    grantee_id: uuid.UUID
    role: str
    granted_by: uuid.UUID | None
    created_at: datetime


class TransferOwnershipRequest(BaseModel):
    new_owner_user_id: uuid.UUID | None = None
    new_owner_email: str | None = Field(default=None, max_length=320)

    @model_validator(mode="after")
    def _require_new_owner(self) -> TransferOwnershipRequest:
        if self.new_owner_user_id is None and not (
            self.new_owner_email and self.new_owner_email.strip()
        ):
            raise ValueError("new_owner_user_id or new_owner_email is required")
        return self


class WorkspaceCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    org_id: uuid.UUID | None = None


class WorkspaceOut(BaseModel):
    id: uuid.UUID
    name: str
    owner_user_id: uuid.UUID
    org_id: uuid.UUID | None
    s3_prefix: str
    is_default: bool
    effective_role: str | None = None
    created_at: datetime
    updated_at: datetime
    # v2.1: tree metadata for the workspace picker.
    owner_name: str | None = None
    org_name: str | None = None
    category: Literal["personal", "shared", "org"] = "personal"


# -- v2.1: org permission groups ---------------------------------------------------


class OrgGroupCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    # List of resource UUIDs; None/omitted = every org resource of that kind allowed.
    allowed_model_connection_ids: list[uuid.UUID] | None = None
    device_access: Literal["none", "viewer", "editor"] = "viewer"
    allowed_device_ids: list[uuid.UUID] | None = None
    workspace_access: Literal["none", "viewer", "editor"] = "viewer"
    allowed_workspace_ids: list[uuid.UUID] | None = None


class OrgGroupUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    allowed_model_connection_ids: list[uuid.UUID] | None = None
    device_access: Literal["none", "viewer", "editor"] | None = None
    allowed_device_ids: list[uuid.UUID] | None = None
    workspace_access: Literal["none", "viewer", "editor"] | None = None
    allowed_workspace_ids: list[uuid.UUID] | None = None


class OrgGroupOut(BaseModel):
    id: uuid.UUID
    team_id: uuid.UUID
    name: str
    allowed_model_connection_ids: list[uuid.UUID] | None
    device_access: str
    allowed_device_ids: list[uuid.UUID] | None = None
    workspace_access: str
    allowed_workspace_ids: list[uuid.UUID] | None = None
    member_user_ids: list[uuid.UUID] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class ResourceDisposition(BaseModel):
    id: uuid.UUID
    action: Literal["transfer", "delete"]
    target_user_id: uuid.UUID | None = None


class OwnedResourcesOut(BaseModel):
    devices: list[dict[str, Any]]
    workspaces: list[dict[str, Any]]


class DeleteAccountRequest(BaseModel):
    password: str = Field(min_length=1)
    device_dispositions: list[ResourceDisposition] = Field(default_factory=list)
    workspace_dispositions: list[ResourceDisposition] = Field(default_factory=list)


# -- Step 6 enablers: self-service audit + built-in skills -------------------------


class AuditLogOut(BaseModel):
    id: int
    team_id: uuid.UUID | None
    user_id: uuid.UUID | None
    session_id: uuid.UUID | None
    action: str
    resource: str
    detail: dict[str, Any] | None
    created_at: datetime


class SkillFileOut(BaseModel):
    """One file inside a skill folder (v2.1 recursive skills tree)."""

    relative_path: str
    path: str
    content: str
    is_entry: bool = False


class SkillOut(BaseModel):
    name: str
    path: str
    description: str
    content: str
    read_only: bool = True
    files: list[SkillFileOut] = Field(default_factory=list)


# -- M4.4 voice backend + session cancel --------------------------------------------


class VoiceTranscriptionOut(BaseModel):
    text: str
    language: str | None = None
    duration_seconds: float | None = None


class VoiceTtsRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4096)
    model_connection_id: uuid.UUID | None = None
    model: str | None = Field(default=None, max_length=128)
    voice: str | None = Field(default=None, max_length=64)
    format: Literal["mp3", "wav", "opus"] = "mp3"


class VoiceRealtimeTokenRequest(BaseModel):
    model_connection_id: uuid.UUID
    model: str = Field(min_length=1, max_length=128)
    team_id: uuid.UUID | None = None
    session_id: uuid.UUID | None = None
    voice: str | None = Field(default=None, max_length=64)


class VoiceRealtimeTokenOut(BaseModel):
    provider: Literal["openai_realtime", "gemini_live"]
    client_secret: str
    expires_at: int | float | str | None = None
    endpoint_url: str
    model: str
    tools_schema: list[dict[str, Any]] = Field(default_factory=list)


class SessionCancelOut(BaseModel):
    cancelled: bool
    session_id: str
