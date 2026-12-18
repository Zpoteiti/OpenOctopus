import { apiJson } from '../api/client'
import type { components } from '../api/openapi'
import type { AuthResponse } from '../api/types'

export type ChannelMemoryNote = { path: string; content: string; version: string | null }
export type ChannelMemoryPage = { paths: string[]; next_offset: number | null }
export type ChannelDreamPage = components['schemas']['DreamRunsResponse']
export type ChannelDreamItem = components['schemas']['DreamRunResponse']
export type ChannelDreamDetail = components['schemas']['DreamRunDetail']

export type ExternalChannel = 'discord' | 'telegram' | 'slack' | 'wecom'
export type ChatChannel = ExternalChannel | 'wechat'
export type ChannelState = 'stopped' | 'connecting' | 'ready' | 'degraded'
export type ChannelGrantRole = 'viewer' | 'editor'

export interface ChannelConfig {
  channel: ExternalChannel
  configured: boolean
  state: ChannelState
  can_manage: boolean
  bot: { id: string; name: string | null; avatar_url: string | null } | null
  credential_hint: 'Configured' | null
  oauth_configured: boolean
  last_error: { code: string; message: string; at: string } | null
}

export interface ChannelConfigPatch {
  bot_token?: string
  app_token?: string
  bot_id?: string
  bot_secret?: string
  oauth_client_id?: string
  oauth_client_secret?: string
  clear_oauth?: boolean
}

export type PersonalWeChatStatus = 'disconnected' | 'connected' | 'expired'
export type PersonalWeChatQRStatus = 'wait' | 'scaned' | 'confirmed' | 'expired'

export interface PersonalWeChatConnection {
  status: PersonalWeChatStatus
  ilink_user_id?: string | null
  ilink_bot_id?: string | null
  last_error?: string | null
  updated_at?: string | null
}

export interface PersonalWeChatQRStart {
  session_id: string
  qrcode_data_uri: string
  qrcode_url: string
  expires_at: string
}

export interface PersonalWeChatQRPoll {
  status: PersonalWeChatQRStatus
  connection?: PersonalWeChatConnection | null
}

export interface ChannelBoundWorkspace {
  workspace_id: string
  workspace_name: string
  workspace_suffix: string
  role: ChannelGrantRole
  is_default: boolean
  created_at: string
}

export interface ChannelBoundDevice {
  device_id: string
  device_name: string
  role: ChannelGrantRole
  created_at: string
}

export interface ChannelMember {
  user_id: string
  name: string
  email: string
  source: 'observed' | 'manual'
  last_seen_at: string
}

export type GroupReplyMode = 'mention' | 'all' | 'ai_decides'

export interface ChannelBinding {
  id: string
  platform: ExternalChannel
  chat_id: string
  display_name: string | null
  default_workspace_id: string | null
  group_mode: GroupReplyMode
  group_reply_guidance: string | null
  can_manage: boolean
  workspaces: ChannelBoundWorkspace[]
  devices: ChannelBoundDevice[]
  members: ChannelMember[]
  created_at: string
  updated_at: string
}

export interface PlatformIdentity {
  platform: ExternalChannel
  platform_user_id: string
  platform_username: string | null
  dm_chat_id: string | null
  linked_at: string
}

export interface ClaimTokenInspect {
  platform: ExternalChannel
  platform_username: string | null
  expires_at: string
  oauth_configured: boolean
  already_linked: boolean
}

export interface OAuthProviders {
  discord: boolean
  slack: boolean
  email_enabled: boolean
  require_email_verification: boolean
}

export interface PendingOAuthInspect {
  platform: ExternalChannel
  platform_username: string | null
  suggested_name: string
  suggested_email: string | null
  email_exists: boolean
  expires_at: string
  already_linked: boolean
  redirect_path: string
}

export interface PendingOAuthAuthResponse extends AuthResponse {
  redirect_path: string
}

