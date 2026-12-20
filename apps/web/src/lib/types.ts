/** OpenOctopus v2 API contract types (mirror of apps/server/src/ovo_server/api/schemas.py). */

export interface User {
  id: string;
  email: string;
  display_name: string;
  is_platform_admin: boolean;
}

export interface AuthResponse {
  access_token: string;
  token_type: string;
  user: User;
}

export interface Team {
  id: string;
  name: string;
  slug: string;
  is_personal: boolean;
  allow_member_byok: boolean;
  permission_mode: string;
  created_at: string;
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

export interface ModelConfig {
  id: string;
  provider: string;
  model_name: string;
  api_key_set: boolean;
  api_key_masked: string;
  base_url: string | null;
  is_default: boolean;
  daily_budget_usd: number | null;
  user_id?: string;
  team_id?: string | null;
}

export interface TrialPolicy {
  enabled: boolean;
  max_rounds_per_user_per_day: number;
  max_cost_usd_per_user_per_day: number;
  provider: string;
  model_name: string;
  api_key_set: boolean;
  api_key_masked: string;
  base_url: string | null;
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
  last_seen_at: string | null;
  online: boolean;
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

export interface CloudFileList {
  team_id: string;
  path: string;
  entries: FileEntry[];
}

export interface CloudFileRead {
  team_id: string;
  path: string;
  content: string | null;
  start_line: number | null;
  end_line: number | null;
  total_lines: number | null;
  next_offset: number | null;
  no_lines_requested: boolean;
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
}

/** One frame of the NATS-backed session event stream (SSE payload). */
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
  [key: string]: unknown;
}