import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import type { FormEvent, ReactNode } from 'react'
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'

import { ApiError, apiJson } from '../api/client'
import { Card, PageHeader, StatusBadge } from '../components/Page'
import {
  addChannelMember,
  channelRefetchInterval,
  createChannelBinding,
  deleteChannel,
  deleteChannelBinding,
  deleteChannelDevice,
  deleteChannelWorkspace,
  loadChannelBindings,
  loadChannels,
  removeChannelMember,
  saveChannel,
  stoppedChannel,
  upsertChannelDevice,
  upsertChannelWorkspace,
  type ChannelBinding,
  type ChannelConfig,
  type ChannelConfigPatch,
  type ChannelState,
  type ChannelWorkspaceAccessPolicy,
  type ExternalChannel,
} from './api'
import './Channels.css'

const CHANNEL_QUERY_KEY = ['channels'] as const
const BINDINGS_QUERY_KEY = ['channel-bindings'] as const
const CHANNEL_ORDER: ExternalChannel[] = ['discord', 'dingtalk']

interface DeviceOption {
  id: string
  name: string
  scope: 'personal' | 'shared'
}

interface WorkspaceOption {
  id: string
  name: string
  suffix: string
  kind: 'personal' | 'shared'
}

export function ChannelsPage(): ReactNode {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const channels = useQuery({
    queryKey: CHANNEL_QUERY_KEY,
    queryFn: loadChannels,
    refetchInterval: (query) => channelRefetchInterval(
      query.state.data,
      document.visibilityState === 'visible',
    ),
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: true,
  })
  const refetchChannels = channels.refetch

  useEffect(() => {
    const refresh = (): void => {
      if (document.visibilityState === 'visible') void refetchChannels()
    }
    window.addEventListener('focus', refresh)
    return () => {
      window.removeEventListener('focus', refresh)
    }
  }, [refetchChannels])

  const canManage = channels.data?.some((item) => item.can_manage) ?? false

  const updateConfig = (updated: ChannelConfig): void => {
    queryClient.setQueryData<ChannelConfig[]>(CHANNEL_QUERY_KEY, (current) => {
      const configs = current ?? []
      return configs.some((item) => item.channel === updated.channel)
        ? configs.map((item) => item.channel === updated.channel ? updated : item)
        : [...configs, updated]
    })
  }

  const removeConfig = (channel: ExternalChannel): void => {
    updateConfig(stoppedChannel(channel, canManage))
  }

  return (
    <div className="page-scroll channels-page">
      <PageHeader
        eyebrow={t('channels.eyebrow')}
        title={t('channels.title')}
        description={t('channels.description')}
      />
      {channels.isPending ? <p className="page-status">{t('channels.loading')}</p> : null}
      {channels.isError ? (
        <div className="settings-stack">
          <p className="form-error" role="alert">{channelErrorMessage(channels.error, t)}</p>
          <button className="secondary-button channels-retry" type="button" onClick={() => void channels.refetch()}>
            {t('common.retry')}
          </button>
        </div>
      ) : null}
      {channels.isSuccess ? (
        <div className="settings-stack">
          {!channels.data.length ? <p className="form-notice">{t('channels.empty')}</p> : null}
          {CHANNEL_ORDER.map((channel) => (
            <ChannelCard
              key={channel}
              config={channels.data.find((item) => item.channel === channel) ?? stoppedChannel(channel, canManage)}
              onChange={updateConfig}
              onDelete={removeConfig}
            />
          ))}
          <ChannelBindingsSection canManage={canManage} />
        </div>
      ) : null}
    </div>
  )
}

