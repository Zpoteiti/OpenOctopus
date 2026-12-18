import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  BookMarked,
  ExternalLink,
  FolderKanban,
  Hash,
  Laptop,
  MoonStar,
  Plus,
  QrCode,
  RefreshCw,
  RotateCcw,
  Save,
  Smartphone,
  Trash2,
  UserPlus,
  Users,
} from 'lucide-react'
import type { FormEvent, ReactNode } from 'react'
import { useCallback, useContext, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'

import { AdminTabs } from '../admin/Admin'
import { ApiError } from '../api/client'
import { AuthenticatedUserContext } from '../auth/context'
import { Card, PageHeader, StatusBadge } from '../components/Page'
import { cn } from '../ui/cn'
import {
  addChannelMember,
  channelRefetchInterval,
  createChannelBinding,
  deleteChannel,
  deleteChannelBinding,
  deleteChannelMemory,
  disconnectPersonalWeChat,
  getChannelDream,
  getPersonalWeChat,
  listChannelDream,
  listChannelMemory,
  loadChannelBindings,
  loadChannels,
  loadMyIdentities,
  pollPersonalWeChatQR,
  readChannelMemory,
  removeChannelMember,
  restoreChannelDream,
  saveChannel,
  saveChannelMemory,
  startPersonalWeChatQR,
  stoppedChannel,
  unlinkIdentity,
  updateChannelBinding,
  type ChannelBinding,
  type ChannelConfig,
  type ChannelConfigPatch,
  type ChannelDreamDetail,
  type ChannelMemoryNote,
  type ChannelState,
  type ExternalChannel,
  type PersonalWeChatConnection,
  type PersonalWeChatQRStatus,
  type PlatformIdentity,
} from './api'
import './Channels.css'

const CHANNEL_QUERY_KEY = ['channels'] as const
const BINDINGS_QUERY_KEY = ['channel-bindings'] as const
const IDENTITIES_QUERY_KEY = ['my-identities'] as const
const WECHAT_PERSONAL_QUERY_KEY = ['personal-wechat'] as const
const CHANNEL_ORDER: ExternalChannel[] = ['discord', 'telegram', 'slack', 'wecom']

function useChannelsQuery() {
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

  return channels
}

export function AdminChannelsPage(): ReactNode {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const channels = useChannelsQuery()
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
    <div className="page-scroll">
      <PageHeader
        eyebrow={t('nav.admin')}
        title={t('admin.channels')}
        description={t('admin.channelsDescription')}
        actions={<AdminTabs />}
      />
      {channels.isPending ? <p className="page-status">{t('channels.loading')}</p> : null}
      {channels.isError ? (
        <div className="settings-stack">
          <p className="form-error" role="alert">{channelErrorMessage(channels.error, t)}</p>
          <div>
            <button className="secondary-button" type="button" onClick={() => void channels.refetch()}>
              {t('common.retry')}
            </button>
          </div>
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
        </div>
      ) : null}
    </div>
  )
}

export function ChannelsPage(): ReactNode {
  const { t } = useTranslation()
  const authUser = useContext(AuthenticatedUserContext)
  const channels = useChannelsQuery()
  const identities = useQuery({
    queryKey: IDENTITIES_QUERY_KEY,
    queryFn: loadMyIdentities,
  })
  const canManage = authUser?.is_admin ?? (channels.data?.some((item) => item.can_manage) ?? false)

  return (
    <div className="page-scroll">
      <PageHeader
        eyebrow={t('channels.eyebrow')}
        title={t('channels.title')}
        description={t('channels.description')}
        actions={canManage ? (
          <Link className="secondary-button" to="/admin/channels">
            {t('channels.manageBots')}
          </Link>
        ) : undefined}
      />
      {channels.isPending ? <p className="page-status">{t('channels.loading')}</p> : null}
      {channels.isError ? (
        <div className="settings-stack">
          <p className="form-error" role="alert">{channelErrorMessage(channels.error, t)}</p>
          <div>
            <button className="secondary-button" type="button" onClick={() => void channels.refetch()}>
              {t('common.retry')}
            </button>
          </div>
        </div>
      ) : null}
      {channels.isSuccess ? (
        <div className="settings-stack">
          <MyChatAccountsSection
            channels={channels.data}
            identities={identities.data ?? []}
            identitiesError={identities.error}
          />
          <PersonalWeChatSection />
          <ChannelBindingsSection canManage={canManage} />
        </div>
      ) : null}
    </div>
  )
}

