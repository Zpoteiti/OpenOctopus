/** Typed API client for the ovo-server v2 REST surface (single source: apps/server). */

import type {
  Approval,
  ApiToken,
  AttachmentOut,
  AuditLogEntry,
  AuthAckOut,
  AutomationApproveInput,
  AutomationJob,
  AutomationRun,
  AutomationUnreadCount,
  AuthResponse,
  CancelTurnResponse,
  CompactSessionOut,
  AvailableModelsResponse,
  ChannelConnection,
  ChannelIdentity,
  ContextUsageOut,
  ConversationItem,
  Device,
  DeviceExecResult,
  DeviceFileList,
  DeviceFileRead,
  Invite,
  InterruptOut,
  McpOAuthStartOut,
  McpOAuthStatusOut,
  McpServer,
  MemoryDocument,
  MemoryDocumentHistory,
  MemoryNote,
  MemorySearchHit,
  Message,
  ModelCatalogProvider,
  ModelConfigTest,
  ModelConnection,
  ModelConnectionInput,
  ModelResolve,
  NewTopicOut,
  OnboardingCompleteOut,
  OnboardingCompletePayload,
  OnboardingStartOut,
  OAuthCompleteEmailOut,
  OAuthExchangeOut,
  OAuthProviderInfo,
  OAuthStartOut,
  OrgGroup,
  OrgGroupInput,
  OrgUsageSummary,
  OwnedResources,
  PairingCode,
  PermissionMode,
  PendingMessage,
  PersonalWeChatQRPoll,
  PersonalWeChatQRStart,
  PersonalWeChatStatus,
  RealtimeTokenResponse,
  ResourceShare,
  RewindSessionOut,
  SendMessageOptions,
  Session,
  SideQuestOut,
  SkillItem,
  SttResponse,
  Team,
  TeamMember,
  User,
  UserUsageSummary,
  UsageOverview,
  UsageRange,
  VerifyEmailOut,
  Webhook,
  WithdrawPendingOut,
  WorkspaceFileList,
  WorkspaceFilePreview,
  WorkspaceItem,
} from "./types";

const API_BASE = "/api/v2";

export const AUTOMATIONS_UNREAD_EVENT = "ovo:automations-unread-changed";

function notifyAutomationsUnreadChanged(): void {
  if (typeof window === "undefined") return;
  window.dispatchEvent(new Event(AUTOMATIONS_UNREAD_EVENT));
}

export class ApiError extends Error {
  readonly status: number;
  readonly detail: unknown;

  constructor(status: number, detail: unknown) {
    super(apiErrorMessage(status, detail));
    this.status = status;
    this.detail = detail;
  }
}

/**
 * Render any server error payload as one clean, human-readable line.
 *
 * FastAPI validation errors (422) arrive as
 * `detail: Array<{loc?: unknown[], msg?: string, type?: string}>`; each item
 * becomes `"<field path>: <msg>"` (the synthetic `"body"` / `"query"`
 * segments are dropped), and multiple problems are joined with "; ". Example:
 *   "password: String should have at least 8 characters".
 */
export function apiErrorMessage(status: number, detail: unknown): string {
  if (Array.isArray(detail)) {
    const parts: string[] = [];
    for (const item of detail) {
      if (!item || typeof item !== "object") continue;
      const record = item as { loc?: unknown[]; msg?: unknown };
      const msg = typeof record.msg === "string" && record.msg ? record.msg : "invalid value";
      const loc = Array.isArray(record.loc)
        ? record.loc
            .filter(
              (segment) =>
                typeof segment === "string" && segment !== "body" && segment !== "query",
            )
            .join(".")
        : "";
      parts.push(loc ? `${loc}: ${msg}` : msg);
    }
    if (parts.length > 0) return parts.join("; ");
  }
  if (typeof detail === "string" && detail) return detail;
  if (detail && typeof detail === "object") {
    const record = detail as Record<string, unknown>;
    if (typeof record.message === "string" && record.message) return record.message;
    const error = typeof record.error === "string" ? record.error : null;
    const reason = typeof record.reason === "string" ? record.reason : null;
    if (error && reason) return `${error}: ${reason}`;
    if (error) return error;
    if (typeof record.detail === "string" && record.detail) return record.detail;
  }
  return `request failed (${status})`;
}

let accessToken: string | null = null;
let onUnauthorized: (() => void) | null = null;

export function setAccessToken(token: string | null): void {
  accessToken = token;
}

export function getAccessToken(): string | null {
  return accessToken;
}

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  onUnauthorized = handler;
}