function ChannelCard({
  config,
  onChange,
  onDelete,
}: {
  config: ChannelConfig
  onChange: (config: ChannelConfig) => void
  onDelete: (channel: ExternalChannel) => void
}): ReactNode {
  const { t } = useTranslation()
  const [botToken, setBotToken] = useState('')
  const [clientId, setClientId] = useState('')
  const [clientSecret, setClientSecret] = useState('')
  const [oauthClientId, setOauthClientId] = useState('')
  const [oauthClientSecret, setOauthClientSecret] = useState('')
  const [clearOauth, setClearOauth] = useState(false)
  const [busy, setBusy] = useState<'save' | 'delete' | null>(null)
  const [confirmDelete, setConfirmDelete] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const saveButtonRef = useRef<HTMLButtonElement>(null)
  const deleteButtonRef = useRef<HTMLButtonElement>(null)
  const confirmDeleteButtonRef = useRef<HTMLButtonElement>(null)
  const deleteFocusTarget = useRef<'confirm' | 'trigger' | 'save' | null>(null)
  const displayName = t(`channels.platform.${config.channel}`)

  useLayoutEffect(() => {
    const target = deleteFocusTarget.current
    if (target === 'confirm' && confirmDelete) {
      confirmDeleteButtonRef.current?.focus()
      deleteFocusTarget.current = null
    } else if (target === 'trigger' && !confirmDelete) {
      deleteButtonRef.current?.focus()
      deleteFocusTarget.current = null
    } else if (target === 'save' && busy === null && !config.configured) {
      saveButtonRef.current?.focus()
      deleteFocusTarget.current = null
    }
  }, [busy, config.configured, confirmDelete])

  const submit = async (event: FormEvent<HTMLFormElement>): Promise<void> => {
    event.preventDefault()
    if (busy || !config.can_manage) return
    setNotice(null)
    setError(null)

    const patch: ChannelConfigPatch = {}
    if (config.channel === 'discord') {
      if (!config.configured && !botToken.trim()) {
        setError(t('channels.discordTokenRequired'))
        return
      }
      if (botToken) patch.bot_token = botToken
    } else {
      const hasClientId = Boolean(clientId.trim())
      const hasClientSecret = Boolean(clientSecret.trim())
      if ((!config.configured && (!hasClientId || !hasClientSecret)) || hasClientId !== hasClientSecret) {
        setError(t('channels.dingtalkCredentialsRequired'))
        return
      }
      if (hasClientId && hasClientSecret) {
        patch.client_id = clientId
        patch.client_secret = clientSecret
      }
    }

    if (clearOauth) {
      patch.clear_oauth = true
    } else {
      if (oauthClientId.trim()) patch.oauth_client_id = oauthClientId.trim()
      if (oauthClientSecret.trim()) patch.oauth_client_secret = oauthClientSecret.trim()
    }

    if (Object.keys(patch).length === 0) {
      return
    }

    setBusy('save')
    try {
      const updated = await saveChannel(config.channel, patch)
      onChange(updated)
      setBotToken('')
      setClientId('')
      setClientSecret('')
      setOauthClientId('')
      setOauthClientSecret('')
      setClearOauth(false)
      setNotice(t('channels.saved'))
    } catch (requestError) {
      setError(channelErrorMessage(requestError, t))
    } finally {
      setBusy(null)
    }
  }

  const remove = async (): Promise<void> => {
    if (busy || !config.can_manage) return
    setBusy('delete')
    setError(null)
    try {
      await deleteChannel(config.channel)
      onDelete(config.channel)
      setBotToken('')
      setClientId('')
      setClientSecret('')
      setOauthClientId('')
      setOauthClientSecret('')
      setClearOauth(false)
      setNotice(t('channels.deleted'))
      deleteFocusTarget.current = 'save'
      setConfirmDelete(false)
    } catch (requestError) {
      setError(channelErrorMessage(requestError, t))
    } finally {
      setBusy(null)
    }
  }

  return (
    <section>
      <Card
        title={displayName}
        description={t(`channels.setup.${config.channel}`)}
        actions={<StatusBadge tone={statusTone(config.state)}>{t(`channels.state.${config.state}`)}</StatusBadge>}
      >
        <div className="channel-card-body">
          {config.configured ? <ChannelIdentity config={config} /> : <p className="channel-empty">{config.can_manage ? t('channels.notConfiguredHelp') : t('channels.adminManagedHelp')}</p>}

          {config.configured && config.oauth_configured ? (
            <div className="form-actions">
              <a
                className="secondary-button"
                href={`/api/channels/${config.channel}/oauth/start?redirect_path=%2Fchannels`}
              >
                {t('channels.connectOauth', { platform: displayName })}
              </a>
            </div>
          ) : null}

          {config.can_manage ? (
            <form className="form-grid channel-form" onSubmit={(event) => void submit(event)}>
              {config.channel === 'discord' ? (
                <label className="full-row">
                  <span>{t('channels.botToken')}</span>
                  <input
                    aria-label={t('channels.botToken')}
                    type="password"
                    autoComplete="new-password"
                    value={botToken}
                    onChange={(event) => setBotToken(event.target.value)}
                    placeholder={config.configured ? t('channels.secretSavedPlaceholder') : undefined}
                  />
                  <small>{t('channels.secretHelp')}</small>
                </label>
              ) : (
                <>
                  <label>
                    <span>{t('channels.clientId')}</span>
                    <input
                      aria-label={t('channels.clientId')}
                      type="password"
                      autoComplete="new-password"
                      value={clientId}
                      onChange={(event) => setClientId(event.target.value)}
                      placeholder={config.configured ? t('channels.secretSavedPlaceholder') : undefined}
                    />
                  </label>
                  <label>
                    <span>{t('channels.clientSecret')}</span>
                    <input
                      aria-label={t('channels.clientSecret')}
                      type="password"
                      autoComplete="new-password"
                      value={clientSecret}
                      onChange={(event) => setClientSecret(event.target.value)}
                      placeholder={config.configured ? t('channels.secretSavedPlaceholder') : undefined}
                    />
                  </label>
                  <small className="field-help full-row">{t('channels.secretHelp')}</small>
                </>
              )}

              <label>
                <span>{t('channels.oauthClientId')}</span>
                <input
                  aria-label={t('channels.oauthClientId')}
                  type="text"
                  value={oauthClientId}
                  onChange={(event) => setOauthClientId(event.target.value)}
                  disabled={clearOauth}
                  placeholder={config.oauth_configured ? t('channels.secretSavedPlaceholder') : undefined}
                />
              </label>
              <label>
                <span>{t('channels.oauthClientSecret')}</span>
                <input
                  aria-label={t('channels.oauthClientSecret')}
                  type="password"
                  autoComplete="new-password"
                  value={oauthClientSecret}
                  onChange={(event) => setOauthClientSecret(event.target.value)}
                  disabled={clearOauth}
                  placeholder={config.oauth_configured ? t('channels.secretSavedPlaceholder') : undefined}
                />
              </label>
              {config.oauth_configured ? (
                <label className="checkbox-row full-row">
                  <input
                    type="checkbox"
                    checked={clearOauth}
                    onChange={(event) => setClearOauth(event.target.checked)}
                  />
                  <span>{t('channels.clearOauth')}</span>
                </label>
              ) : null}

              {notice ? <p className="form-notice full-row" role="status">{notice}</p> : null}
              {error ? <p className="form-error full-row" role="alert">{error}</p> : null}
              {config.state === 'degraded' && config.last_error ? (
                <p className="form-error full-row" role="alert">{stableChannelError(config.last_error.code, t)}</p>
              ) : null}
              <div className="form-actions full-row">
                <button ref={saveButtonRef} className="primary-button" type="submit" disabled={busy !== null}>
                  {busy === 'save' ? t('channels.saving') : t('channels.savePlatform', { platform: displayName })}
                </button>
              </div>
            </form>
          ) : (
            config.state === 'degraded' && config.last_error ? (
              <p className="form-error" role="alert">{stableChannelError(config.last_error.code, t)}</p>
            ) : null
          )}

          {config.can_manage && config.configured ? (
            <section className="channel-danger">
              {confirmDelete ? (
                <div className="channel-delete-confirm" role="group" aria-label={t('channels.deleteConfirmTitle', { platform: displayName })}>
                  <p>{t('channels.deleteWarning', { platform: displayName })}</p>
                  <div>
                    <button ref={confirmDeleteButtonRef} className="danger-button" type="button" disabled={busy !== null} onClick={() => void remove()}>
                      {t('channels.confirmDelete', { platform: displayName })}
                    </button>
                    <button className="secondary-button" type="button" disabled={busy !== null} onClick={() => {
                      deleteFocusTarget.current = 'trigger'
                      setConfirmDelete(false)
                    }}>
                      {t('common.cancel')}
                    </button>
                  </div>
                </div>
              ) : (
                <button ref={deleteButtonRef} className="danger-button" type="button" disabled={busy !== null} onClick={() => {
                  deleteFocusTarget.current = 'confirm'
                  setConfirmDelete(true)
                }}>
                  {t('channels.deletePlatform', { platform: displayName })}
                </button>
              )}
            </section>
          ) : null}
        </div>
      </Card>
    </section>
  )
}

