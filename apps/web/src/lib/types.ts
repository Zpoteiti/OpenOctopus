/** OpenOctopus v2 API contract types (mirror of apps/server/src/ovo_server/api/schemas.py). */

export type PermissionMode = "read_only" | "request_review" | "turbo";

export interface User {
  id: string;
  email: string;
  display_name: string;
  /** PR #152: IANA timezone used for local timestamps and schedules. */
  timezone?: string | null;
  enable_native_search?: boolean;
  /** v2.1: personal default that seeds the per-message composer selector. */
  default_permission_mode?: PermissionMode;
  /** PR B: cross-device last-used model default for new sessions. */
  last_model_connection_id?: string | null;
  last_model_name?: string | null;
  last_model_variant?: string | null;
  /** PR B: backend-synced favorite models (pinned in Web and channel /models). */
  favorite_models?: string[];
  /** Step 7: false until the address is verified (drives the app banner). */
  email_verified?: boolean;
}

export interface AuthResponse {
  access_token: string;
  token_type: string;
  user: User;
  is_new_user?: boolean;
}

/** Public auth capabilities (GET /auth/config). */
export interface AuthConfig {
  invite_code_required: boolean;
  turnstile_site_key: string;
}

export interface Team {
  id: string;
  name: string;
  slug: string;
  is_personal: boolean;
  created_at: string;
  enable_native_search?: boolean;
  searxng_url?: string | null;
}

export interface TeamMember {
  user_id: string;
  email: string;
  display_name: string;
  role: string;
}

export interface Invite {
  id: string;
  team_id: string;
  code: string;
  role: string;
  max_uses: number | null;
  uses_count: number;
  expires_at: string | null;
  created_at: string;
}

export interface ModelResolve {
  source: string;
  provider: string;
  model_name: string;
  base_url: string | null;
  api_key_set: boolean;
}

/** QA P2-10: result of the lightweight model connectivity probe. */
export interface ModelConfigTest {
  ok: boolean;
  provider: string;
  model_name: string;
  latency_ms: number | null;
  reply_preview: string | null;
  error: string | null;
}

export interface Session {
  id: string;
  team_id: string;
  title: string;
  created_by: string;
  created_at: string;
  updated_at: string;
  unread_count: number;
  last_read_at: string | null;
  permission_mode?: string;
  session_permission_mode?: string | null;
  model_connection_id?: string | null;
  model_name?: string | null;
  model_variant?: string | null;
  is_group?: boolean;
  is_running?: boolean;
  kind?: "main" | "channel" | "side_quest" | "session" | string;
  parent_session_id?: string | null;
  active_thread_id?: string | null;
}

export interface Message {
  id: string;
  session_id: string;
  author_id: string | null;
  role: string;
  kind: string;
  content: string;
  tool_name: string | null;
  tool_call_id: string | null;
  detail: Record<string, unknown> | null;
  created_at: string;
}

export interface OnboardingStartOut {
  started: boolean;
  awaiting_soul: boolean;
  messages: Message[];
}

export interface OnboardingCompletePayload {
  assistant_name?: string | null;
  persona_notes?: string | null;
  skipped?: boolean;
  locale?: string;
  connection_id?: string | null;
  model_name?: string | null;
  variant?: string | null;
  permission_mode?: PermissionMode | string | null;
}

export interface OnboardingCompleteOut {
  completed: boolean;
  soul_updated: boolean;
  llm_triggered: boolean;
  has_model: boolean;
  messages: Message[];
}

/** Step 5 Wave 5A: one uploaded attachment (POST /teams/:teamId/attachments). */
export interface AttachmentOut {
  path: string;
  relative_path: string;
  filename: string;
  content_type: string;
  size_bytes: number;
  is_image: boolean;
  is_pdf: boolean;
}

/** Active Co-Browser tabs attached to a chat turn (sanitized, no internals). */
export interface BrowserContextTab {
  id: string;
  title: string;
  url: string;
  active: boolean;
}

export interface BrowserContextPayload {
  active_tab?: { id: string; title: string; url: string };
  tabs?: BrowserContextTab[];
}

