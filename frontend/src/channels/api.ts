import { apiJson } from '../api/client'
import type { AuthResponse } from '../api/types'

export type ExternalChannel = 'discord' | 'dingtalk'
export type ChannelState = 'stopped' | 'connecting' | 'ready' | 'degraded'
export type ChannelWorkspaceAccessPolicy = 'channel_members' | 'workspace_members_only'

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
  client_id?: string
  client_secret?: string
  oauth_client_id?: string
  oauth_client_secret?: string
  clear_oauth?: boolean
}

export interface ChannelBoundWorkspace {
  workspace_id: string
  workspace_name: string
  workspace_suffix: string
  access_policy: ChannelWorkspaceAccessPolicy
  available_in_member_dm: boolean
  is_default: boolean
  created_at: string
}

export interface ChannelBoundDevice {
  device_id: string
  device_name: string
  shared_access: 'all_users' | 'bound_channels_only'
  available_in_member_dm: boolean
  created_at: string
}

export interface ChannelMember {
  user_id: string
  name: string
  email: string
  source: 'observed' | 'manual'
  last_seen_at: string
}

export interface ChannelBinding {
  id: string
  platform: ExternalChannel
  chat_id: string
  display_name: string | null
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

export function upsertChannelWorkspace(
  bindingId: string,
  workspaceId: string,
  body: {
    access_policy: ChannelWorkspaceAccessPolicy
    available_in_member_dm: boolean
    is_default: boolean
  },
): Promise<ChannelBinding> {
  return apiJson<ChannelBinding>(`/api/channel-bindings/${bindingId}/workspaces/${workspaceId}`, {
    method: 'PUT',
    body: JSON.stringify(body),
  })
}

export function deleteChannelWorkspace(bindingId: string, workspaceId: string): Promise<void> {
  return apiJson<void>(`/api/channel-bindings/${bindingId}/workspaces/${workspaceId}`, { method: 'DELETE' })
}

export function upsertChannelDevice(
  bindingId: string,
  deviceId: string,
  body: { available_in_member_dm: boolean },
): Promise<ChannelBinding> {
  return apiJson<ChannelBinding>(`/api/channel-bindings/${bindingId}/devices/${deviceId}`, {
    method: 'PUT',
    body: JSON.stringify(body),
  })
}

export function deleteChannelDevice(bindingId: string, deviceId: string): Promise<void> {
  return apiJson<void>(`/api/channel-bindings/${bindingId}/devices/${deviceId}`, { method: 'DELETE' })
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