function MyChatAccountsSection({
  channels,
  identities,
  identitiesError,
}: {
  channels: ChannelConfig[]
  identities: PlatformIdentity[]
  identitiesError: unknown
}): ReactNode {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const [unlinkError, setUnlinkError] = useState<string | null>(null)

  const unlinkMutation = useMutation({
    mutationFn: (platform: ExternalChannel) => unlinkIdentity(platform),
    onSuccess: (_void, platform) => {
      setUnlinkError(null)
      queryClient.setQueryData<PlatformIdentity[]>(IDENTITIES_QUERY_KEY, (current) => (
        current?.filter((item) => item.platform !== platform)
      ))
    },
    onError: (err) => setUnlinkError(channelErrorMessage(err, t)),
  })

  const configuredChannels = CHANNEL_ORDER.map((channel) => (
    channels.find((item) => item.channel === channel)
  )).filter((item): item is ChannelConfig => Boolean(item?.configured))

  return (
    <section>
      <Card
        title={t('channels.myAccountsTitle')}
        description={t('channels.myAccountsDescription')}
      >
        <div className="space-y-4">
          {identitiesError ? <p className="form-error" role="alert">{channelErrorMessage(identitiesError, t)}</p> : null}
          {unlinkError ? <p className="form-error" role="alert">{unlinkError}</p> : null}

          {configuredChannels.length === 0 ? (
            <p className="m-0 py-2 text-[13.5px] text-[var(--ink-muted)]">
              {t('channels.myAccountsEmpty')}
            </p>
          ) : (
            <ul className="m-0 divide-y divide-[var(--border)] list-none p-0">
              {configuredChannels.map((item) => {
                const displayName = t(`channels.platform.${item.channel}`)
                const linked = identities.find((identity) => identity.platform === item.channel)
                return (
                  <li key={item.channel} className="space-y-2 py-4 first:pt-0 last:pb-0">
                    <div className="flex flex-wrap items-center justify-between gap-3">
                      <div className="flex flex-wrap items-center gap-2.5">
                        <strong className="text-[14px] font-semibold text-[var(--ink)]">{displayName}</strong>
                        <StatusBadge tone={statusTone(item.state)}>{t(`channels.state.${item.state}`)}</StatusBadge>
                        {item.bot?.name ? (
                          <span className="text-[12.5px] text-[var(--ink-muted)]">@{item.bot.name.replace(/^@/, '')}</span>
                        ) : null}
                      </div>

                      <div className="flex flex-wrap items-center gap-2">
                        {linked ? (
                          <>
                            <span className="rounded-md bg-[var(--brand-soft)] px-2.5 py-1 text-[12.5px] font-medium text-[var(--brand-ink)]">
                              {t('channels.linkedAs', { username: linked.platform_username ?? linked.platform_user_id })}
                            </span>
                            <button
                              type="button"
                              className="secondary-button h-8 px-3 text-[12.5px]"
                              disabled={unlinkMutation.isPending}
                              onClick={() => unlinkMutation.mutate(item.channel)}
                            >
                              {t('account.unlinkIdentity', { platform: displayName })}
                            </button>
                          </>
                        ) : item.oauth_configured ? (
                          <a
                            className="primary-button h-8 px-3 text-[12.5px]"
                            href={`/api/channels/${item.channel}/oauth/start?redirect_path=%2Fchannels`}
                          >
                            <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
                            <span>{t('channels.connectOauth', { platform: displayName })}</span>
                          </a>
                        ) : null}
                      </div>
                    </div>

                    {!linked ? (
                      <p className="m-0 text-[12.5px] text-[var(--ink-secondary)]">
                        {t('channels.dmLinkHint', { platform: displayName })}
                      </p>
                    ) : null}

                    {item.state === 'degraded' && item.last_error ? (
                      <p className="form-error" role="alert">{stableChannelError(item.last_error.code, t)}</p>
                    ) : null}
                  </li>
                )
              })}
            </ul>
          )}
        </div>
      </Card>
    </section>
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
  const [appToken, setAppToken] = useState('')
  const [botId, setBotId] = useState('')
  const [botSecret, setBotSecret] = useState('')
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
  const supportsOauth = config.channel === 'discord' || config.channel === 'slack'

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
    if (config.channel === 'slack') {
      const hasBotToken = Boolean(botToken.trim())
      const hasAppToken = Boolean(appToken.trim())
      if (!config.configured && (!hasBotToken || !hasAppToken)) {
        setError(t('channels.slackTokensRequired'))
        return
      }
      if (hasBotToken) patch.bot_token = botToken.trim()
      if (hasAppToken) patch.app_token = appToken.trim()
    } else if (config.channel === 'wecom') {
      const hasBotId = Boolean(botId.trim())
      const hasBotSecret = Boolean(botSecret.trim())
      if (!config.configured && (!hasBotId || !hasBotSecret)) {
        setError(t('channels.wecomCredentialsRequired'))
        return
      }
      if (hasBotId) patch.bot_id = botId.trim()
      if (hasBotSecret) patch.bot_secret = botSecret.trim()
    } else {
      if (!config.configured && !botToken.trim()) {
        setError(t('channels.botTokenRequired', { platform: displayName }))
        return
      }
      if (botToken.trim()) patch.bot_token = botToken.trim()
    }

    if (supportsOauth) {
      if (clearOauth) {
        patch.clear_oauth = true
      } else {
        if (oauthClientId.trim()) patch.oauth_client_id = oauthClientId.trim()
        if (oauthClientSecret.trim()) patch.oauth_client_secret = oauthClientSecret.trim()
      }
    }

    if (Object.keys(patch).length === 0) return

    setBusy('save')
    try {
      const updated = await saveChannel(config.channel, patch)
      onChange(updated)
      setBotToken('')
      setAppToken('')
      setBotId('')
      setBotSecret('')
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
      setAppToken('')
      setBotId('')
      setBotSecret('')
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
        <div className="space-y-5">
          {config.configured ? (
            <ChannelIdentity config={config} />
          ) : (
            <p className="m-0 text-[13.5px] text-[var(--ink-secondary)]">
              {config.can_manage ? t('channels.notConfiguredHelp') : t('channels.adminManagedHelp')}
            </p>
          )}

          {config.can_manage ? (
            <form className="form-grid border-t border-[var(--border)] pt-5" onSubmit={(event) => void submit(event)}>
              {config.channel === 'slack' ? (
                <>
                  <label>
                    <span>{t('channels.botToken')}</span>
                    <input
                      aria-label={t('channels.botToken')}
                      type="password"
                      autoComplete="new-password"
                      value={botToken}
                      onChange={(event) => setBotToken(event.target.value)}
                      placeholder={config.configured ? t('channels.secretSavedPlaceholder') : undefined}
                    />
                  </label>
                  <label>
                    <span>{t('channels.appToken')}</span>
                    <input
                      aria-label={t('channels.appToken')}
                      type="password"
                      autoComplete="new-password"
                      value={appToken}
                      onChange={(event) => setAppToken(event.target.value)}
                      placeholder={config.configured ? t('channels.secretSavedPlaceholder') : undefined}
                    />
                  </label>
                  <small className="field-help full-row">{t('channels.secretHelp')}</small>
                </>
              ) : config.channel === 'wecom' ? (
                <>
                  <label>
                    <span>{t('channels.wecomBotId')}</span>
                    <input
                      aria-label={t('channels.wecomBotId')}
                      type="text"
                      value={botId}
                      onChange={(event) => setBotId(event.target.value)}
                      placeholder={config.bot?.id ?? undefined}
                    />
                  </label>
                  <label>
                    <span>{t('channels.wecomSecret')}</span>
                    <input
                      aria-label={t('channels.wecomSecret')}
                      type="password"
                      autoComplete="new-password"
                      value={botSecret}
                      onChange={(event) => setBotSecret(event.target.value)}
                      placeholder={config.configured ? t('channels.secretSavedPlaceholder') : undefined}
                    />
                  </label>
                  <small className="field-help full-row">{t('channels.secretHelp')}</small>
                </>
              ) : (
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
              )}

              {supportsOauth ? (
                <>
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
                    <label className="toggle-field full-row">
                      <input
                        type="checkbox"
                        checked={clearOauth}
                        onChange={(event) => setClearOauth(event.target.checked)}
                      />
                      <span>{t('channels.clearOauth')}</span>
                    </label>
                  ) : null}
                </>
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
            <section className="border-t border-[var(--border)] pt-5">
              {confirmDelete ? (
                <div
                  className="space-y-3 rounded-xl border border-[color-mix(in_srgb,var(--danger),transparent_70%)] bg-[var(--danger-soft)] p-4"
                  role="group"
                  aria-label={t('channels.deleteConfirmTitle', { platform: displayName })}
                >
                  <p className="m-0 text-[13px] leading-relaxed text-[var(--danger)]">
                    {t('channels.deleteWarning', { platform: displayName })}
                  </p>
                  <div className="flex flex-wrap gap-2">
                    <button
                      ref={confirmDeleteButtonRef}
                      className="danger-button"
                      type="button"
                      disabled={busy !== null}
                      onClick={() => void remove()}
                    >
                      {t('channels.confirmDelete', { platform: displayName })}
                    </button>
                    <button
                      className="secondary-button"
                      type="button"
                      disabled={busy !== null}
                      onClick={() => {
                        deleteFocusTarget.current = 'trigger'
                        setConfirmDelete(false)
                      }}
                    >
                      {t('common.cancel')}
                    </button>
                  </div>
                </div>
              ) : (
                <button
                  ref={deleteButtonRef}
                  className="danger-button"
                  type="button"
                  disabled={busy !== null}
                  onClick={() => {
                    deleteFocusTarget.current = 'confirm'
                    setConfirmDelete(true)
                  }}
                >
                  <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>{t('channels.deletePlatform', { platform: displayName })}</span>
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
    <div className="flex flex-wrap items-start gap-4 rounded-xl border border-[var(--border)] bg-[var(--sidebar)]/65 p-4">
      {config.bot?.avatar_url ? (
        <img src={config.bot.avatar_url} alt="" className="h-11 w-11 shrink-0 rounded-xl object-cover" />
      ) : (
        <span
          className="inline-flex h-11 w-11 shrink-0 items-center justify-center rounded-xl border border-[var(--brand-border)] bg-[var(--brand-soft)] text-[15px] font-semibold text-[var(--brand-ink)]"
          aria-hidden="true"
        >
          {config.channel === 'discord'
            ? 'D'
            : config.channel === 'telegram'
              ? 'T'
              : config.channel === 'slack'
                ? 'S'
                : 'W'}
        </span>
      )}
      <dl className="detail-grid flex-1">
        <div><dt>{t('channels.botName')}</dt><dd>{config.bot?.name ?? '—'}</dd></div>
        <div><dt>{t('channels.botId')}</dt><dd><code className="text-[12.5px]">{config.bot?.id ?? '—'}</code></dd></div>
        <div><dt>{t('channels.credentials')}</dt><dd>{config.credential_hint ?? '—'}</dd></div>
        {config.channel === 'discord' || config.channel === 'slack' ? (
          <div><dt>{t('channels.oauthStatus')}</dt><dd>{config.oauth_configured ? t('channels.oauthConfigured') : t('channels.oauthUnconfigured')}</dd></div>
        ) : null}
      </dl>
    </div>
  )
}

function PersonalWeChatSection(): ReactNode {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const [qrSession, setQrSession] = useState<{
    sessionId: string
    qrcodeDataUri: string
    status: PersonalWeChatQRStatus
  } | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const wechat = useQuery({
    queryKey: WECHAT_PERSONAL_QUERY_KEY,
    queryFn: getPersonalWeChat,
  })

  const startQr = useMutation({
    mutationFn: startPersonalWeChatQR,
    onSuccess: (started) => {
      setError(null)
      setNotice(null)
      setQrSession({
        sessionId: started.session_id,
        qrcodeDataUri: started.qrcode_data_uri,
        status: 'wait',
      })
    },
    onError: (err) => setError(channelErrorMessage(err, t)),
  })

  const disconnect = useMutation({
    mutationFn: disconnectPersonalWeChat,
    onSuccess: () => {
      setQrSession(null)
      setError(null)
      setNotice(null)
      queryClient.setQueryData<PersonalWeChatConnection>(WECHAT_PERSONAL_QUERY_KEY, {
        status: 'disconnected',
      })
    },
    onError: (err) => setError(channelErrorMessage(err, t)),
  })

  const activeSessionId = qrSession?.sessionId ?? null
  const activeQrStatus = qrSession?.status ?? null

  useEffect(() => {
    if (!activeSessionId || (activeQrStatus !== 'wait' && activeQrStatus !== 'scaned')) {
      return
    }
    let cancelled = false
    const timer = window.setInterval(() => {
      void pollPersonalWeChatQR(activeSessionId)
        .then((polled) => {
          if (cancelled) return
          if (polled.status === 'confirmed') {
            setQrSession(null)
            setNotice(t('channels.wechatPersonal.qrStatus.confirmed'))
            if (polled.connection) {
              queryClient.setQueryData(WECHAT_PERSONAL_QUERY_KEY, polled.connection)
            }
            void queryClient.invalidateQueries({ queryKey: WECHAT_PERSONAL_QUERY_KEY })
          } else if (polled.status === 'expired') {
            setQrSession(null)
            setError(t('channels.wechatPersonal.qrStatus.expired'))
          } else {
            setQrSession((prev) => (prev && prev.sessionId === activeSessionId ? { ...prev, status: polled.status } : prev))
          }
        })
        .catch((err) => {
          if (cancelled) return
          setQrSession(null)
          setError(channelErrorMessage(err, t))
        })
    }, 1500)
    return () => {
      cancelled = true
      window.clearInterval(timer)
    }
  }, [activeSessionId, activeQrStatus, queryClient, t])

  const status = wechat.data?.status ?? 'disconnected'
  const tone = status === 'connected' ? 'success' : status === 'expired' ? 'danger' : 'neutral'

  return (
    <section>
      <Card
        title={t('channels.wechatPersonal.title')}
        description={t('channels.wechatPersonal.description')}
        actions={<StatusBadge tone={tone}>{t(`channels.wechatPersonal.status.${status}`)}</StatusBadge>}
      >
        <div className="space-y-4">
          {wechat.isError ? (
            <p className="form-error" role="alert">{channelErrorMessage(wechat.error, t)}</p>
          ) : null}
          {notice ? <p className="form-notice" role="status">{notice}</p> : null}
          {error ? <p className="form-error" role="alert">{error}</p> : null}
          {wechat.data?.status === 'expired' && wechat.data.last_error ? (
            <p className="form-error" role="alert">{wechat.data.last_error}</p>
          ) : null}

          {wechat.data?.status === 'connected' ? (
            <div className="flex flex-wrap items-center justify-between gap-4 rounded-xl border border-[var(--border)] bg-[var(--sidebar)]/65 p-4">
              <dl className="detail-grid flex-1">
                <div>
                  <dt>{t('channels.wechatPersonal.userId')}</dt>
                  <dd><code className="text-[12.5px]">{wechat.data.ilink_user_id ?? '—'}</code></dd>
                </div>
                <div>
                  <dt>{t('channels.wechatPersonal.botId')}</dt>
                  <dd><code className="text-[12.5px]">{wechat.data.ilink_bot_id ?? '—'}</code></dd>
                </div>
              </dl>
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  className="secondary-button h-8 px-3 text-[12.5px]"
                  disabled={startQr.isPending || disconnect.isPending}
                  onClick={() => startQr.mutate()}
                >
                  <QrCode className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>{t('channels.wechatPersonal.reconnect')}</span>
                </button>
                <button
                  type="button"
                  className="danger-button h-8 px-3 text-[12.5px]"
                  disabled={disconnect.isPending}
                  onClick={() => disconnect.mutate()}
                >
                  <span>{t('channels.wechatPersonal.disconnect')}</span>
                </button>
              </div>
            </div>
          ) : (
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="flex items-center gap-2 text-[13px] text-[var(--ink-secondary)]">
                <Smartphone className="h-4 w-4 text-[var(--ink-muted)]" aria-hidden="true" />
                <span>{t('channels.wechatPersonal.qrHint')}</span>
              </div>
              <button
                type="button"
                className="primary-button h-8 px-3 text-[12.5px]"
                disabled={startQr.isPending}
                onClick={() => startQr.mutate()}
              >
                <QrCode className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{startQr.isPending ? t('channels.wechatPersonal.starting') : t('channels.wechatPersonal.connect')}</span>
              </button>
            </div>
          )}

          {qrSession ? (
            <div className="flex flex-col items-center gap-3 rounded-xl border border-[var(--border)] bg-[var(--sidebar)]/55 p-4 text-center">
              <img
                src={qrSession.qrcodeDataUri}
                alt={t('channels.wechatPersonal.qrAlt')}
                className="h-48 w-48 rounded-lg border border-[var(--border)] bg-white p-2"
              />
              <p className="m-0 text-[13px] font-medium text-[var(--ink)]">
                {t(`channels.wechatPersonal.qrStatus.${qrSession.status}`)}
              </p>
            </div>
          ) : null}
        </div>
      </Card>
    </section>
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

  return (
    <section>
      <Card
        title={t('channels.bindingsTitle')}
        description={t('channels.bindingsDescription')}
      >
        <div className="space-y-5">
          {bindingError ? <p className="form-error" role="alert">{bindingError}</p> : null}

          {canManage ? (
            <form
              className="form-grid rounded-xl border border-[var(--border)] bg-[var(--sidebar)]/55 p-4"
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
                  <option value="telegram">{t('channels.platform.telegram')}</option>
                  <option value="slack">{t('channels.platform.slack')}</option>
                  <option value="wecom">{t('channels.platform.wecom')}</option>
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
                  <Plus className="h-4 w-4" aria-hidden="true" />
                  <span>{t('channels.createBinding')}</span>
                </button>
              </div>
            </form>
          ) : null}

          {bindings.isSuccess && bindings.data.length === 0 ? (
            <p className="m-0 py-4 text-center text-[13.5px] text-[var(--ink-muted)]">
              {t('channels.bindingsEmpty')}
            </p>
          ) : null}

          <div className="space-y-4">
            {bindings.data?.map((binding) => (
              <BindingItemCard
                key={binding.id}
                binding={binding}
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
        </div>
      </Card>
    </section>
  )
}

type BindingTab = 'overview' | 'memory' | 'dream'

function BindingItemCard({
  binding,
  onUpdated,
  onInvalidate,
  onDeleteBinding,
}: {
  binding: ChannelBinding
  onUpdated: (updated: ChannelBinding) => void
  onInvalidate: () => void
  onDeleteBinding: () => void
}): ReactNode {
  const { t } = useTranslation()
  const [memberUserId, setMemberUserId] = useState('')
  const [tab, setTab] = useState<BindingTab>('overview')
  const [groupMode, setGroupMode] = useState(binding.group_mode)
  const [groupGuidance, setGroupGuidance] = useState(binding.group_reply_guidance ?? '')
  const [savingReplyMode, setSavingReplyMode] = useState(false)
  const [replyModeError, setReplyModeError] = useState<string | null>(null)

  const saveReplyMode = async (): Promise<void> => {
    if (!binding.can_manage) return
    setSavingReplyMode(true)
    setReplyModeError(null)
    try {
      const updated = await updateChannelBinding(binding.id, {
        group_mode: groupMode,
        group_reply_guidance: groupGuidance.trim() ? groupGuidance.trim() : null,
      })
      onUpdated(updated)
    } catch (error) {
      setReplyModeError(error instanceof Error ? error.message : String(error))
    } finally {
      setSavingReplyMode(false)
    }
  }

  const saveMember = async (): Promise<void> => {
    if (!memberUserId.trim()) return
    const updated = await addChannelMember(binding.id, memberUserId.trim())
    onUpdated(updated)
    setMemberUserId('')
  }

  return (
    <div className="overflow-hidden rounded-2xl border border-[var(--border)] bg-[var(--canvas)]">
      {/* Binding header */}
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--border)] bg-[var(--sidebar)]/65 px-4 py-3.5">
        <div className="flex min-w-0 items-center gap-2.5">
          <span className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-[var(--brand-border)] bg-[var(--brand-soft)] text-[var(--brand-ink)]">
            <Hash className="h-4 w-4" aria-hidden="true" />
          </span>
          <div className="min-w-0">
            <strong className="block truncate text-[14.5px] font-semibold text-[var(--ink)]">
              {binding.display_name || binding.chat_id}
            </strong>
            <code className="text-[12px] text-[var(--ink-muted)]">
              {t(`channels.platform.${binding.platform}`)} · {binding.chat_id}
            </code>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <div className="inline-flex rounded-lg border border-[var(--border)] bg-[var(--surface)] p-0.5 text-[12.5px]">
            <button
              type="button"
              onClick={() => setTab('overview')}
              className={cn(
                'rounded-md px-2.5 py-1 font-medium transition-colors',
                tab === 'overview' ? 'bg-[var(--surface-subtle)] text-[var(--ink)]' : 'text-[var(--ink-muted)] hover:text-[var(--ink)]',
              )}
            >
              {t('channels.members')}
            </button>
            <button
              type="button"
              onClick={() => setTab('memory')}
              className={cn(
                'inline-flex items-center gap-1 rounded-md px-2.5 py-1 font-medium transition-colors',
                tab === 'memory' ? 'bg-[var(--surface-subtle)] text-[var(--ink)]' : 'text-[var(--ink-muted)] hover:text-[var(--ink)]',
              )}
            >
              <BookMarked className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{t('nav.memory')}</span>
            </button>
            <button
              type="button"
              onClick={() => setTab('dream')}
              className={cn(
                'inline-flex items-center gap-1 rounded-md px-2.5 py-1 font-medium transition-colors',
                tab === 'dream' ? 'bg-[var(--surface-subtle)] text-[var(--ink)]' : 'text-[var(--ink-muted)] hover:text-[var(--ink)]',
              )}
            >
              <MoonStar className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{t('automations.dreamTitle', { defaultValue: 'Dream' })}</span>
            </button>
          </div>

          {binding.can_manage ? (
            <button className="danger-button h-8 px-2.5 text-[12.5px]" type="button" onClick={onDeleteBinding}>
              <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{t('channels.deleteBinding')}</span>
            </button>
          ) : null}
        </div>
      </div>

      {/* Tab body */}
      <div className="p-4">
        {tab === 'overview' ? (
          <div className="space-y-5">
            <div className="rounded-xl border border-[var(--border)] bg-[var(--surface)] p-3.5">
              <h4 className="mb-2.5 mt-0 text-[13px] font-semibold text-[var(--ink)]">
                {t('channels.groupReplyTitle')}
              </h4>
              {binding.can_manage ? (
                <div className="space-y-3">
                  <label className="block space-y-1.5 text-[13px] font-medium text-[var(--ink)]">
                    <span>{t('channels.groupMode')}</span>
                    <select
                      aria-label={t('channels.groupMode')}
                      className="h-9 w-full rounded-lg border border-[var(--border-strong)] bg-[var(--field)] px-3 text-[13px] text-[var(--ink)] outline-none focus:border-[var(--brand)]"
                      value={groupMode}
                      onChange={(event) => setGroupMode(event.target.value as typeof groupMode)}
                    >
                      <option value="mention">{t('channels.groupModeMention')}</option>
                      <option value="ai_decides">{t('channels.groupModeAiDecides')}</option>
                      <option value="all">{t('channels.groupModeAll')}</option>
                    </select>
                    <small className="block text-[12px] font-normal leading-relaxed text-[var(--ink-muted)]">
                      {t('channels.groupModeHint')}
                    </small>
                  </label>
                  {groupMode === 'ai_decides' ? (
                    <label className="block space-y-1.5 text-[13px] font-medium text-[var(--ink)]">
                      <span>{t('channels.groupReplyGuidance')}</span>
                      <input
                        aria-label={t('channels.groupReplyGuidance')}
                        maxLength={500}
                        placeholder={t('channels.groupReplyGuidancePlaceholder')}
                        className="h-9 w-full rounded-lg border border-[var(--border-strong)] bg-[var(--field)] px-3 text-[13px] text-[var(--ink)] outline-none focus:border-[var(--brand)]"
                        value={groupGuidance}
                        onChange={(event) => setGroupGuidance(event.target.value)}
                      />
                    </label>
                  ) : null}
                  {replyModeError ? (
                    <p className="form-error m-0 text-[12.5px]" role="alert">{replyModeError}</p>
                  ) : null}
                  <button
                    className="secondary-button h-8 text-[12.5px]"
                    type="button"
                    disabled={savingReplyMode}
                    onClick={() => void saveReplyMode()}
                  >
                    {t('channels.saveReplyMode')}
                  </button>
                </div>
              ) : (
                <p className="m-0 text-[13px] text-[var(--ink-secondary)]">
                  {t(`channels.groupModeReadOnly.${binding.group_mode}`)}
                </p>
              )}
            </div>

            <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
              {/* Bound Workspaces */}
              <div className="rounded-xl border border-[var(--border)] bg-[var(--surface)] p-3.5">
                <h4 className="mb-2.5 mt-0 flex items-center gap-1.5 text-[13px] font-semibold text-[var(--ink)]">
                  <FolderKanban className="h-3.5 w-3.5 text-[var(--brand-ink)]" aria-hidden="true" />
                  <span>{t('channels.boundWorkspaces')}</span>
                </h4>
                {binding.workspaces.length ? (
                  <ul className="m-0 divide-y divide-[var(--border)] list-none p-0">
                    {binding.workspaces.map((ws) => (
                      <li key={ws.workspace_id} className="flex flex-wrap items-center justify-between gap-2 py-2 text-[13px]">
                        <span className="min-w-0">
                          <span className="font-medium text-[var(--ink)]">{ws.workspace_name}@{ws.workspace_suffix}</span>{' '}
                          <small className="text-[12px] text-[var(--ink-muted)]">
                            ({t(`acl.grantRoles.${ws.role}`)})
                            {ws.is_default ? ` · ${t('channels.defaultWorkspace')}` : ''}
                          </small>
                        </span>
                        {binding.can_manage && !ws.is_default ? (
                          <button
                            className="text-button py-1 text-[12px] text-[var(--brand-ink)]"
                            type="button"
                            onClick={() => void updateChannelBinding(binding.id, { default_workspace_id: ws.workspace_id }).then(onUpdated)}
                          >
                            {t('channels.setDefault')}
                          </button>
                        ) : null}
                      </li>
                    ))}
                  </ul>
                ) : null}
                <p className="field-help mt-2">{t('channels.manageWorkspaceGrantsHint')}</p>
              </div>

              {/* Bound Devices */}
              <div className="rounded-xl border border-[var(--border)] bg-[var(--surface)] p-3.5">
                <h4 className="mb-2.5 mt-0 flex items-center gap-1.5 text-[13px] font-semibold text-[var(--ink)]">
                  <Laptop className="h-3.5 w-3.5 text-[var(--brand-ink)]" aria-hidden="true" />
                  <span>{t('channels.boundDevices')}</span>
                </h4>
                {binding.devices.length ? (
                  <ul className="m-0 divide-y divide-[var(--border)] list-none p-0">
                    {binding.devices.map((dev) => (
                      <li key={dev.device_id} className="flex items-center justify-between gap-2 py-2 text-[13px]">
                        <span className="font-medium text-[var(--ink)]">{dev.device_name}</span>
                        <small className="text-[12px] text-[var(--ink-muted)]">({t(`acl.grantRoles.${dev.role}`)})</small>
                      </li>
                    ))}
                  </ul>
                ) : null}
                <p className="field-help mt-2">{t('channels.manageDeviceGrantsHint')}</p>
              </div>
            </div>

            {/* Members */}
            <div className="rounded-xl border border-[var(--border)] bg-[var(--surface)] p-3.5">
              <h4 className="mb-2.5 mt-0 flex items-center gap-1.5 text-[13px] font-semibold text-[var(--ink)]">
                <Users className="h-3.5 w-3.5 text-[var(--brand-ink)]" aria-hidden="true" />
                <span>{t('channels.members')}</span>
              </h4>
              {binding.members.length ? (
                <ul className="m-0 mb-3 divide-y divide-[var(--border)] list-none p-0">
                  {binding.members.map((member) => (
                    <li key={member.user_id} className="flex flex-wrap items-center justify-between gap-2 py-2 text-[13px]">
                      <span className="text-[var(--ink)]">
                        {member.name} ({member.email}) · <span className="text-[var(--ink-muted)]">{member.source}</span>
                      </span>
                      {binding.can_manage ? (
                        <button
                          className="danger-link py-1 text-[12px]"
                          type="button"
                          onClick={() => void removeChannelMember(binding.id, member.user_id).then(onInvalidate)}
                        >
                          {t('channels.unbind')}
                        </button>
                      ) : null}
                    </li>
                  ))}
                </ul>
              ) : null}
              {binding.can_manage ? (
                <div className="flex flex-wrap gap-2">
                  <input
                    aria-label={t('channels.addMemberUserId')}
                    placeholder={t('channels.addMemberUserId')}
                    className="h-9 w-full min-w-0 flex-1 rounded-lg border border-[var(--border-strong)] bg-[var(--field)] px-3 text-[13px] text-[var(--ink)] outline-none focus:border-[var(--brand)] sm:min-w-[220px]"
                    value={memberUserId}
                    onChange={(e) => setMemberUserId(e.target.value)}
                  />
                  <button className="secondary-button h-9" type="button" onClick={() => void saveMember()}>
                    <UserPlus className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>{t('channels.addMember')}</span>
                  </button>
                </div>
              ) : null}
            </div>
          </div>
        ) : null}

        {tab === 'memory' ? (
          <ChannelMemoryPanel bindingId={binding.id} canManage={binding.can_manage} />
        ) : null}

        {tab === 'dream' ? (
          <ChannelDreamPanel bindingId={binding.id} canManage={binding.can_manage} />
        ) : null}
      </div>
    </div>
  )
}

function ChannelMemoryPanel({ bindingId, canManage }: { bindingId: string; canManage: boolean }): ReactNode {
  const { t } = useTranslation()
  const [paths, setPaths] = useState<string[]>([])
  const [note, setNote] = useState<ChannelMemoryNote | null>(null)
  const [content, setContent] = useState('')
  const [newPath, setNewPath] = useState('')
  const [busy, setBusy] = useState(true)
  const [saved, setSaved] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const req = useRef(0)

  const load = useCallback((path: string) => {
    const id = ++req.current
    return Promise.all([
      listChannelMemory(bindingId),
      readChannelMemory(bindingId, path),
    ]).then(([page, selected]) => {
      if (id !== req.current) return
      setPaths(page.paths)
      setNote(selected)
      setContent(selected.content)
    }).catch((err: unknown) => {
      if (id === req.current) setError(err)
    }).finally(() => {
      if (id === req.current) setBusy(false)
    })
  }, [bindingId])

  const openNote = useCallback((path: string) => {
    setBusy(true)
    setError(null)
    setSaved(false)
    return load(path)
  }, [load])

  useEffect(() => {
    void load('MEMORY.md')
    return () => { req.current += 1 }
  }, [load])

  const handleSave = async (): Promise<void> => {
    if (!note || !canManage) return
    setBusy(true)
    setError(null)
    setSaved(false)
    try {
      const updated = await saveChannelMemory(bindingId, note.path, content, note.version)
      setNote(updated)
      setSaved(true)
      setPaths((current) => [...new Set([...current, updated.path])].sort())
    } catch (err) {
      setError(err)
    } finally {
      setBusy(false)
    }
  }

  const handleDelete = async (): Promise<void> => {
    if (!note?.version || !canManage) return
    setBusy(true)
    setError(null)
    setSaved(false)
    try {
      await deleteChannelMemory(bindingId, note.path, note.version)
      await load('MEMORY.md')
    } catch (err) {
      setError(err)
    } finally {
      setBusy(false)
    }
  }

  const allPaths = [...new Set(['MEMORY.md', ...paths])]

  return (
    <div className="space-y-3">
      {error != null ? (
        <p className="form-error" role="alert">
          {error instanceof ApiError && error.status === 409
            ? t('memory.conflict')
            : error instanceof Error ? error.message : t('memory.failed')}
        </p>
      ) : null}
      {saved ? <p className="form-notice" role="status">{t('memory.saved')}</p> : null}

      <div className="grid grid-cols-1 gap-4 md:grid-cols-[200px_minmax(0,1fr)]">
        <div className="space-y-2">
          <div className="space-y-1">
            {allPaths.map((path) => (
              <button
                key={path}
                type="button"
                disabled={busy}
                onClick={() => void openNote(path)}
                className={cn(
                  'block w-full truncate rounded-lg px-2.5 py-1.5 text-left font-mono text-[12.5px] transition-colors',
                  note?.path === path
                    ? 'bg-[var(--brand-soft)] font-medium text-[var(--brand-ink)]'
                    : 'text-[var(--ink-secondary)] hover:bg-[var(--surface-subtle)]',
                )}
              >
                {path}
              </button>
            ))}
          </div>
          {canManage ? (
            <form
              className="flex gap-1.5 pt-2"
              onSubmit={(e) => {
                e.preventDefault()
                if (newPath.trim()) {
                  void openNote(newPath.trim())
                  setNewPath('')
                }
              }}
            >
              <input
                value={newPath}
                onChange={(e) => setNewPath(e.target.value)}
                placeholder="notes.md"
                className="h-8 min-w-0 flex-1 rounded-lg border border-[var(--border-strong)] bg-[var(--field)] px-2 font-mono text-[12px]"
              />
              <button type="submit" className="secondary-button h-8 px-2 text-[12px]" disabled={busy || !newPath.trim()}>
                {t('memory.open')}
              </button>
            </form>
          ) : null}
        </div>

        <div className="space-y-2.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <code className="text-[13px] font-semibold text-[var(--ink)]">{note?.path ?? 'MEMORY.md'}</code>
            <div className="flex items-center gap-1.5">
              <button type="button" className="secondary-button h-8 px-2.5 text-[12px]" disabled={busy} onClick={() => void openNote(note?.path ?? 'MEMORY.md')}>
                <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{t('memory.reload')}</span>
              </button>
              {canManage ? (
                <>
                  <button type="button" className="danger-button h-8 px-2.5 text-[12px]" disabled={busy || !note?.version} onClick={() => void handleDelete()}>
                    {t('memory.delete')}
                  </button>
                  <button type="button" className="primary-button h-8 px-3 text-[12px]" disabled={busy} onClick={() => void handleSave()}>
                    <Save className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>{t('memory.save')}</span>
                  </button>
                </>
              ) : null}
            </div>
          </div>
          <textarea
            rows={10}
            readOnly={!canManage}
            disabled={busy}
            value={content}
            onChange={(e) => { setContent(e.target.value); setSaved(false) }}
            className="w-full resize-y rounded-xl border border-[var(--border-strong)] bg-[var(--field)] p-3 font-mono text-[12.5px] leading-relaxed text-[var(--ink)] outline-none focus:border-[var(--brand)]"
          />
        </div>
      </div>
    </div>
  )
}

function ChannelDreamPanel({ bindingId, canManage }: { bindingId: string; canManage: boolean }): ReactNode {
  const { i18n, t } = useTranslation()
  const queryClient = useQueryClient()
  const [expandedRunId, setExpandedRunId] = useState<string | null>(null)
  const [detail, setDetail] = useState<ChannelDreamDetail | null>(null)
  const [detailError, setDetailError] = useState<string | null>(null)

  const runs = useQuery({
    queryKey: ['channel-dream', bindingId],
    queryFn: () => listChannelDream(bindingId, 0),
  })

  const restore = useMutation({
    mutationFn: (runId: string) => restoreChannelDream(bindingId, runId),
    onSuccess: (updated) => {
      setDetail(updated)
      void queryClient.invalidateQueries({ queryKey: ['channel-dream', bindingId] })
    },
  })

  const openDetail = async (runId: string): Promise<void> => {
    if (expandedRunId === runId) {
      setExpandedRunId(null)
      setDetail(null)
      return
    }
    setExpandedRunId(runId)
    setDetail(null)
    setDetailError(null)
    try {
      setDetail(await getChannelDream(bindingId, runId))
    } catch (err) {
      setDetailError(err instanceof Error ? err.message : t('common.requestFailed'))
    }
  }

  if (runs.isPending) return <p className="m-0 py-4 text-[13px] text-[var(--ink-muted)]">{t('common.loading')}</p>
  if (runs.isError) return <p className="form-error" role="alert">{t('common.requestFailed')}</p>
  if (!runs.data.items.length) {
    return <p className="m-0 py-4 text-[13px] text-[var(--ink-muted)]">{t('automations.dreamEmpty', { defaultValue: 'No Dream runs yet.' })}</p>
  }

  return (
    <div className="space-y-3">
      {detailError ? <p className="form-error" role="alert">{detailError}</p> : null}
      <ul className="m-0 divide-y divide-[var(--border)] list-none p-0">
        {runs.data.items.map((item) => {
          const isOpen = expandedRunId === item.id
          const changed = detail?.before !== null && detail?.before !== undefined && detail?.after !== null && detail?.after !== undefined && detail.before !== detail.after
          return (
            <li key={item.id} className="space-y-3 py-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-2">
                  <StatusBadge tone={item.status === 'updated' ? 'success' : item.status === 'failed' ? 'danger' : 'neutral'}>
                    {t(`automations.dreamStatus.${item.status}`, { defaultValue: item.status })}
                  </StatusBadge>
                  <span className="text-[13px] font-medium text-[var(--ink)]">
                    {t('automations.dreamMessages', { count: item.message_count })}
                  </span>
                  <small className="text-[12px] text-[var(--ink-muted)]">
                    {new Date(item.finished_at ?? item.started_at).toLocaleString(i18n.language)}
                  </small>
                </div>
                <button type="button" className="secondary-button h-8 px-2.5 text-[12px]" onClick={() => void openDetail(item.id)}>
                  {isOpen ? t('common.close') : t('automations.dreamDetails', { defaultValue: 'Details' })}
                </button>
              </div>
              {isOpen && detail ? (
                <div className="space-y-3 rounded-xl border border-[var(--border)] bg-[var(--sidebar)]/60 p-3.5">
                  {changed ? (
                    <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                      <div>
                        <strong className="mb-1.5 block text-[12px] text-[var(--ink-muted)]">{t('automations.dreamBefore')}</strong>
                        <pre className="m-0 max-h-[260px] overflow-auto rounded-lg border border-[var(--border)] bg-[var(--surface)] p-3 text-[12px] whitespace-pre-wrap">
                          {detail.before ?? '—'}
                        </pre>
                      </div>
                      <div>
                        <strong className="mb-1.5 block text-[12px] text-[var(--ink-muted)]">{t('automations.dreamAfter')}</strong>
                        <pre className="m-0 max-h-[260px] overflow-auto rounded-lg border border-[var(--border)] bg-[var(--surface)] p-3 text-[12px] whitespace-pre-wrap">
                          {detail.after ?? '—'}
                        </pre>
                      </div>
                    </div>
                  ) : null}
                  {detail.restored_at ? (
                    <p className="m-0 text-[12px] text-[var(--ink-muted)]">
                      {t('automations.dreamRestoredAt')} {new Date(detail.restored_at).toLocaleString(i18n.language)}
                    </p>
                  ) : null}
                  {canManage && changed && item.status === 'updated' && !item.restored_at ? (
                    <div className="flex justify-end">
                      <button
                        type="button"
                        className="secondary-button h-8 px-3 text-[12.5px]"
                        disabled={restore.isPending}
                        onClick={() => restore.mutate(item.id)}
                      >
                        <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
                        <span>{t('automations.dreamRestore', { defaultValue: 'Restore' })}</span>
                      </button>
                    </div>
                  ) : null}
                </div>
              ) : null}
            </li>
          )
        })}
      </ul>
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

function stableChannelError(code: string | null | undefined, t: Translator): string {
  const normalized = (code ?? '').toUpperCase()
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