/** Optional per-message routing (connection / model / variant / attachments). */
export interface SendMessageOptions {
  connection_id?: string | null;
  model_name?: string | null;
  variant?: string | null;
  attachments?: string[];
  /** v2.1: per-message permission mode override. */
  permission_mode?: PermissionMode | null;
  /** Desktop: active Co-Browser tab context for this turn. */
  browser_context?: BrowserContextPayload;
}

/** Step 5 Wave 5B: manual context compaction result (POST .../compact). */
export interface CompactSessionOut {
  compacted: boolean;
  reason?: string | null;
  messages_before: number;
  summary_preview?: string | null;
}

export interface NewTopicOut {
  session_id: string;
  active_thread_id: string;
  message: Message;
}

export interface SideQuestOut {
  session: Session;
  message: Message;
}

export interface RewindSessionOut {
  rewound: boolean;
  deleted_count: number;
  restored_content: string;
  active_thread_id: string;
}

export interface ActiveSideQuest {
  sessionId: string;
  teamId: string;
  question: string;
  answer: string;
  active: boolean;
  error?: string | null;
  trace?: WorkTraceStep[];
  timeline?: TimelineBlock[];
}

export interface Approval {
  session_id: string;
  pending: boolean;
  actions: Array<Record<string, unknown>>;
  allowed_decisions: string[];
}

export interface PairingCode {
  code: string;
  expires_at: string;
  ttl_seconds: number;
}

export interface Device {
  id: string;
  team_id: string;
  user_id: string;
  name: string;
  platform: string;
  allow_exec: boolean;
  allow_file_write: boolean;
  allow_web_fetch: boolean;
  allow_browser: boolean;
  /** Native desktop GUI control (default OFF; high-risk). */
  allow_screen?: boolean;
  /** Native desktop keyboard/mouse input (default OFF; high-risk). */
  allow_input?: boolean;
  last_seen_at: string | null;
  online: boolean;
  workspace_path?: string | null;
  effective_role?: string | null;
  display_name?: string | null;
}

export interface FileEntry {
  path: string;
  is_dir: boolean;
  size: number;
  modified_at: string;
}

export interface DeviceFileList {
  device_id: string;
  path: string;
  entries: FileEntry[];
}

export interface DeviceFileRead {
  device_id: string;
  path: string;
  content: string | null;
  start_line: number | null;
  end_line: number | null;
  total_lines: number | null;
  next_offset: number | null;
  no_lines_requested: boolean;
}

export interface DeviceExecResult {
  device_id: string;
  output: string;
  exit_code: number;
  truncated: boolean;
}

export interface AutomationJob {
  id: string;
  team_id: string;
  kind: string;
  name: string;
  cron_expression: string | null;
  scheduled_at: string;
  enabled: boolean;
  max_failures: number;
  attempts: number;
  consecutive_failures: number;
  last_error: string | null;
  last_run_at: string | null;
  last_success_at: string | null;
  created_at: string;
  prompt?: string | null;
  model_connection_id?: string | null;
  model_name?: string | null;
  model_variant?: string | null;
  permission_mode?: PermissionMode | null;
}

export interface AutomationRunDetail {
  thread_id?: string;
  session_id?: string;
  final_text?: string;
  work_trace?: unknown;
  timeline?: unknown;
  interrupted?: boolean;
  pending_actions?: Array<Record<string, unknown>>;
  allowed_decisions?: string[];
  no_action?: boolean;
  read_at?: string | null;
  [key: string]: unknown;
}

export interface AutomationRun {
  id: string;
  job_id: string | null;
  team_id: string;
  kind: string;
  status: string;
  attempt: number;
  error: string | null;
  queued_at: string;
  started_at: string | null;
  finished_at: string | null;
  detail?: AutomationRunDetail | null;
}

export interface AutomationUnreadCount {
  count: number;
}

export interface AutomationApproveInput {
  decision?: string;
  message?: string | null;
  secrets?: Record<string, string>;
}

