import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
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
      <PageHeader eyebrow={t('account.eyebrow')} title={t('account.title')} description={t('account.description')} />
      <ErrorNotice error={update.error ?? updateTimezone.error ?? unlink.error ?? logout.error ?? remove.error} />
      <div className="settings-stack">
        <Card title={t('account.profile')}>
          <form className="form-grid" onSubmit={submit}>
            <label>{t('auth.name')}<input name="name" defaultValue={user.name} required /></label>
            <label>{t('auth.email')}<input name="email" type="email" defaultValue={user.email} required /></label>
            <label className="full-row">{t('account.newPassword')}<input ref={passwordRef} name="password" type="password" minLength={8} autoComplete="new-password" placeholder={t('account.passwordPlaceholder')} /></label>
            <div className="form-actions full-row"><button className="primary-button" disabled={update.isPending}>{t('account.saveProfile')}</button></div>
          </form>
        </Card>
        <Card title={t('account.preferences')} description={t('account.preferencesDescription')}>
          <div className="account-preferences">
            <div className="preference-setting">
              <div className="preference-setting-copy">
                <strong>{t('language.label')}</strong>
                <small>{t('account.languageDescription')}</small>
              </div>
              <LanguageSelector />
            </div>
            <div className="preference-setting">
              <div className="preference-setting-copy">
                <strong>{t('account.appearance')}</strong>
                <small>{t('account.appearanceDescription')}</small>
              </div>
              <ThemeToggle />
            </div>
            <div className="preference-setting preference-timezone">
              <div className="preference-setting-copy">
                <strong>{t('account.timezone')}</strong>
                <small>{t('account.timezoneDescription')}</small>
              </div>
              <form onSubmit={(event) => {
                event.preventDefault()
                updateTimezone.mutate(timezone)
              }}>
                <label>
                  <span className="sr-only">{t('account.timezone')}</span>
                  <input
                    aria-label={t('account.timezone')}
                    value={timezone}
                    maxLength={64}
                    required
                    onChange={(event) => setTimezone(event.target.value)}
                  />
                </label>
                {detectedTimezone && detectedTimezone !== timezone ? (
                  <button type="button" className="text-button" onClick={() => setTimezone(detectedTimezone)}>
                    {t('account.useDetectedTimezone', { timezone: detectedTimezone })}
                  </button>
                ) : null}
                <button type="submit" className="secondary-button" disabled={updateTimezone.isPending}>
                  {t('account.saveTimezone')}
                </button>
              </form>
            </div>
          </div>
        </Card>
        <Card title={t('account.linkedIdentities')} description={t('account.linkedIdentitiesDescription')}>
          {identities.isSuccess && identities.data.length === 0 ? (
            <p className="field-help">{t('account.noLinkedIdentities')}</p>
          ) : null}
          {identities.data && identities.data.length > 0 ? (
            <ul className="linked-identities-list">
              {identities.data.map((identity) => (
                <li key={identity.platform} className="preference-setting">
                  <div>
                    <strong>{t(`channels.platform.${identity.platform}`)}</strong>{' '}
                    <code>{identity.platform_username ?? identity.platform_user_id}</code>
                  </div>
                  <button
                    className="secondary-button"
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
                  {t('account.connectIdentity', { platform: t(`channels.platform.${item.channel}`) })}
                </a>
              ))}
            </div>
          ) : null}
        </Card>
        <Card title={t('account.agentFiles')} description={t('account.agentFilesDescription')}>
          <div className="form-actions">
            <Link className="secondary-button" to="/workspace?path=SOUL.md">{t('account.editSoul')}</Link>
            <Link className="secondary-button" to="/memory">{t('account.editMemory')}</Link>
          </div>
        </Card>
        <Card title={t('account.session')}><button className="secondary-button" onClick={() => logout.mutate()} disabled={logout.isPending}>{t('account.logout')}</button></Card>
        <Card title={t('account.deleteTitle')} description={t('account.deleteDescription')} tone="danger">
          {confirmDelete ? <div className="danger-actions"><span>{t('account.irreversible')}</span><button className="danger-button" onClick={() => remove.mutate()} disabled={remove.isPending}>{t('account.confirmDelete')}</button></div> : <button className="danger-button" onClick={() => setConfirmDelete(true)}>{t('account.deleteMine')}</button>}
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