function ChannelIdentity({ config }: { config: ChannelConfig }): ReactNode {
  const { t } = useTranslation()
  return (
    <div className="channel-identity">
      {config.bot?.avatar_url ? <img src={config.bot.avatar_url} alt="" /> : <span className="channel-avatar" aria-hidden="true">{config.channel === 'discord' ? 'D' : '钉'}</span>}
      <dl>
        <div><dt>{t('channels.botName')}</dt><dd>{config.bot?.name ?? '—'}</dd></div>
        <div><dt>{t('channels.botId')}</dt><dd><code>{config.bot?.id ?? '—'}</code></dd></div>
        <div><dt>{t('channels.credentials')}</dt><dd>{config.credential_hint ?? '—'}</dd></div>
        <div><dt>{t('channels.oauthStatus')}</dt><dd>{config.oauth_configured ? t('channels.oauthConfigured') : t('channels.oauthUnconfigured')}</dd></div>
      </dl>
    </div>
  )
}

function ChannelBindingsSection({ canManage }: { canManage: boolean }): ReactNode {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const [platform, setPlatform] = useState<ExternalChannel>('discord')
  const [chatId, setChatId] = useState('')
  const [displayName, setDisplayName] = useState('')
  const [bindingError, setBindingError] = useState<string | null>(null)

  const bindings = useQuery({
    queryKey: BINDINGS_QUERY_KEY,
    queryFn: loadChannelBindings,
  })
  const workspaces = useQuery({
    queryKey: ['workspaces'],
    queryFn: () => apiJson<WorkspaceOption[]>('/api/workspaces'),
    enabled: canManage,
  })
  const devices = useQuery({
    queryKey: ['devices'],
    queryFn: () => apiJson<DeviceOption[]>('/api/devices'),
    enabled: canManage,
  })

  const createMutation = useMutation({
    mutationFn: () => createChannelBinding({
      platform,
      chat_id: chatId.trim(),
      display_name: displayName.trim() || null,
    }),
    onSuccess: (created) => {
      setChatId('')
      setDisplayName('')
      setBindingError(null)
      queryClient.setQueryData<ChannelBinding[]>(BINDINGS_QUERY_KEY, (current) => (
        current ? [...current, created] : [created]
      ))
    },
    onError: (err) => setBindingError(channelErrorMessage(err, t)),
  })

  const deleteMutation = useMutation({
    mutationFn: (bindingId: string) => deleteChannelBinding(bindingId),
    onSuccess: (_void, bindingId) => {
      queryClient.setQueryData<ChannelBinding[]>(BINDINGS_QUERY_KEY, (current) => (
        current?.filter((item) => item.id !== bindingId)
      ))
    },
    onError: (err) => setBindingError(channelErrorMessage(err, t)),
  })

  const sharedWorkspaces = (workspaces.data ?? []).filter((w) => w.kind === 'shared')
  const sharedDevices = (devices.data ?? []).filter((d) => d.scope === 'shared')

  return (
    <section>
      <Card
        title={t('channels.bindingsTitle')}
        description={t('channels.bindingsDescription')}
      >
        <div className="channel-card-body">
          {bindingError ? <p className="form-error" role="alert">{bindingError}</p> : null}

          {canManage ? (
            <form
              className="form-grid"
              onSubmit={(event) => {
                event.preventDefault()
                if (!chatId.trim()) return
                createMutation.mutate()
              }}
            >
              <label>
                <span>{t('channels.bindingPlatform')}</span>
                <select
                  aria-label={t('channels.bindingPlatform')}
                  value={platform}
                  onChange={(event) => setPlatform(event.target.value as ExternalChannel)}
                >
                  <option value="discord">{t('channels.platform.discord')}</option>
                  <option value="dingtalk">{t('channels.platform.dingtalk')}</option>
                </select>
              </label>
              <label>
                <span>{t('channels.chatId')}</span>
                <input
                  aria-label={t('channels.chatId')}
                  value={chatId}
                  onChange={(event) => setChatId(event.target.value)}
                  required
                />
              </label>
              <label className="full-row">
                <span>{t('channels.displayName')}</span>
                <input
                  aria-label={t('channels.displayName')}
                  value={displayName}
                  onChange={(event) => setDisplayName(event.target.value)}
                />
              </label>
              <div className="form-actions full-row">
                <button className="primary-button" type="submit" disabled={createMutation.isPending}>
                  {t('channels.createBinding')}
                </button>
              </div>
            </form>
          ) : null}

          {bindings.isSuccess && bindings.data.length === 0 ? (
            <p className="channel-empty">{t('channels.bindingsEmpty')}</p>
          ) : null}

          {bindings.data?.map((binding) => (
            <BindingItemCard
              key={binding.id}
              binding={binding}
              sharedWorkspaces={sharedWorkspaces}
              sharedDevices={sharedDevices}
              onUpdated={(updated) => {
                queryClient.setQueryData<ChannelBinding[]>(BINDINGS_QUERY_KEY, (current) => (
                  current?.map((item) => item.id === updated.id ? updated : item)
                ))
              }}
              onInvalidate={() => void queryClient.invalidateQueries({ queryKey: BINDINGS_QUERY_KEY })}
              onDeleteBinding={() => deleteMutation.mutate(binding.id)}
            />
          ))}
        </div>
      </Card>
    </section>
  )
}