export interface Webhook {
  id: string;
  team_id: string;
  session_id: string | null;
  name: string;
  events: string[];
  enabled: boolean;
  secret_set: boolean;
  secret_masked: string;
  last_triggered_at: string | null;
  created_at: string;
  secret?: string;
}

export interface McpServer {
  id: string;
  team_id: string;
  user_id: string | null;
  tier: string;
  name: string;
  transport: string;
  url: string | null;
  device_id: string | null;
  credentials_set: boolean;
  credentials_masked?: string;
  /** Step 5B: "static" (API key) or "oauth" (per-user PKCE). */
  auth_mode?: string;
  enabled: boolean;
  created_at: string;
  last_used_at: string | null;
}

export interface MemoryDocument {
  document_key: string;
  version: number;
  content: string;
  item_id: string;
  created_at: string;
}

/** Step 5 Wave 5B: all versions of one memory document (GET .../history), newest first. */
export interface MemoryDocumentHistory {
  document_key: string;
  versions: MemoryDocument[];
}

export interface MemoryNote {
  id: string;
  kind: string;
  content: string;
  created_at: string;
}

export interface MemorySearchHit {
  item_id: string;
  kind: string;
  content: string;
  document_key: string | null;
  version: number;
  score: number;
  channels: string[];
}

export interface ApiToken {
  id: string;
  name: string;
  created_at: string;
  last_used_at: string | null;
  expires_at: string | null;
}

export interface ChannelConnection {
  id: string;
  team_id: string;
  user_id: string;
  kind: string;
  name: string;
  group_policy: string;
  enabled: boolean;
  credentials_set: boolean;
  last_inbound_at: string | null;
  created_at?: string;
}

/** One frame of the NATS-backed session event stream (SSE payload). */
export type WorkTraceStep =
  | { kind: "reasoning"; text: string }
  | {
      kind: "tool_call";
      id?: string;
      name: string;
      args?: unknown;
      result?: string;
      status?: "running" | "done";
    }
  | {
      kind: "approval";
      decision: string;
      actions: Array<{ name?: string; args?: unknown }>;
    };

export type TimelineBlock = WorkTraceStep | { kind: "text"; text: string };

export interface SessionEvent {
  type: string;
  team_id?: string;
  session_id?: string;
  text?: string;
  message_id?: string;
  role?: string;
  error?: string;
  actions?: Array<Record<string, unknown>>;
  allowed_decisions?: string[];
  decisions?: string[];
  channel?: string;
  tool_call_id?: string;
  name?: string;
  args?: unknown;
  result?: string;
  title?: string;
  [key: string]: unknown;
}

// -- Step 4: cross-team conversations, model catalog/connections, usage ledger,
//    resource sharing, workspaces and account deletion -------------------------

/** One row of the cross-team conversation index (GET /conversations). */
export interface ConversationItem {
  id: string;
  team_id: string;
  team_name: string;
  is_personal: boolean;
  is_group: boolean;
  channel_kind: string | null;
  channel_name?: string | null;
  kind?: "main" | "channel" | "side_quest" | "session" | string;
  parent_session_id?: string | null;
  title: string;
  created_by: string;
  created_at: string;
  updated_at: string;
  unread_count: number;
}

/** One model entry inside a provider catalog (GET /models/catalog). */
export interface ModelCatalogSpec {
  id: string;
  name: string;
  max_input_tokens: number | null;
  max_output_tokens: number | null;
  image_inputs: boolean;
  pdf_inputs: boolean;
  audio_inputs: boolean;
  video_inputs: boolean;
  reasoning_output: boolean;
  reasoning_effort_levels: string[];
  cost_input_per_1m: number | null;
  cost_output_per_1m: number | null;
  cost_cache_read_per_1m: number | null;
  tool_calling: boolean;
  capabilities?: ModelCapability[];
}

/** One provider preset inside the LiteLLM-backed model catalog. */
export interface ModelCatalogProvider {
  id: string;
  label: string;
  default_base_url: string | null;
  requires_api_key: boolean;
  protocol?: string;
  models: ModelCatalogSpec[];
}