export interface PendingOAuthLinkResponse {
  identity: PlatformIdentity
  redirect_path: string
}

export function getOAuthProviders(): Promise<OAuthProviders> {
  return apiJson<OAuthProviders>('/api/auth/oauth-providers')
}

export function inspectPendingOAuth(token: string): Promise<PendingOAuthInspect> {
  return apiJson<PendingOAuthInspect>(
    `/api/identities/oauth/pending?token=${encodeURIComponent(token)}`,
  )
}

export function completePendingOAuthRegister(body: {
  token: string
  name: string
  email: string
  password?: string
  admin_token?: string
}): Promise<PendingOAuthAuthResponse> {
  return apiJson<PendingOAuthAuthResponse>('/api/identities/oauth/complete', {
    method: 'POST',
    body: JSON.stringify(body),
  })
}

export function completePendingOAuthLink(token: string): Promise<PendingOAuthLinkResponse> {
  return apiJson<PendingOAuthLinkResponse>('/api/identities/oauth/link', {
    method: 'POST',
    body: JSON.stringify({ token }),
  })
}

export function loadChannels(): Promise<ChannelConfig[]> {
  return apiJson<ChannelConfig[]>('/api/channels')
}

export function saveChannel(
  channel: ExternalChannel,
  patch: ChannelConfigPatch,
): Promise<ChannelConfig> {
  return apiJson<ChannelConfig>(`/api/channels/${channel}`, {
    method: 'PATCH',
    body: JSON.stringify(patch),
  })
}

export function deleteChannel(channel: ExternalChannel): Promise<void> {
  return apiJson<void>(`/api/channels/${channel}`, { method: 'DELETE' })
}

export function stoppedChannel(channel: ExternalChannel, canManage = false): ChannelConfig {
  return {
    channel,
    configured: false,
    state: 'stopped',
    can_manage: canManage,
    bot: null,
    credential_hint: null,
    oauth_configured: false,
    last_error: null,
  }
}

export function channelRefetchInterval(
  configs: ChannelConfig[] | undefined,
  visible: boolean,
): number | false {
  if (!visible) return false
  return configs?.some((config) => config.configured && (
    config.state === 'connecting'
    || config.state === 'degraded'
  )) ? 3_000 : 30_000
}

export function loadChannelBindings(): Promise<ChannelBinding[]> {
  return apiJson<ChannelBinding[]>('/api/channel-bindings')
}

export function createChannelBinding(body: {
  platform: ExternalChannel
  chat_id: string
  display_name?: string | null
}): Promise<ChannelBinding> {
  return apiJson<ChannelBinding>('/api/channel-bindings', {
    method: 'POST',
    body: JSON.stringify(body),
  })
}

export function deleteChannelBinding(bindingId: string): Promise<void> {
  return apiJson<void>(`/api/channel-bindings/${bindingId}`, { method: 'DELETE' })
}

export function updateChannelBinding(
  bindingId: string,
  body: {
    display_name?: string | null
    default_workspace_id?: string | null
    group_mode?: GroupReplyMode
    group_reply_guidance?: string | null
  },
): Promise<ChannelBinding> {
  return apiJson<ChannelBinding>(`/api/channel-bindings/${bindingId}`, {
    method: 'PATCH',
    body: JSON.stringify(body),
  })
}

export function addChannelMember(bindingId: string, userId: string): Promise<ChannelBinding> {
  return apiJson<ChannelBinding>(`/api/channel-bindings/${bindingId}/members/${userId}`, {
    method: 'PUT',
  })
}

export function removeChannelMember(bindingId: string, userId: string): Promise<void> {
  return apiJson<void>(`/api/channel-bindings/${bindingId}/members/${userId}`, { method: 'DELETE' })
}

export function loadMyIdentities(): Promise<PlatformIdentity[]> {
  return apiJson<PlatformIdentity[]>('/api/me/identities')
}