function BindingItemCard({
  binding,
  sharedWorkspaces,
  sharedDevices,
  onUpdated,
  onInvalidate,
  onDeleteBinding,
}: {
  binding: ChannelBinding
  sharedWorkspaces: WorkspaceOption[]
  sharedDevices: DeviceOption[]
  onUpdated: (updated: ChannelBinding) => void
  onInvalidate: () => void
  onDeleteBinding: () => void
}): ReactNode {
  const { t } = useTranslation()
  const [selectedWorkspaceId, setSelectedWorkspaceId] = useState('')
  const [wsAccessPolicy, setWsAccessPolicy] = useState<ChannelWorkspaceAccessPolicy>('channel_members')
  const [wsDmAvailable, setWsDmAvailable] = useState(true)
  const [wsIsDefault, setWsIsDefault] = useState(false)
  const [selectedDeviceId, setSelectedDeviceId] = useState('')
  const [devDmAvailable, setDevDmAvailable] = useState(false)
  const [memberUserId, setMemberUserId] = useState('')

  const saveWorkspace = async (): Promise<void> => {
    if (!selectedWorkspaceId) return
    const updated = await upsertChannelWorkspace(binding.id, selectedWorkspaceId, {
      access_policy: wsAccessPolicy,
      available_in_member_dm: wsDmAvailable,
      is_default: wsIsDefault,
    })
    onUpdated(updated)
    setSelectedWorkspaceId('')
  }

  const saveDevice = async (): Promise<void> => {
    if (!selectedDeviceId) return
    const updated = await upsertChannelDevice(binding.id, selectedDeviceId, {
      available_in_member_dm: devDmAvailable,
    })
    onUpdated(updated)
    setSelectedDeviceId('')
  }

  const saveMember = async (): Promise<void> => {
    if (!memberUserId.trim()) return
    const updated = await addChannelMember(binding.id, memberUserId.trim())
    onUpdated(updated)
    setMemberUserId('')
  }

  return (
    <div className="channel-binding-card">
      <div className="channel-identity">
        <div>
          <strong>{binding.display_name || binding.chat_id}</strong>{' '}
          <code>{t(`channels.platform.${binding.platform}`)} · {binding.chat_id}</code>
        </div>
        {binding.can_manage ? (
          <button className="danger-button" type="button" onClick={onDeleteBinding}>
            {t('channels.deleteBinding')}
          </button>
        ) : null}
      </div>

      <div>
        <h4>{t('channels.boundWorkspaces')}</h4>
        <ul>
          {binding.workspaces.map((ws) => (
            <li key={ws.workspace_id}>
              <span>{ws.workspace_name}@{ws.workspace_suffix}</span>{' '}
              <small>
                ({ws.access_policy === 'channel_members' ? t('channels.accessChannelMembers') : t('channels.accessWorkspaceMembersOnly')})
                {ws.is_default ? ` · ${t('channels.defaultWorkspace')}` : ''}
                {ws.available_in_member_dm ? ` · ${t('channels.availableInMemberDm')}` : ''}
              </small>
              {binding.can_manage ? (
                <>
                  {!ws.is_default ? (
                    <button
                      className="text-button"
                      type="button"
                      onClick={() => void upsertChannelWorkspace(binding.id, ws.workspace_id, {
                        access_policy: ws.access_policy,
                        available_in_member_dm: ws.available_in_member_dm,
                        is_default: true,
                      }).then(onUpdated)}
                    >
                      {t('channels.setDefault')}
                    </button>
                  ) : null}
                  <button
                    className="text-button"
                    type="button"
                    onClick={() => void deleteChannelWorkspace(binding.id, ws.workspace_id).then(onInvalidate)}
                  >
                    {t('channels.unbind')}
                  </button>
                </>
              ) : null}
            </li>
          ))}
        </ul>
        {binding.can_manage && sharedWorkspaces.length > 0 ? (
          <div className="form-grid">
            <select value={selectedWorkspaceId} onChange={(e) => setSelectedWorkspaceId(e.target.value)}>
              <option value="">{t('channels.bindWorkspace')}</option>
              {sharedWorkspaces.map((w) => (
                <option key={w.id} value={w.id}>{w.name}@{w.suffix}</option>
              ))}
            </select>
            <select value={wsAccessPolicy} onChange={(e) => setWsAccessPolicy(e.target.value as ChannelWorkspaceAccessPolicy)}>
              <option value="channel_members">{t('channels.accessChannelMembers')}</option>
              <option value="workspace_members_only">{t('channels.accessWorkspaceMembersOnly')}</option>
            </select>
            <label className="checkbox-row">
              <input type="checkbox" checked={wsDmAvailable} onChange={(e) => setWsDmAvailable(e.target.checked)} />
              <span>{t('channels.availableInMemberDm')}</span>
            </label>
            <label className="checkbox-row">
              <input type="checkbox" checked={wsIsDefault} onChange={(e) => setWsIsDefault(e.target.checked)} />
              <span>{t('channels.defaultWorkspace')}</span>
            </label>
            <button className="secondary-button" type="button" onClick={() => void saveWorkspace()}>
              {t('channels.bindWorkspace')}
            </button>
          </div>
        ) : null}
      </div>

      <div>
        <h4>{t('channels.boundDevices')}</h4>
        <ul>
          {binding.devices.map((dev) => (
            <li key={dev.device_id}>
              <span>{dev.device_name}</span>{' '}
              <small>{dev.available_in_member_dm ? t('channels.availableInMemberDm') : ''}</small>
              {binding.can_manage ? (
                <button
                  className="text-button"
                  type="button"
                  onClick={() => void deleteChannelDevice(binding.id, dev.device_id).then(onInvalidate)}
                >
                  {t('channels.unbind')}
                </button>
              ) : null}
            </li>
          ))}
        </ul>
        {binding.can_manage && sharedDevices.length > 0 ? (
          <div className="form-grid">
            <select value={selectedDeviceId} onChange={(e) => setSelectedDeviceId(e.target.value)}>
              <option value="">{t('channels.bindDevice')}</option>
              {sharedDevices.map((d) => (
                <option key={d.id} value={d.id}>{d.name}</option>
              ))}
            </select>
            <label className="checkbox-row">
              <input type="checkbox" checked={devDmAvailable} onChange={(e) => setDevDmAvailable(e.target.checked)} />
              <span>{t('channels.availableInMemberDm')}</span>
            </label>
            <button className="secondary-button" type="button" onClick={() => void saveDevice()}>
              {t('channels.bindDevice')}
            </button>
          </div>
        ) : null}
      </div>

      <div>
        <h4>{t('channels.members')}</h4>
        <ul>
          {binding.members.map((member) => (
            <li key={member.user_id}>
              <span>{member.name} ({member.email}) · {member.source}</span>
              {binding.can_manage ? (
                <button
                  className="text-button"
                  type="button"
                  onClick={() => void removeChannelMember(binding.id, member.user_id).then(onInvalidate)}
                >
                  {t('channels.unbind')}
                </button>
              ) : null}
            </li>
          ))}
        </ul>
        {binding.can_manage ? (
          <div className="form-grid">
            <input
              aria-label={t('channels.addMemberUserId')}
              placeholder={t('channels.addMemberUserId')}
              value={memberUserId}
              onChange={(e) => setMemberUserId(e.target.value)}
            />
            <button className="secondary-button" type="button" onClick={() => void saveMember()}>
              {t('channels.addMember')}
            </button>
          </div>
        ) : null}
      </div>
    </div>
  )
}