/** Capability tags that route model connections to chat / voice / vision flows. */
export type ModelCapability =
  | "chat"
  | "vision"
  | "voice_realtime"
  | "stt"
  | "tts"
  | "fast_decision";

/** A user- or org-owned model connection (BYOK / org pool). */
export interface ModelConnection {
  id: string;
  owner_type: "user" | "org";
  owner_id: string;
  name: string;
  provider: string;
  api_key_set: boolean;
  api_key_masked: string;
  base_url: string | null;
  default_model: string | null;
  default_variant: string | null;
  allowed_models: string[] | null;
  is_default: boolean;
  enabled: boolean;
  created_at: string;
  updated_at: string;
  /** v2.1 metadata (auto-filled from models.dev for catalog providers). */
  context_window?: number | null;
  supports_reasoning?: boolean | null;
  reasoning_effort_levels?: string[] | null;
  cost_input_per_1m?: number | null;
  cost_output_per_1m?: number | null;
  cost_cache_read_per_1m?: number | null;
  cost_cache_write_per_1m?: number | null;
  /** Capability tags (missing/empty is treated as `["chat"]`). */
  model_capabilities?: ModelCapability[] | null;
  /** Display name of the owner (person or organization) — used to group pickers. */
  owner_name?: string | null;
}

/** Create/update payload for a model connection. */
export interface ModelConnectionInput {
  name: string;
  provider: string;
  api_key?: string | null;
  base_url?: string | null;
  default_model?: string | null;
  default_variant?: string | null;
  allowed_models?: string[] | null;
  is_default?: boolean;
  enabled?: boolean;
  context_window?: number | null;
  supports_reasoning?: boolean | null;
  reasoning_effort_levels?: string[] | null;
  cost_input_per_1m?: number | null;
  cost_output_per_1m?: number | null;
  cost_cache_read_per_1m?: number | null;
  cost_cache_write_per_1m?: number | null;
  model_capabilities?: ModelCapability[] | null;
}

/** Model connections callable by the user inside one team context. */
export interface AvailableModelsResponse {
  org: ModelConnection[];
  personal: ModelConnection[];
}

/** Aggregated token/cost counters over one usage bucket. */
export interface UsageBucket {
  calls: number;
  input_tokens: number;
  output_tokens: number;
  cached_input_tokens: number;
  reasoning_tokens: number;
  total_tokens: number;
  estimated_cost_usd: number;
}

/** One immutable row of the usage ledger. */
export interface UsageLedgerRow {
  id: string;
  billed_to: string;
  billed_org_id: string | null;
  invoker_user_id: string | null;
  session_id: string | null;
  connection_id: string | null;
  provider: string;
  model_name: string;
  variant: string | null;
  input_tokens: number;
  output_tokens: number;
  cached_input_tokens: number;
  reasoning_tokens: number;
  total_tokens: number;
  estimated_cost_usd: number;
  created_at: string;
}

/** Per-user usage summary (GET /me/usage). */
export interface UserUsageSummary {
  days: number;
  self_funded: UsageBucket;
  org_funded: UsageBucket;
  recent: UsageLedgerRow[];
}

/** Per-org usage summary (GET /teams/:teamId/usage). */
export interface OrgUsageSummary {
  org_id: string;
  days: number;
  total: UsageBucket;
  recent: UsageLedgerRow[];
}

export type UsageRange = "all" | "30d" | "7d";

export interface UsageModelStat {
  provider: string;
  model_name: string;
  calls: number;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  estimated_cost_usd: number;
}

export interface UsageHeatmapDay {
  date: string;
  calls: number;
  tokens: number;
}

export interface OrgMemberUsage {
  user_id: string;
  display_name: string;
  email: string;
  role: string;
  calls: number;
  total_tokens: number;
  estimated_cost_usd: number;
}

export interface UsageOverview {
  scope: "me" | "org";
  org_id: string | null;
  range: UsageRange;
  tz_offset_minutes: number;
  sessions: number;
  messages: number;
  calls: number;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  estimated_cost_usd: number;
  active_days: number;
  peak_hour: number | null;
  favorite_model: string | null;
  models: UsageModelStat[];
  heatmap_start: string;
  heatmap_end: string;
  heatmap: UsageHeatmapDay[];
  members?: OrgMemberUsage[];
  target_user?: { user_id: string; display_name: string; role: string };
}

