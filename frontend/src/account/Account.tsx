import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { BarChart3, BookMarked, ExternalLink, FileCode2, LogOut, Trash2 } from 'lucide-react'
import { type FormEvent, type ReactNode, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Link, useNavigate } from 'react-router-dom'

import { apiJson } from '../api/client'
import type { User } from '../api/types'
import {
  loadChannels,
  loadMyIdentities,
  unlinkIdentity,
  type ExternalChannel,
} from '../channels/api'
import { Card, ErrorNotice, PageHeader } from '../components/Page'
import { LanguageSelector } from '../i18n/LanguageSelector'
import { ThemeToggle } from '../theme/ThemeToggle'
import { ApiTokensPanel } from './ApiTokensPanel'
import { SelfAuditPanel } from './SelfAuditPanel'

export function AccountPage({ user }: { user: User }): ReactNode {
  const { t } = useTranslation()
  const client = useQueryClient()
  const navigate = useNavigate()
  const passwordRef = useRef<HTMLInputElement>(null)
  const [confirmDelete, setConfirmDelete] = useState(false)
  const [timezone, setTimezone] = useState(() => userTimezone(user))
  const [detectedTimezone] = useState(detectTimezone)
  const identities = useQuery({
    queryKey: ['my-identities'],
    queryFn: loadMyIdentities,
  })
  const channels = useQuery({
    queryKey: ['channels'],
    queryFn: loadChannels,
  })
  const unlink = useMutation({
    mutationFn: (platform: ExternalChannel) => unlinkIdentity(platform),
    onSuccess: (_void, platform) => {
      client.setQueryData(
        ['my-identities'],
        (current: Awaited<ReturnType<typeof loadMyIdentities>> | undefined) => (
          current?.filter((item) => item.platform !== platform)
        ),
      )
    },
  })
  const update = useMutation({
    mutationFn: (body: Record<string, string>) => apiJson<User>('/api/me', { method: 'PATCH', body: JSON.stringify(body) }),
    onSuccess: (result) => {
      client.setQueryData(['current-user'], result)
      if (passwordRef.current) passwordRef.current.value = ''
    },
  })
  const logout = useMutation({
    mutationFn: () => apiJson('/api/auth/logout', { method: 'POST' }),
    onSuccess: () => {
      client.clear()
      navigate('/login', { replace: true })
    },
  })
  const updateTimezone = useMutation({
    mutationFn: (value: string) => apiJson<User>('/api/me', {
      method: 'PATCH',
      body: JSON.stringify({ timezone: value }),
    }),
    onSuccess: (result) => {
      client.setQueryData(['current-user'], result)
      setTimezone(userTimezone(result))
    },
  })
  const remove = useMutation({
    mutationFn: () => apiJson('/api/me', { method: 'DELETE' }),
    onSuccess: () => {
      client.clear()
      navigate('/register', { replace: true })
    },
  })
  const submit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    const password = String(data.get('password') ?? '')
    update.mutate({
      name: String(data.get('name') ?? ''),
      email: String(data.get('email') ?? ''),
      ...(password ? { password } : {}),
    })
  }

  const linkedPlatforms = new Set(identities.data?.map((item) => item.platform) ?? [])
  const oauthAvailable = (channels.data ?? []).filter(
    (item) => item.configured && item.oauth_configured && !linkedPlatforms.has(item.channel),
  )

  return (
    <div className="page-scroll">
      <PageHeader
        eyebrow={t('account.eyebrow')}
        title={t('account.title')}
        description={t('account.description')}
        actions={(
          <Link className="secondary-button" to="/usage">
            <BarChart3 className="h-3.5 w-3.5 text-[var(--brand-ink)]" aria-hidden="true" />
            <span>{t('account.viewUsage')}</span>
          </Link>
        )}
      />
      <ErrorNotice error={update.error ?? updateTimezone.error ?? unlink.error ?? logout.error ?? remove.error} />
      <div className="settings-stack">
        <Card title={t('account.profile')}>
          <form className="form-grid" onSubmit={submit}>
            <label>{t('auth.name')}<input name="name" defaultValue={user.name} required /></label>
            <label>{t('auth.email')}<input name="email" type="email" defaultValue={user.email} required /></label>
            <label className="full-row">
              {t('account.newPassword')}
              <input
                ref={passwordRef}
                name="password"
                type="password"
                minLength={8}
                autoComplete="new-password"
                placeholder={t('account.passwordPlaceholder')}
              />
            </label>
            <div className="form-actions full-row">
              <button className="primary-button" disabled={update.isPending}>{t('account.saveProfile')}</button>
            </div>
          </form>
        </Card>

        <Card title={t('account.preferences')} description={t('account.preferencesDescription')}>
          <div className="divide-y divide-[var(--border)]">
            <div className="flex flex-wrap items-center justify-between gap-4 py-3.5 first:pt-0 last:pb-0">
              <div className="space-y-0.5">
                <strong className="block text-[13.5px] font-medium text-[var(--ink)]">{t('language.label')}</strong>
                <small className="block text-[12.5px] text-[var(--ink-muted)]">{t('account.languageDescription')}</small>
              </div>
              <LanguageSelector />
            </div>

            <div className="flex flex-wrap items-center justify-between gap-4 py-3.5 first:pt-0 last:pb-0">
              <div className="space-y-0.5">
                <strong className="block text-[13.5px] font-medium text-[var(--ink)]">{t('account.appearance')}</strong>
                <small className="block text-[12.5px] text-[var(--ink-muted)]">{t('account.appearanceDescription')}</small>
              </div>
              <ThemeToggle />
            </div>

            <div className="flex flex-wrap items-center justify-between gap-4 py-3.5 first:pt-0 last:pb-0">
              <div className="space-y-0.5">
                <strong className="block text-[13.5px] font-medium text-[var(--ink)]">{t('account.timezone')}</strong>
                <small className="block text-[12.5px] text-[var(--ink-muted)]">{t('account.timezoneDescription')}</small>
              </div>
              <form
                className="flex flex-wrap items-center justify-end gap-2"
                onSubmit={(event) => {
                  event.preventDefault()
                  updateTimezone.mutate(timezone)
                }}
              >
                <label>
                  <span className="sr-only">{t('account.timezone')}</span>
                  <input
                    aria-label={t('account.timezone')}
                    value={timezone}
                    maxLength={64}
                    required
                    onChange={(event) => setTimezone(event.target.value)}
                    className="h-9 w-[min(240px,100%)] rounded-lg border border-[var(--border-strong)] bg-[var(--field)] px-3 font-mono text-[13px] text-[var(--ink)] outline-none focus:border-[var(--brand)]"
                  />
                </label>
                {detectedTimezone && detectedTimezone !== timezone ? (
                  <button type="button" className="text-button" onClick={() => setTimezone(detectedTimezone)}>
                    {t('account.useDetectedTimezone', { timezone: detectedTimezone })}
                  </button>
                ) : null}
                <button type="submit" className="secondary-button h-9" disabled={updateTimezone.isPending}>
                  {t('account.saveTimezone')}
                </button>
              </form>
            </div>
          </div>
        </Card>

        <Card title={t('account.linkedIdentities')} description={t('account.linkedIdentitiesDescription')}>
          <div className="space-y-4">
            {identities.isSuccess && identities.data.length === 0 ? (
              <p className="field-help">{t('account.noLinkedIdentities')}</p>
            ) : null}
            {identities.data && identities.data.length > 0 ? (
              <ul className="m-0 divide-y divide-[var(--border)] list-none p-0">
                {identities.data.map((identity) => (
                  <li key={identity.platform} className="flex flex-wrap items-center justify-between gap-3 py-3 first:pt-0 last:pb-0">
                    <div className="flex items-center gap-2.5 text-[13.5px]">
                      <strong className="font-semibold text-[var(--ink)]">{t(`channels.platform.${identity.platform}`)}</strong>
                      <code className="rounded-md bg-[var(--sidebar)] px-2 py-0.5 text-[12.5px] text-[var(--ink-secondary)]">
                        {identity.platform_username ?? identity.platform_user_id}
                      </code>
                    </div>
                    <button
                      className="secondary-button h-8 px-3 text-[12.5px]"
                      type="button"
                      disabled={unlink.isPending}
                      onClick={() => unlink.mutate(identity.platform)}
                    >
                      {t('account.unlinkIdentity', { platform: t(`channels.platform.${identity.platform}`) })}
                    </button>
                  </li>
                ))}
              </ul>
            ) : null}
            {oauthAvailable.length > 0 ? (
              <div className="form-actions">
                {oauthAvailable.map((item) => (
                  <a
                    key={item.channel}
                    className="secondary-button"
                    href={`/api/channels/${item.channel}/oauth/start?redirect_path=%2Faccount`}
                  >
                    <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>{t('account.connectIdentity', { platform: t(`channels.platform.${item.channel}`) })}</span>
                  </a>
                ))}
              </div>
            ) : null}
          </div>
        </Card>

        <Card title={t('account.apiTokens')} description={t('account.apiTokensDescription')}>
          <ApiTokensPanel user={user} />
        </Card>

        <Card title={t('account.selfAudit')} description={t('account.selfAuditDescription')}>
          <SelfAuditPanel />
        </Card>

        <Card title={t('account.agentFiles')} description={t('account.agentFilesDescription')}>
          <div className="flex flex-wrap gap-2.5">
            <Link className="secondary-button" to="/workspace?path=SOUL.md">
              <FileCode2 className="h-3.5 w-3.5 text-[var(--brand-ink)]" aria-hidden="true" />
              <span>{t('account.editSoul')}</span>
            </Link>
            <Link className="secondary-button" to="/memory">
              <BookMarked className="h-3.5 w-3.5 text-[var(--brand-ink)]" aria-hidden="true" />
              <span>{t('account.editMemory')}</span>
            </Link>
          </div>
        </Card>

        <Card title={t('account.session')}>
          <button className="secondary-button" onClick={() => logout.mutate()} disabled={logout.isPending}>
            <LogOut className="h-3.5 w-3.5" aria-hidden="true" />
            <span>{t('account.logout')}</span>
          </button>
        </Card>

        <Card title={t('account.deleteTitle')} description={t('account.deleteDescription')} tone="danger">
          {confirmDelete ? (
            <div className="danger-actions">
              <span className="text-[13.5px] font-medium text-[var(--danger)]">{t('account.irreversible')}</span>
              <button className="danger-button" onClick={() => remove.mutate()} disabled={remove.isPending}>
                {t('account.confirmDelete')}
              </button>
            </div>
          ) : (
            <button className="danger-button" onClick={() => setConfirmDelete(true)}>
              <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{t('account.deleteMine')}</span>
            </button>
          )}
        </Card>
      </div>
    </div>
  )
}

function detectTimezone(): string | null {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || null
  } catch {
    return null
  }
}

function userTimezone(user: User): string {
  return user.timezone
}