function statusTone(state: ChannelState): 'neutral' | 'success' | 'warning' | 'danger' {
  if (state === 'ready') return 'success'
  if (state === 'degraded') return 'danger'
  if (state === 'connecting') return 'warning'
  return 'neutral'
}

type Translator = (key: string, options?: Record<string, unknown>) => string

function stableChannelError(code: string, t: Translator): string {
  const normalized = code.toUpperCase()
  const knownCodes = new Set([
    'CHANNEL_NOT_SUPPORTED',
    'CHANNEL_CONFIG_NOT_FOUND',
    'CHANNEL_CREDENTIALS_INVALID',
    'CHANNEL_CREDENTIALS_UNVERIFIED',
    'CHANNEL_BOT_ALREADY_BOUND',
    'CHANNEL_OAUTH_NOT_CONFIGURED',
    'CHANNEL_BINDING_NOT_FOUND',
    'CHANNEL_BINDING_CONFLICT',
    'CHANNEL_NOT_READY',
    'CHANNEL_TARGET_FORBIDDEN',
    'CHANNEL_ATTACHMENT_NOT_ALLOWED',
    'CHANNEL_PAYLOAD_TOO_LARGE',
    'CHANNEL_DELIVERY_FAILED',
    'CHANNEL_DELIVERY_UNKNOWN',
    'CHANNEL_RETRY_REQUIRES_NEW_TURN',
    'CHANNEL_RUNTIME_FACTORY_FAILED',
    'CHANNEL_RUNTIME_PLATFORM_MISMATCH',
    'CHANNEL_RUNTIME_START_FAILED',
    'CHANNEL_RUNTIME_EXITED',
    'CHANNEL_RUNTIME_CLOSED',
    'CHANNEL_PENDING_RECOVERY_FAILED',
    'CHANNEL_RUNTIME_STOP_TIMEOUT',
    'CHANNEL_RUNTIME_STOP_FAILED',
    'CHANNEL_RUNTIME_UNAVAILABLE',
  ])
  return knownCodes.has(normalized)
    ? t(`channels.errors.${normalized}`)
    : t('channels.errors.default')
}

function channelErrorMessage(error: unknown, t: Translator): string {
  return error instanceof ApiError
    ? stableChannelError(error.code, t)
    : t('channels.errors.default')
}