/** One grant of a shared resource (device or workspace) to a user or org. */
export interface ResourceShare {
  id: string;
  resource_id: string;
  grantee_type: "user" | "org";
  grantee_id: string;
  role: "viewer" | "editor" | "owner";
  granted_by: string | null;
  created_at: string;
}

/** A personal cloud workspace (GET /workspaces). */
export interface WorkspaceItem {
  id: string;
  name: string;
  owner_user_id: string;
  org_id: string | null;
  s3_prefix: string;
  is_default: boolean;
  effective_role: string | null;
  created_at: string;
  updated_at: string;
  /** v2.1: display names + category powering the 3-pane explorer tree. */
  owner_name?: string | null;
  org_name?: string | null;
  category?: "personal" | "shared" | "org";
}

// -- v2.1: context usage, org permission groups, rich file previews ---------------

/** Session context-window usage (GET .../sessions/:sid/context-usage). */
export interface ContextUsageOut {
  used_tokens: number;
  max_tokens: number;
  /** Percentage of `max_tokens` consumed (0-100). */
  percent: number;
  /** Ratio at which compaction runs silently (defaults to 0.8). */
  auto_compact_threshold?: number;
}

/** One RBAC permission group inside an organization. */
export interface OrgGroup {
  id: string;
  team_id: string;
  name: string;
  /** Org model connections the group may spend (`null` = all org models). */
  allowed_model_connection_ids: string[] | null;
  /** Device access tier: "none" | "viewer" | "editor". */
  device_access: string;
  /** Explicit org device UUID allowlist (`null` = all org devices). */
  allowed_device_ids?: string[] | null;
  /** Workspace access tier: "none" | "viewer" | "editor". */
  workspace_access: string;
  /** Explicit org workspace UUID allowlist (`null` = all org workspaces). */
  allowed_workspace_ids?: string[] | null;
  member_user_ids: string[];
  created_at?: string;
  updated_at?: string;
}

/** Create/update payload for an org permission group. */
export interface OrgGroupInput {
  name: string;
  allowed_model_connection_ids?: string[] | null;
  device_access?: string;
  allowed_device_ids?: string[] | null;
  workspace_access?: string;
  allowed_workspace_ids?: string[] | null;
}

/** Rich preview payload for one workspace / cloud file (…/files/preview). */
export interface WorkspaceFilePreview {
  kind: "markdown" | "pdf" | "image" | "text" | "binary";
  filename: string;
  content_type?: string | null;
  size_bytes?: number | null;
  /** Parsed Markdown for .md/.xlsx/.docx/.pptx/.csv. */
  markdown?: string | null;
  /** Raw text for plain text/code files and Markdown Raw toggle. */
  raw_text?: string | null;
  /** Authenticated raw URL for pdf/image/binary kinds (fetch via Bearer header). */
  raw_url?: string | null;
}

/** Listing of one workspace folder (GET /workspaces/:id/files). */
export interface WorkspaceFileList {
  workspace_id: string;
  path: string;
  entries: FileEntry[];
}

/** What happens to an owned resource when the account is deleted. */
export interface ResourceDisposition {
  id: string;
  action: "transfer" | "delete";
  target_user_id?: string | null;
}

/** Inventory of owned devices + workspaces surfaced before account deletion. */
export interface OwnedResources {
  devices: Array<{ id: string; name: string; platform: string }>;
  workspaces: Array<{ id: string; name: string; s3_prefix: string }>;
}

// -- Step 5 Wave 5B: pending queue, interrupt, MCP OAuth, skills, channels, audit

/** One queued (not yet dispatched) message (GET .../sessions/:sid/pending). */
export interface PendingMessage {
  id: string;
  session_id: string;
  user_id: string;
  message_id: string | null;
  content: string;
  attachments: string[];
  status: string;
  priority: number;
  created_at: string;
}