export function unlinkIdentity(platform: ExternalChannel): Promise<void> {
  return apiJson<void>(`/api/me/identities/${platform}`, { method: 'DELETE' })
}

export function inspectClaimToken(token: string): Promise<ClaimTokenInspect> {
  return apiJson<ClaimTokenInspect>(`/api/identities/claim?token=${encodeURIComponent(token)}`)
}

export function consumeClaimToken(token: string): Promise<PlatformIdentity> {
  return apiJson<PlatformIdentity>('/api/identities/claim', {
    method: 'POST',
    body: JSON.stringify({ token }),
  })
}

export function registerWithClaimToken(body: {
  token: string
  name: string
  email: string
  password: string
}): Promise<AuthResponse> {
  return apiJson<AuthResponse>('/api/identities/claim/register', {
    method: 'POST',
    body: JSON.stringify(body),
  })
}

export function listChannelMemory(bindingId: string, offset = 0): Promise<ChannelMemoryPage> {
  return apiJson<ChannelMemoryPage>(`/api/channel-bindings/${encodeURIComponent(bindingId)}/memory?offset=${offset}&limit=100`)
}

export function readChannelMemory(bindingId: string, path: string): Promise<ChannelMemoryNote> {
  return apiJson<ChannelMemoryNote>(`/api/channel-bindings/${encodeURIComponent(bindingId)}/memory/${encodeURIComponent(path)}`)
}

export function saveChannelMemory(
  bindingId: string,
  path: string,
  content: string,
  expectedVersion: string | null,
): Promise<ChannelMemoryNote> {
  return apiJson<ChannelMemoryNote>(`/api/channel-bindings/${encodeURIComponent(bindingId)}/memory/${encodeURIComponent(path)}`, {
    method: 'PUT',
    body: JSON.stringify({ content, expected_version: expectedVersion }),
  })
}

export function deleteChannelMemory(bindingId: string, path: string, expectedVersion: string): Promise<void> {
  return apiJson<void>(
    `/api/channel-bindings/${encodeURIComponent(bindingId)}/memory/${encodeURIComponent(path)}?expected_version=${encodeURIComponent(expectedVersion)}`,
    { method: 'DELETE' },
  )
}

export function listChannelDream(bindingId: string, offset = 0): Promise<ChannelDreamPage> {
  return apiJson<ChannelDreamPage>(`/api/channel-bindings/${encodeURIComponent(bindingId)}/dream?limit=50&offset=${offset}`)
}

export function getChannelDream(bindingId: string, runId: string): Promise<ChannelDreamDetail> {
  return apiJson<ChannelDreamDetail>(`/api/channel-bindings/${encodeURIComponent(bindingId)}/dream/${encodeURIComponent(runId)}`)
}

export function restoreChannelDream(bindingId: string, runId: string): Promise<ChannelDreamDetail> {
  return apiJson<ChannelDreamDetail>(`/api/channel-bindings/${encodeURIComponent(bindingId)}/dream/${encodeURIComponent(runId)}/restore`, {
    method: 'POST',
  })
}

export function getPersonalWeChat(): Promise<PersonalWeChatConnection> {
  return apiJson<PersonalWeChatConnection>('/api/channels/wechat/personal')
}

export function startPersonalWeChatQR(): Promise<PersonalWeChatQRStart> {
  return apiJson<PersonalWeChatQRStart>('/api/channels/wechat/personal/qr', {
    method: 'POST',
  })
}

export function pollPersonalWeChatQR(sessionId: string): Promise<PersonalWeChatQRPoll> {
  return apiJson<PersonalWeChatQRPoll>(`/api/channels/wechat/personal/qr/${encodeURIComponent(sessionId)}`)
}

export function disconnectPersonalWeChat(): Promise<void> {
  return apiJson<void>('/api/channels/wechat/personal', {
    method: 'DELETE',
  })
}