async function request<T>(
  method: string,
  path: string,
  body?: Record<string, unknown> | FormData,
): Promise<T> {
  const headers: Record<string, string> = {};
  if (accessToken) headers.Authorization = `Bearer ${accessToken}`;
  // FormData bodies get no manual Content-Type so the browser sets the
  // multipart boundary itself.
  if (body !== undefined && !(body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
  }

  const response = await fetch(`${API_BASE}${path}`, {
    method,
    headers,
    body:
      body === undefined ? undefined : body instanceof FormData ? body : JSON.stringify(body),
  });

  if (response.status === 401 && onUnauthorized) {
    onUnauthorized();
  }

  if (!response.ok) {
    let detail: unknown = null;
    try {
      const payload = (await response.json()) as { detail?: unknown };
      detail = payload.detail ?? payload;
    } catch {
      detail = await response.text().catch(() => null);
    }
    throw new ApiError(response.status, detail);
  }

  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

async function requestBlob(
  method: string,
  path: string,
  body?: Record<string, unknown>,
): Promise<Blob> {
  const headers: Record<string, string> = {};
  if (accessToken) headers.Authorization = `Bearer ${accessToken}`;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(`${API_BASE}${path}`, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (response.status === 401 && onUnauthorized) {
    onUnauthorized();
  }
  if (!response.ok) {
    let detail: unknown = null;
    try {
      const payload = (await response.json()) as { detail?: unknown };
      detail = payload.detail ?? payload;
    } catch {
      detail = await response.text().catch(() => null);
    }
    throw new ApiError(response.status, detail);
  }
  return response.blob();
}

const get = <T>(path: string) => request<T>("GET", path);
const post = <T>(path: string, body?: Record<string, unknown>) =>
  request<T>("POST", path, body);
const patch = <T>(path: string, body?: Record<string, unknown>) =>
  request<T>("PATCH", path, body);
const put = <T>(path: string, body?: Record<string, unknown>) =>
  request<T>("PUT", path, body);
const del = <T>(path: string) => request<T>("DELETE", path);

function buildMessagePayload(
  content: string,
  options?: SendMessageOptions,
): Record<string, unknown> {
  const payload: Record<string, unknown> = { content };
  if (options?.connection_id !== undefined) payload.connection_id = options.connection_id;
  if (options?.model_name !== undefined) payload.model_name = options.model_name;
  if (options?.variant !== undefined) payload.variant = options.variant;
  if (options?.attachments !== undefined && options.attachments.length > 0) {
    payload.attachments = options.attachments;
  }
  if (options?.permission_mode !== undefined) {
    payload.permission_mode = options.permission_mode;
  }
  if (options?.browser_context !== undefined) {
    payload.browser_context = options.browser_context;
  }
  return payload;
}

// -- auth -------------------------------------------------------------------------

export const api = {
  sendRegisterCode: (email: string) =>
    post<{ sent: boolean; cooldown_seconds: number; expires_in_seconds: number }>(
      "/auth/register/send-code",
      { email },
    ),
  register: (
    email: string,
    password: string,
    displayName: string,
    verificationCode?: string,
  ) =>
    post<AuthResponse>("/auth/register", {
      email,
      password,
      display_name: displayName,
      ...(verificationCode ? { verification_code: verificationCode } : {}),
    }),
  login: (email: string, password: string) =>
    post<AuthResponse>("/auth/login", { email, password }),
  me: () => get<User>("/auth/me"),
  updateMe: (payload: { timezone?: string | null }) => patch<User>("/auth/me", payload),
  updateMyPreferences: (payload: {
    enable_native_search?: boolean;
    default_permission_mode?: PermissionMode;
    favorite_models?: string[];
  }) => patch<User>("/auth/me/preferences", payload),
  changePassword: (currentPassword: string, newPassword: string) =>
    post<AuthResponse>("/auth/me/change-password", {
      current_password: currentPassword,
      new_password: newPassword,
    }),
  sendChangeEmailCode: (newEmail: string, currentPassword: string) =>
    post<{ sent: boolean; cooldown_seconds: number; expires_in_seconds: number }>(
      "/auth/me/change-email/send-code",
      { new_email: newEmail, current_password: currentPassword },
    ),
  changeEmail: (newEmail: string, currentPassword: string, verificationCode?: string) =>
    post<User>("/auth/me/change-email", {
      new_email: newEmail,
      current_password: currentPassword,
      ...(verificationCode ? { verification_code: verificationCode } : {}),
    }),
  listOwnedResources: () => get<OwnedResources>("/auth/me/owned-resources"),
  deleteMyAccount: (body: Record<string, unknown>) =>
    post<void>("/auth/me/delete", body),

  // -- Step 7: OAuth providers, email verification, forgot/reset password ------
  // Server shape: `{ providers: string[], email_enabled: boolean }` -> UI-friendly list.
  listOAuthProviders: async (): Promise<OAuthProviderInfo[]> => {
    const raw = await get<{ providers?: string[] } | OAuthProviderInfo[]>(
      "/auth/oauth/providers",
    );
    if (Array.isArray(raw)) return raw;
    return (raw.providers ?? []).map((id) => ({
      id,
      name: id.charAt(0).toUpperCase() + id.slice(1),
    }));
  },
  getAuthCapabilities: () =>
    get<{ providers?: string[]; email_enabled?: boolean }>("/auth/oauth/providers"),
  // Server shape: `{ authorize_url, state }` -> normalised to `authorization_url`.
  startOAuth: async (provider: string): Promise<OAuthStartOut> => {
    const raw = await get<{ authorize_url?: string; authorization_url?: string; state?: string }>(
      `/auth/oauth/${encodeURIComponent(provider)}/start`,
    );
    return {
      authorization_url: raw.authorization_url ?? raw.authorize_url ?? "",
      state: raw.state,
    };
  },
  exchangeOAuthCode: (code: string) =>
    post<OAuthExchangeOut>("/auth/oauth/exchange", { code }),
  // Server shape: `{status:"verification_sent", email}` or
  // `{status:"authenticated", auth:{access_token, user}}` -> flattened for the UI.
  completeOAuthEmail: async (
    pendingToken: string,
    email: string,
    displayName?: string,
  ): Promise<OAuthCompleteEmailOut> => {
    const raw = await post<{
      status: string;
      email?: string;
      is_new_user?: boolean;
      auth?: { access_token: string; user: User; is_new_user?: boolean };
    }>("/auth/oauth/complete-email", {
      pending_token: pendingToken,
      email,
      display_name: displayName ?? null,
    });
    return {
      status: raw.status,
      email: raw.email,
      access_token: raw.auth?.access_token,
      user: raw.auth?.user,
      is_new_user: raw.is_new_user ?? raw.auth?.is_new_user,
    };
  },
  verifyOAuthLink: (token: string) =>
    post<OAuthExchangeOut>("/auth/oauth/verify-link", { token }),
  verifyEmail: (token: string) => post<VerifyEmailOut>("/auth/verify-email", { token }),
  resendVerification: () => post<AuthAckOut>("/auth/resend-verification"),
  forgotPassword: (email: string) =>
    post<AuthAckOut>("/auth/forgot-password", { email }),
  resetPassword: (token: string, newPassword: string) =>
    post<AuthAckOut>("/auth/reset-password", { token, new_password: newPassword }),

  // -- audit (self-service timeline) ---------------------------------------------
  listMyAudit: (limit = 100, actionPrefix?: string) => {
    const params = new URLSearchParams({ limit: String(limit) });
    if (actionPrefix) params.set("action_prefix", actionPrefix);
    return get<AuditLogEntry[]>(`/me/audit?${params.toString()}`);
  },
  listTeamAudit: (teamId: string, limit = 100, actionPrefix?: string) => {
    const params = new URLSearchParams({ limit: String(limit) });
    if (actionPrefix) params.set("action_prefix", actionPrefix);
    return get<AuditLogEntry[]>(`/teams/${encodeURIComponent(teamId)}/audit?${params.toString()}`);
  },

  // -- teams ----------------------------------------------------------------------
  listTeams: () => get<Team[]>("/teams"),
  createTeam: (payload: { name: string; slug?: string }) =>
    post<Team>("/teams", payload),
  personalSpace: () => get<Team>("/teams/me/space"),
  joinTeam: (code: string) => post<Team>("/teams/join", { code }),
  getTeam: (teamId: string) => get<Team>(`/teams/${teamId}`),
  updateTeam: (
    teamId: string,
    payload: {
      name?: string;
      enable_native_search?: boolean;
      searxng_url?: string | null;
    },
  ) => patch<Team>(`/teams/${teamId}`, payload),
  deleteTeam: (teamId: string) => del<void>(`/teams/${teamId}`),
  listMembers: (teamId: string) => get<TeamMember[]>(`/teams/${teamId}/members`),
  setMemberRole: (teamId: string, userId: string, role: string) =>
    patch<TeamMember>(`/teams/${teamId}/members/${userId}`, { role }),
  removeMember: (teamId: string, userId: string) =>
    del<void>(`/teams/${teamId}/members/${userId}`),
  listInvites: (teamId: string) => get<Invite[]>(`/teams/${teamId}/invites`),
  createInvite: (
    teamId: string,
    payload: { role?: string; max_uses?: number | null; expires_at?: string | null },
  ) => post<Invite>(`/teams/${teamId}/invites`, payload),
  revokeInvite: (teamId: string, inviteId: string) =>
    del<void>(`/teams/${teamId}/invites/${inviteId}`),

  // -- v2.1: org permission groups (RBAC) -----------------------------------------
  listOrgGroups: (teamId: string) => get<OrgGroup[]>(`/teams/${teamId}/groups`),
  createOrgGroup: (teamId: string, input: OrgGroupInput) =>
    post<OrgGroup>(`/teams/${teamId}/groups`, { ...input }),
  updateOrgGroup: (teamId: string, groupId: string, input: Partial<OrgGroupInput>) =>
    patch<OrgGroup>(`/teams/${teamId}/groups/${groupId}`, { ...input }),
  deleteOrgGroup: (teamId: string, groupId: string) =>
    del<void>(`/teams/${teamId}/groups/${groupId}`),
  assignOrgGroupMember: (teamId: string, groupId: string, userId: string) =>
    put<OrgGroup>(`/teams/${teamId}/groups/${groupId}/members/${userId}`),
  removeOrgGroupMember: (teamId: string, groupId: string, userId: string) =>
    del<void>(`/teams/${teamId}/groups/${groupId}/members/${userId}`),

  // -- model configuration (unified connections + resolve preview) ----------------
  resolveModel: (teamId: string) => get<ModelResolve>(`/teams/${teamId}/model-resolve`),
  testModelConfig: (payload: Record<string, unknown>) =>
    post<ModelConfigTest>("/model-config/test", payload),

  // -- model catalog, multi-provider connections & available models -------------
  getModelCatalog: () => get<{ providers: ModelCatalogProvider[] }>("/models/catalog"),
  getAvailableModels: (teamId?: string | null) =>
    get<AvailableModelsResponse>(
      teamId ? `/models/available?team_id=${encodeURIComponent(teamId)}` : "/models/available",
    ),
  listAvailableModels: (teamId?: string | null) =>
    get<AvailableModelsResponse>(
      teamId ? `/models/available?team_id=${encodeURIComponent(teamId)}` : "/models/available",
    ),
  listMyModelConnections: () => get<ModelConnection[]>("/me/model-connections"),
  createMyModelConnection: (input: ModelConnectionInput) =>
    post<ModelConnection>("/me/model-connections", { ...input }),
  updateMyModelConnection: (connectionId: string, payload: Partial<ModelConnectionInput>) =>
    patch<ModelConnection>(`/me/model-connections/${connectionId}`, { ...payload }),
  deleteMyModelConnection: (connectionId: string) =>
    del<void>(`/me/model-connections/${connectionId}`),
  listOrgModelConnections: (teamId: string) =>
    get<ModelConnection[]>(`/teams/${teamId}/model-connections`),
  createOrgModelConnection: (teamId: string, input: ModelConnectionInput) =>
    post<ModelConnection>(`/teams/${teamId}/model-connections`, { ...input }),
  updateOrgModelConnection: (
    teamId: string,
    connectionId: string,
    payload: Partial<ModelConnectionInput>,
  ) => patch<ModelConnection>(`/teams/${teamId}/model-connections/${connectionId}`, { ...payload }),
  deleteOrgModelConnection: (teamId: string, connectionId: string) =>
    del<void>(`/teams/${teamId}/model-connections/${connectionId}`),

  // -- usage ledger -----------------------------------------------------------------
  getMyUsage: (days = 30) => get<UserUsageSummary>(`/me/usage?days=${days}`),
  getMyUsageOverview: (range: UsageRange = "all", tzOffsetMinutes = 0) =>
    get<UsageOverview>(
      `/me/usage/overview?range=${encodeURIComponent(range)}&tz_offset_minutes=${encodeURIComponent(String(tzOffsetMinutes))}`,
    ),
  getOrgUsage: (teamId: string, days = 30) =>
    get<OrgUsageSummary>(`/teams/${teamId}/usage?days=${days}`),
  getOrgUsageOverview: (
    teamId: string,
    range: UsageRange = "all",
    tzOffsetMinutes = 0,
    userId?: string,
  ) => {
    const params = new URLSearchParams({
      range,
      tz_offset_minutes: String(tzOffsetMinutes),
    });
    if (userId) params.set("user_id", userId);
    return get<UsageOverview>(`/teams/${teamId}/usage/overview?${params.toString()}`);
  },

  // -- sessions & conversations ----------------------------------------------------
  listConversations: () => get<ConversationItem[]>("/conversations"),
  listSessions: (teamId: string) => get<Session[]>(`/teams/${teamId}/sessions`),
  createSession: (teamId: string, title?: string) =>
    post<Session>(`/teams/${teamId}/sessions`, title ? { title } : {}),
  getSession: (teamId: string, sessionId: string) =>
    get<Session>(`/teams/${teamId}/sessions/${sessionId}`),
  renameSession: (teamId: string, sessionId: string, title: string) =>
    patch<Session>(`/teams/${teamId}/sessions/${sessionId}`, { title }),
  deleteSession: (teamId: string, sessionId: string) =>
    del<void>(`/teams/${teamId}/sessions/${sessionId}`),
  batchDeleteSessions: (teamId: string, sessionIds: string[]) =>
    post<{ deleted_ids: string[] }>(`/teams/${teamId}/sessions/batch-delete`, {
      session_ids: sessionIds,
    }),
  listMessages: (teamId: string, sessionId: string) =>
    get<Message[]>(`/teams/${teamId}/sessions/${sessionId}/messages`),
  startSessionOnboarding: (teamId: string, sessionId: string, locale: string) =>
    post<OnboardingStartOut>(
      `/teams/${teamId}/sessions/${sessionId}/onboarding/start`,
      { locale },
    ),
  completeSessionOnboarding: (
    teamId: string,
    sessionId: string,
    payload: OnboardingCompletePayload,
  ) =>
    post<OnboardingCompleteOut>(
      `/teams/${teamId}/sessions/${sessionId}/onboarding/complete`,
      payload as Record<string, unknown>,
    ),
  postMessage: (
    teamId: string,
    sessionId: string,
    content: string,
    options?: SendMessageOptions,
  ) =>
    post<Message>(
      `/teams/${teamId}/sessions/${sessionId}/messages`,
      buildMessagePayload(content, options),
    ),
  /** Alias kept for callers that name the message send endpoint directly. */
  sendMessage: (
    teamId: string,
    sessionId: string,
    content: string,
    options?: SendMessageOptions,
  ) =>
    post<Message>(
      `/teams/${teamId}/sessions/${sessionId}/messages`,
      buildMessagePayload(content, options),
    ),
  markRead: (teamId: string, sessionId: string) =>
    post<void>(`/teams/${teamId}/sessions/${sessionId}/read`),
  compactSession: (teamId: string, sessionId: string, instructions?: string) =>
    post<CompactSessionOut>(
      `/teams/${teamId}/sessions/${sessionId}/compact`,
      instructions && instructions.trim() ? { instructions: instructions.trim() } : {},
    ),
  newTopic: (teamId: string, sessionId: string, label?: string) =>
    post<NewTopicOut>(
      `/teams/${teamId}/sessions/${sessionId}/new-topic`,
      label && label.trim() ? { label: label.trim() } : {},
    ),
  createSideQuest: (
    teamId: string,
    sessionId: string,
    content: string,
    options?: Pick<
      SendMessageOptions,
      "connection_id" | "model_name" | "variant" | "permission_mode"
    >,
  ) => {
    const payload: Record<string, unknown> = { content };
    if (options?.connection_id !== undefined) payload.connection_id = options.connection_id;
    if (options?.model_name !== undefined) payload.model_name = options.model_name;
    if (options?.variant !== undefined) payload.variant = options.variant;
    if (options?.permission_mode !== undefined) {
      payload.permission_mode = options.permission_mode;
    }
    return post<SideQuestOut>(`/teams/${teamId}/sessions/${sessionId}/side-quest`, payload);
  },
  rewindSession: (teamId: string, sessionId: string, messageId: string) =>
    post<RewindSessionOut>(`/teams/${teamId}/sessions/${sessionId}/rewind`, {
      message_id: messageId,
    }),
  /** v2.1: live context-window usage for the composer ring (GET .../context-usage). */
  getContextUsage: (teamId: string, sessionId: string) =>
    get<ContextUsageOut>(`/teams/${teamId}/sessions/${sessionId}/context-usage`),
  getApprovals: (teamId: string, sessionId: string) =>
    get<Approval>(`/teams/${teamId}/sessions/${sessionId}/approvals`),
  resolveApproval: (
    teamId: string,
    sessionId: string,
    decision: string,
    message?: string,
    secrets?: Record<string, string>,
  ) => {
    const body: Record<string, unknown> = {
      decision,
      message: message ?? null,
    };
    if (secrets && Object.keys(secrets).length > 0) {
      body.secrets = secrets;
    }
    return post<Approval>(`/teams/${teamId}/sessions/${sessionId}/approvals/resolve`, body);
  },

  // -- pending queue & interrupt (Step 5 Wave 5B Items 7 & 15) ------------------
  listPendingMessages: (teamId: string, sessionId: string) =>
    get<PendingMessage[]>(`/teams/${teamId}/sessions/${sessionId}/pending`),
  deletePendingMessage: (teamId: string, sessionId: string, pendingId: string) =>
    del<WithdrawPendingOut>(
      `/teams/${teamId}/sessions/${sessionId}/pending/${pendingId}`,
    ),
  interruptPendingMessage: (teamId: string, sessionId: string, pendingId: string) =>
    post<InterruptOut>(
      `/teams/${teamId}/sessions/${sessionId}/pending/${pendingId}/interrupt`,
    ),
  interruptSession: (teamId: string, sessionId: string) =>
    post<InterruptOut>(`/teams/${teamId}/sessions/${sessionId}/interrupt`),

  // -- attachments (Step 5 Wave 5A) --------------------------------------------------
  uploadAttachment: (teamId: string, file: File): Promise<AttachmentOut> => {
    const form = new FormData();
    form.append("file", file);
    return request<AttachmentOut>("POST", `/teams/${teamId}/attachments`, form);
  },

  // -- devices --------------------------------------------------------------------
  listDevices: (teamId: string) => get<Device[]>(`/teams/${teamId}/devices`),
  createPairingCode: (teamId: string) =>
    post<PairingCode>(`/teams/${teamId}/devices/pairing-codes`),
  updateDevice: (
    teamId: string,
    deviceId: string,
    payload: Record<string, boolean | string | null>,
  ) => patch<Device>(`/teams/${teamId}/devices/${deviceId}`, payload),
  deleteDevice: (teamId: string, deviceId: string) =>
    del<void>(`/teams/${teamId}/devices/${deviceId}`),
  listDeviceFiles: (teamId: string, deviceId: string, path = "") =>
    get<DeviceFileList>(`/teams/${teamId}/devices/${deviceId}/files?path=${encodeURIComponent(path)}`),
  readDeviceFile: (teamId: string, deviceId: string, path: string, offset = 0, limit = 2000) =>
    get<DeviceFileRead>(
      `/teams/${teamId}/devices/${deviceId}/files/content?path=${encodeURIComponent(path)}&offset=${offset}&limit=${limit}`,
    ),
  writeDeviceFile: (teamId: string, deviceId: string, path: string, content: string) =>
    post<{ device_id: string; path: string; written: boolean }>(
      `/teams/${teamId}/devices/${deviceId}/files`,
      { path, content },
    ),
  deleteDeviceFile: (teamId: string, deviceId: string, path: string) =>
    del<void>(`/teams/${teamId}/devices/${deviceId}/files?path=${encodeURIComponent(path)}`),
  execDevice: (teamId: string, deviceId: string, command: string, timeout?: number) =>
    post<DeviceExecResult>(`/teams/${teamId}/devices/${deviceId}/exec`, {
      command,
      timeout: timeout ?? null,
    }),
  listMyDevices: () => get<Device[]>("/me/devices"),
  listDeviceShares: (deviceId: string) => get<ResourceShare[]>(`/devices/${deviceId}/shares`),
  shareDevice: (deviceId: string, body: Record<string, unknown>) =>
    post<ResourceShare>(`/devices/${deviceId}/shares`, body),
  deleteDeviceShare: (deviceId: string, shareId: string) =>
    del<void>(`/devices/${deviceId}/shares/${shareId}`),
  transferDevice: (deviceId: string, newOwnerUserId: string) =>
    post<Device>(`/devices/${deviceId}/transfer`, { new_owner_user_id: newOwnerUserId }),

  // -- personal workspaces (S3-backed, shareable, transferable) --------------------
  listWorkspaces: () => get<WorkspaceItem[]>("/workspaces"),
  createWorkspace: (body: Record<string, unknown>) => post<WorkspaceItem>("/workspaces", body),
  deleteWorkspace: (workspaceId: string) => del<void>(`/workspaces/${workspaceId}`),
  listWorkspaceShares: (workspaceId: string) =>
    get<ResourceShare[]>(`/workspaces/${workspaceId}/shares`),
  shareWorkspace: (workspaceId: string, body: Record<string, unknown>) =>
    post<ResourceShare>(`/workspaces/${workspaceId}/shares`, body),
  deleteWorkspaceShare: (workspaceId: string, shareId: string) =>
    del<void>(`/workspaces/${workspaceId}/shares/${shareId}`),
  transferWorkspace: (
    workspaceId: string,
    target: string | { new_owner_user_id?: string; new_owner_email?: string },
  ) =>
    post<WorkspaceItem>(
      `/workspaces/${workspaceId}/transfer`,
      typeof target === "string" ? { new_owner_user_id: target } : target,
    ),

  // -- v2.1: workspace file explorer ---------------------------------------------
  listWorkspaceFiles: (workspaceId: string, path = "") =>
    get<WorkspaceFileList>(
      `/workspaces/${workspaceId}/files?path=${encodeURIComponent(path)}`,
    ),
  readWorkspaceFile: (workspaceId: string, path: string) =>
    get<{ workspace_id: string; path: string; content: string | null }>(
      `/workspaces/${workspaceId}/files/content?path=${encodeURIComponent(path)}`,
    ),
  writeWorkspaceFile: (workspaceId: string, path: string, content: string) =>
    post<{ workspace_id: string; path: string; written: boolean }>(
      `/workspaces/${workspaceId}/files`,
      { path, content },
    ),
  uploadWorkspaceFile: (workspaceId: string, file: File, dir = "") => {
    const form = new FormData();
    form.append("file", file);
    const query = dir ? `?dir=${encodeURIComponent(dir)}` : "";
    return request<{ workspace_id: string; path: string; written: boolean }>(
      "POST",
      `/workspaces/${workspaceId}/files/upload${query}`,
      form,
    );
  },
  deleteWorkspaceFile: (workspaceId: string, path: string) =>
    del<void>(`/workspaces/${workspaceId}/files?path=${encodeURIComponent(path)}`),
  mkdirWorkspace: (workspaceId: string, path: string) =>
    post<{ workspace_id: string; path: string; written: boolean }>(
      `/workspaces/${workspaceId}/files/mkdir`,
      { path },
    ),
  copyWorkspaceFile: (workspaceId: string, sourcePath: string, destinationPath: string) =>
    post<{ workspace_id: string; source_path: string; destination_path: string }>(
      `/workspaces/${workspaceId}/files/copy`,
      { source_path: sourcePath, destination_path: destinationPath },
    ),
  moveWorkspaceFile: (workspaceId: string, sourcePath: string, destinationPath: string) =>
    post<{ workspace_id: string; source_path: string; destination_path: string }>(
      `/workspaces/${workspaceId}/files/move`,
      { source_path: sourcePath, destination_path: destinationPath },
    ),
  /** v2.1: rich preview payload for one workspace file (md/xlsx/pdf/image/…). */
  previewWorkspaceFile: (workspaceId: string, path: string) =>
    get<WorkspaceFilePreview>(
      `/workspaces/${workspaceId}/files/preview?path=${encodeURIComponent(path)}`,
    ),

  /**
   * Fetch a binary payload (PDF / image raw URLs) with the Bearer header —
   * plain `<img src>` / `<iframe src>` cannot carry auth, so the blob is
   * downloaded here and handed to the caller as an object URL.
   */
  fetchAuthorizedBlob: async (apiPath: string): Promise<Blob> => {
    const url = /^https?:\/\//.test(apiPath) ? apiPath : `${API_BASE}${apiPath}`;
    const headers: Record<string, string> = {};
    if (accessToken) headers.Authorization = `Bearer ${accessToken}`;
    const response = await fetch(url, { headers });
    if (!response.ok) {
      throw new ApiError(response.status, await response.text().catch(() => null));
    }
    return response.blob();
  },

  // -- automations -------------------------------------------------------------------
  listAutomations: (teamId: string) => get<AutomationJob[]>(`/teams/${teamId}/automations`),
  createAutomation: async (teamId: string, payload: Record<string, unknown>) => {
    const job = await post<AutomationJob>(`/teams/${teamId}/automations`, payload);
    notifyAutomationsUnreadChanged();
    return job;
  },
  updateAutomation: async (teamId: string, jobId: string, payload: Record<string, unknown>) => {
    const job = await patch<AutomationJob>(`/teams/${teamId}/automations/${jobId}`, payload);
    notifyAutomationsUnreadChanged();
    return job;
  },
  deleteAutomation: async (teamId: string, jobId: string) => {
    await del<void>(`/teams/${teamId}/automations/${jobId}`);
    notifyAutomationsUnreadChanged();
  },
  listAutomationRuns: (teamId: string, jobId: string) =>
    get<AutomationRun[]>(`/teams/${teamId}/automations/${jobId}/runs`),
  getAutomationUnreadCount: (teamId: string) =>
    get<AutomationUnreadCount>(`/teams/${teamId}/automations/unread-count`),
  markAutomationsRead: async (
    teamId: string,
    payload: { job_id?: string | null; run_id?: string | null } = {},
  ) => {
    const result = await post<AutomationUnreadCount>(
      `/teams/${teamId}/automations/mark-read`,
      payload as Record<string, unknown>,
    );
    notifyAutomationsUnreadChanged();
    return result;
  },
  approveAutomationRun: async (
    teamId: string,
    runId: string,
    payload: AutomationApproveInput = {},
  ) => {
    const run = await post<AutomationRun>(
      `/teams/${teamId}/automations/runs/${runId}/approve`,
      payload as Record<string, unknown>,
    );
    notifyAutomationsUnreadChanged();
    return run;
  },

  // -- inbound webhooks ----------------------------------------------------------------
  listWebhooks: (teamId: string) => get<Webhook[]>(`/teams/${teamId}/webhooks`),
  createWebhook: (teamId: string, payload: Record<string, unknown>) =>
    post<Webhook>(`/teams/${teamId}/webhooks`, payload),
  updateWebhook: (teamId: string, hookId: string, payload: Record<string, unknown>) =>
    patch<Webhook>(`/teams/${teamId}/webhooks/${hookId}`, payload),
  deleteWebhook: (teamId: string, hookId: string) =>
    del<void>(`/teams/${teamId}/webhooks/${hookId}`),

  // -- three-tier MCP -------------------------------------------------------------------
  listMcpServers: (teamId: string) => get<McpServer[]>(`/teams/${teamId}/mcp/servers`),
  createMcpServer: (teamId: string, payload: Record<string, unknown>) =>
    post<McpServer>(`/teams/${teamId}/mcp/servers`, payload),
  updateMcpServer: (teamId: string, serverId: string, payload: Record<string, unknown>) =>
    patch<McpServer>(`/teams/${teamId}/mcp/servers/${serverId}`, payload),
  deleteMcpServer: (teamId: string, serverId: string) =>
    del<void>(`/teams/${teamId}/mcp/servers/${serverId}`),

  // -- per-user MCP OAuth (Step 5 Wave 5B Item 11) -------------------------------
  startMcpOAuth: (teamId: string, serverId: string) =>
    post<McpOAuthStartOut>(`/teams/${teamId}/mcp/servers/${serverId}/oauth/start`),
  getMcpOAuthStatus: (teamId: string, serverId: string) =>
    get<McpOAuthStatusOut>(`/teams/${teamId}/mcp/servers/${serverId}/oauth/status`),
  disconnectMcpOAuth: (teamId: string, serverId: string) =>
    del<void>(`/teams/${teamId}/mcp/servers/${serverId}/oauth`),

  // -- installed skills (read-only catalogue) ------------------------------------
  listSkills: () => get<SkillItem[]>("/skills"),

  // -- memory -------------------------------------------------------------------------
  getMemoryDocument: (teamId: string, documentKey: string) =>
    get<MemoryDocument>(`/teams/${teamId}/memory/documents/${documentKey}`),
  putMemoryDocument: (teamId: string, documentKey: string, content: string) =>
    put<MemoryDocument>(`/teams/${teamId}/memory/documents/${documentKey}`, { content }),
  getMemoryDocumentHistory: (teamId: string, documentKey: string) =>
    get<MemoryDocumentHistory>(`/teams/${teamId}/memory/documents/${documentKey}/history`),
  restoreMemoryDocumentVersion: (teamId: string, documentKey: string, version: number) =>
    post<MemoryDocument>(`/teams/${teamId}/memory/documents/${documentKey}/restore/${version}`),
  memoryNotes: (teamId: string) => get<MemoryNote[]>(`/teams/${teamId}/memory/items`),
  addMemoryNote: (teamId: string, content: string) =>
    post<MemoryNote>(`/teams/${teamId}/memory/items`, { content }),
  deleteMemoryNote: (teamId: string, itemId: string) =>
    del<void>(`/teams/${teamId}/memory/items/${itemId}`),
  searchMemory: (teamId: string, query: string) =>
    get<MemorySearchHit[]>(`/teams/${teamId}/memory/search?q=${encodeURIComponent(query)}`),

  // -- PAT tokens -----------------------------------------------------------------------
  listTokens: () => get<ApiToken[]>("/tokens"),
  createToken: (name: string) => post<ApiToken & { token: string }>("/tokens", { name }),
  deleteToken: (tokenId: string) => del<void>(`/tokens/${tokenId}`),

  // -- IM channels ------------------------------------------------------------------------
  listChannels: (teamId: string) =>
    get<ChannelConnection[]>(`/teams/${teamId}/channels/connections`),
  createChannel: (teamId: string, payload: Record<string, unknown>) =>
    post<ChannelConnection>(`/teams/${teamId}/channels/connections`, payload),
  updateChannel: (
    teamId: string,
    connectionId: string,
    payload: { enabled?: boolean; group_policy?: string },
  ) =>
    patch<ChannelConnection>(
      `/teams/${teamId}/channels/connections/${connectionId}`,
      payload,
    ),
  deleteChannel: (teamId: string, connectionId: string) =>
    del<void>(`/teams/${teamId}/channels/connections/${connectionId}`),
  sendChannelOutbound: (teamId: string, connectionId: string, chatId: string, text: string) =>
    post<{ delivered: boolean; status: number }>(
      `/teams/${teamId}/channels/connections/${connectionId}/send`,
      { chat_id: chatId, text },
    ),
  listChannelIdentities: (teamId: string, connectionId: string) =>
    get<ChannelIdentity[]>(
      `/teams/${teamId}/channels/connections/${connectionId}/identities`,
    ),
  redeemChannelBindToken: (token: string) =>
    post<ChannelIdentity>("/channels/bind-token/redeem", { token }),

  // -- v2.2: personal WeChat iLink QR onboarding -----------------------------------
  getPersonalWeChatStatus: () =>
    get<PersonalWeChatStatus>("/channels/wechat/personal"),
  startPersonalWeChatQR: () =>
    post<PersonalWeChatQRStart>("/channels/wechat/personal/qr"),
  pollPersonalWeChatQR: (sessionId: string) =>
    get<PersonalWeChatQRPoll>(`/channels/wechat/personal/qr/${sessionId}`),
  disconnectPersonalWeChat: () =>
    del<void>("/channels/wechat/personal"),

  // -- voice Step 1 & Step 2 (STT / TTS / realtime) --------------------------------
  transcribeAudio: (
    file: Blob | File,
    options?: {
      model_connection_id?: string | null;
      model?: string | null;
      language?: string | null;
    },
  ): Promise<SttResponse> => {
    const form = new FormData();
    const filename = file instanceof File ? file.name : "utterance.wav";
    form.append("file", file, filename);
    if (options?.model_connection_id) {
      form.append("model_connection_id", options.model_connection_id);
    }
    if (options?.model) form.append("model", options.model);
    if (options?.language) form.append("language", options.language);
    return request<SttResponse>("POST", "/voice/stt", form);
  },
  synthesizeSpeech: (payload: {
    text: string;
    model_connection_id?: string | null;
    model?: string | null;
    voice?: string | null;
    format?: string | null;
  }): Promise<Blob> => {
    const body: Record<string, unknown> = { text: payload.text };
    if (payload.model_connection_id !== undefined) {
      body.model_connection_id = payload.model_connection_id;
    }
    if (payload.model !== undefined) body.model = payload.model;
    if (payload.voice !== undefined) body.voice = payload.voice;
    if (payload.format !== undefined) body.format = payload.format;
    return requestBlob("POST", "/voice/tts", body);
  },
  mintRealtimeToken: (payload: {
    model_connection_id: string;
    model: string;
    team_id?: string | null;
    session_id?: string | null;
    voice?: string | null;
  }): Promise<RealtimeTokenResponse> => {
    const body: Record<string, unknown> = {
      model_connection_id: payload.model_connection_id,
      model: payload.model,
    };
    if (payload.team_id !== undefined) body.team_id = payload.team_id;
    if (payload.session_id !== undefined) body.session_id = payload.session_id;
    if (payload.voice !== undefined) body.voice = payload.voice;
    return post<RealtimeTokenResponse>("/voice/realtime-token", body);
  },
  cancelSessionTurn: (teamId: string, sessionId: string) =>
    post<CancelTurnResponse>(
      `/teams/${encodeURIComponent(teamId)}/sessions/${encodeURIComponent(sessionId)}/cancel`,
      {},
    ),
}

/** Build the SSE subscription URL for one session (auth via header is impossible
 *  for EventSource; the fetch-stream client in lib/sse.ts carries the bearer). */
export function sessionEventsUrl(teamId: string, sessionId: string): string {
  return `${API_BASE}/teams/${teamId}/sessions/${sessionId}/events`;
}

export function sseHeaders(): Record<string, string> {
  const headers: Record<string, string> = { Accept: "text/event-stream" };
  if (accessToken) headers.Authorization = `Bearer ${accessToken}`;
  return headers;
}