import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { type FormEvent, type ReactNode, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Link, useLocation, useNavigate, useSearchParams } from 'react-router-dom'

import { ApiError, apiJson } from '../api/client'
import type { User } from '../api/types'
import {
  consumeClaimToken,
  inspectClaimToken,
  registerWithClaimToken,
} from '../channels/api'
import { Brand } from '../auth/auth'
import { ErrorNotice } from '../components/Page'
import { LanguageSelector } from '../i18n/LanguageSelector'
import { ThemeToggle } from '../theme/ThemeToggle'

export function LinkPage(): ReactNode {
  const { t } = useTranslation()
  const [searchParams] = useSearchParams()
  const location = useLocation()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const token = searchParams.get('token')?.trim() ?? ''
  const [linked, setLinked] = useState(false)

  const inspection = useQuery({
    queryKey: ['claim-inspect', token],
    queryFn: () => inspectClaimToken(token),
    enabled: Boolean(token),
    retry: false,
  })
  const currentUser = useQuery({
    queryKey: ['current-user'],
    queryFn: () => apiJson<User>('/api/me'),
    retry: false,
  })

  const consume = useMutation({
    mutationFn: () => consumeClaimToken(token),
    onSuccess: () => {
      setLinked(true)
      void queryClient.invalidateQueries({ queryKey: ['my-identities'] })
    },
  })

  const register = useMutation({
    mutationFn: (body: { name: string; email: string; password: string }) => registerWithClaimToken({
      token,
      ...body,
    }),
    onSuccess: (result) => {
      queryClient.clear()
      queryClient.setQueryData(['current-user'], result.user)
      setLinked(true)
      navigate('/account', { replace: true })
    },
  })

  const submitRegister = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    register.mutate({
      name: String(data.get('name') ?? ''),
      email: String(data.get('email') ?? ''),
      password: String(data.get('password') ?? ''),
    })
  }

  return (
    <main className="auth-page">
      <div className="auth-theme"><LanguageSelector /><ThemeToggle compact /></div>
      <section className="auth-brand">
        <Brand />
      </section>
      <section className="auth-panel">
        <div className="auth-card">
          <span className="auth-kicker">OPENOCTOPUS · @OvO</span>
          <h2>{t('account.linkPageTitle')}</h2>
          {!token ? <p className="form-error" role="alert">{t('account.linkMissingToken')}</p> : null}
          {token && inspection.isPending ? <p className="page-status">{t('auth.connecting')}</p> : null}
          {token && inspection.isError ? (
            <p className="form-error" role="alert">{t('account.linkInvalidOrExpired')}</p>
          ) : null}
          <ErrorNotice error={consume.error ?? register.error} />
          {linked ? (
            <div className="settings-stack">
              <p className="form-notice" role="status">{t('account.linkSuccess')}</p>
              <Link className="primary-button" to="/account">{t('account.title')}</Link>
            </div>
          ) : null}
          {token && inspection.isSuccess && !linked ? (
            <div className="settings-stack">
              <p>
                {t('account.linkReadyForUser', {
                  platform: t(`channels.platform.${inspection.data.platform}`),
                  username: inspection.data.platform_username ?? t('account.linkUsernameFallback'),
                })}
              </p>
              {currentUser.isSuccess ? (
                <button
                  className="primary-button"
                  type="button"
                  disabled={consume.isPending}
                  onClick={() => consume.mutate()}
                >
                  {t('account.linkConfirmButton')}
                </button>
              ) : (currentUser.error instanceof ApiError && currentUser.error.status === 401) ? (
                <>
                  <Link
                    className="secondary-button"
                    to="/login"
                    state={{ from: `${location.pathname}${location.search}` }}
                  >
                    {t('account.linkSignInInstead')}
                  </Link>
                  <form className="form-grid" onSubmit={submitRegister}>
                    <h3>{t('account.linkRegisterAndLink')}</h3>
                    <label>{t('auth.name')}<input name="name" required /></label>
                    <label>{t('auth.email')}<input name="email" type="email" required /></label>
                    <label className="full-row">
                      {t('auth.password')}
                      <input name="password" type="password" minLength={8} required />
                    </label>
                    <div className="form-actions full-row">
                      <button className="primary-button" type="submit" disabled={register.isPending}>
                        {t('account.linkRegisterAndLink')}
                      </button>
                    </div>
                  </form>
                </>
              ) : null}
            </div>
          ) : null}
        </div>
      </section>
    </main>
  )
}