/** Result of withdrawing a queued message back into the composer. */
export interface WithdrawPendingOut {
  id: string;
  content: string;
  attachments: string[];
}

/** Result of signalling an interrupt (run or pending message). */
export interface InterruptOut {
  signalled: boolean;
  pending_id: string | null;
}

/** Per-user OAuth authorization start for a remote MCP server. */
export interface McpOAuthStartOut {
  authorization_url: string;
  state: string;
}

/** Whether the calling user has authorized one OAuth MCP server. */
export interface McpOAuthStatusOut {
  server_id: string;
  user_id: string;
  authorized: boolean;
}

/** One installed skill (GET /skills). */
export interface SkillItem {
  name: string;
  path: string;
  description: string;
  read_only?: boolean;
  enabled?: boolean;
  /** Authoritative instruction body rendered by the skills viewer. */
  content?: string;
  /** v2.1: recursive skill payload files (SKILL.md entry + references/…). */
  files?: Array<{
    relative_path: string;
    path: string;
    content: string;
    is_entry: boolean;
  }>;
}

/** One observed speaker identity on an IM channel connection. */
export interface ChannelIdentity {
  id: string;
  connection_id: string;
  external_id: string;
  display_name: string;
  is_group: boolean;
  ovo_user_id: string | null;
  last_seen_at: string | null;
}

/** v2.2: personal WeChat iLink QR binding status & polling responses. */
export interface PersonalWeChatStatus {
  status: "disconnected" | "connected" | "expired";
  connection_id?: string | null;
  ilink_user_id?: string | null;
  ilink_bot_id?: string | null;
  last_error?: string | null;
  updated_at?: string | null;
}

export interface PersonalWeChatQRStart {
  session_id: string;
  qrcode_data_uri: string;
  qrcode_url: string;
  expires_at: string;
}

export interface PersonalWeChatQRPoll {
  status: "wait" | "scaned" | "confirmed" | "expired";
  connection?: PersonalWeChatStatus | null;
}

/** One append-only audit row (GET /me/audit, GET /teams/:id/audit). */
export interface AuditLogEntry {
  id: number;
  user_id: string | null;
  team_id: string | null;
  session_id: string | null;
  action: string;
  resource: string;
  detail: Record<string, unknown> | null;
  created_at: string;
}

// -- Step 7: passwordless-ish auth, OAuth providers, email verification -------

/** One enabled OAuth provider (GET /auth/oauth/providers). */
export interface OAuthProviderInfo {
  id: string;
  name: string;
}

/** Provider authorization start (GET /auth/oauth/:provider/start). */
export interface OAuthStartOut {
  authorization_url: string;
  state?: string;
}

/** Result of exchanging the OAuth callback code for a session. */
export interface OAuthExchangeOut {
  access_token: string;
  token_type: string;
  user: User;
  is_new_user?: boolean;
}

/** Result of completing an OAuth email-linking flow. */
export interface OAuthCompleteEmailOut {
  status: string;
  email?: string;
  access_token?: string;
  user?: User;
  is_new_user?: boolean;
  detail?: string;
}

/** Email verification result (POST /auth/verify-email). */
export interface VerifyEmailOut {
  verified: boolean;
  email?: string;
  detail?: string;
}

/** Generic ack for the Step 7 auth endpoints (anti-enumeration friendly). */
export interface AuthAckOut {
  ok: boolean;
  detail?: string;
}

// -- Voice Step 1 & Step 2 (STT / TTS / Realtime) ---------------------------------

/** POST /voice/stt response. */
export interface SttResponse {
  text: string;
  language?: string | null;
  duration_seconds?: number | null;
}

/** POST /voice/realtime-token response (ephemeral secret, never a long-lived key). */
export interface RealtimeTokenResponse {
  provider: "openai_realtime" | "gemini_live";
  client_secret: string;
  expires_at: string | null;
  endpoint_url: string;
  model: string;
  tools_schema: Array<Record<string, unknown>>;
}

/** POST /teams/:teamId/sessions/:sessionId/cancel response. */
export interface CancelTurnResponse {
  cancelled: boolean;
  session_id: string;
}