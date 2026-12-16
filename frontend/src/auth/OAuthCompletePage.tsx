import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AlertCircle, ArrowRight, CheckCircle2, Link2, Loader2 } from 'lucide-react'
import { type FormEvent, type ReactNode, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Link, useLocation, useNavigate, useSearchParams } from 'react-router-dom'

import { ApiError, apiJson } from '../api/client'
import type { User } from '../api/types'
import {
  type PendingOAuthAuthResponse,
  completePendingOAuthLink,
  completePendingOAuthRegister,
  inspectPendingOAuth,
} from '../channels/api'
import { ErrorNotice } from '../components/Page'
import { LanguageSelector } from '../i18n/LanguageSelector'
import { ThemeToggle } from '../theme/ThemeToggle'
import { Brand } from '../ui/BrandMark'

function safeRedirect(target: string | null | undefined): string {
  if (!target || !target.startsWith('/') || target.startsWith('//')) return '/chat'
  return target
}

export function OAuthCompletePage(): ReactNode {
  const { t } = useTranslation()
  const [searchParams] = useSearchParams()
  const location = useLocation()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const token = searchParams.get('token')?.trim() ?? ''
  const [adminNotice, setAdminNotice] = useState<string | null>(null)
  const [passwordError, setPasswordError] = useState<string | null>(null)
  const [completedResult, setCompletedResult] = useState<PendingOAuthAuthResponse | null>(null)

  const inspection = useQuery({
    queryKey: ['oauth-pending-inspect', token],
    queryFn: () => inspectPendingOAuth(token),
    enabled: Boolean(token),
    retry: false,
  })
  const currentUser = useQuery({
    queryKey: ['current-user'],
    queryFn: () => apiJson<User>('/api/me'),
    retry: false,
  })

  const finishAuthAndRedirect = (result: PendingOAuthAuthResponse): void => {
    queryClient.clear()
    queryClient.setQueryData(['current-user'], result.user)
    navigate(safeRedirect(result.redirect_path), { replace: true })
  }

  const linkMutation = useMutation({
    mutationFn: () => completePendingOAuthLink(token),
    onSuccess: (result) => {
      void queryClient.invalidateQueries({ queryKey: ['my-identities'] })
      navigate(safeRedirect(result.redirect_path), { replace: true })
    },
  })

  const registerMutation = useMutation({
    mutationFn: (body: {
      name: string
      email: string
      password?: string
      admin_token?: string
    }) => completePendingOAuthRegister({ token, ...body }),
    onSuccess: (result, variables) => {
      if (variables.admin_token && !result.user.is_admin) {
        setCompletedResult(result)
        setAdminNotice(t('auth.adminMismatch'))
        return
      }
      finishAuthAndRedirect(result)
    },
  })

  const submitRegister = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    setAdminNotice(null)
    setPasswordError(null)
    const data = new FormData(event.currentTarget)
    const name = String(data.get('name') ?? '').trim()
    const email = String(data.get('email') ?? '').trim()
    const rawPassword = String(data.get('password') ?? '')
    const adminToken = String(data.get('admin_token') ?? '').trim()
    if (rawPassword && rawPassword.length < 8) {
      setPasswordError(
        t('auth.optionalPasswordHelp', {
          platform: inspection.data
            ? t(`channels.platform.${inspection.data.platform}`)
            : 'OAuth',
        }),
      )
      return
    }
    registerMutation.mutate({
      name,
      email,
      ...(rawPassword ? { password: rawPassword } : {}),
      ...(adminToken ? { admin_token: adminToken } : {}),
    })
  }

  const platformLabel = inspection.data
    ? t(`channels.platform.${inspection.data.platform}`)
    : null

  return (
    <main className="relative flex min-h-screen flex-col items-center justify-center bg-[var(--canvas)] px-5 py-16 text-[var(--ink)]">
      <div className="fixed right-5 top-5 z-20 flex items-center gap-2">
        <LanguageSelector />
        <ThemeToggle compact />
      </div>

      <div className="mb-8">
        <Brand />
      </div>

      <section className="w-full max-w-[460px] rounded-2xl border border-[var(--border)] bg-[var(--surface)] p-7 shadow-[var(--shadow-md)]">
        <div className="mb-5 flex items-center gap-2.5">
          <span className="inline-flex h-9 w-9 items-center justify-center rounded-xl bg-[var(--brand-soft)] text-[var(--brand-ink)]">
            <Link2 className="h-4.5 w-4.5" aria-hidden="true" />
          </span>
          <div>
            <span className="block text-[11px] font-semibold tracking-[0.08em] text-[var(--brand-ink)] uppercase">
              OPENOCTOPUS · OAUTH
            </span>
            <h2 className="m-0 text-[20px] font-semibold tracking-[-0.02em] text-[var(--ink)]">
              {platformLabel
                ? t('auth.oauthCompleteTitle', { platform: platformLabel })
                : t('auth.oauthCompleteTitleFallback')}
            </h2>
          </div>
        </div>

        {!token ? (
          <div className="space-y-4">
            <p className="form-error" role="alert">{t('auth.oauthInvalidOrExpired')}</p>
            <Link className="secondary-button h-10 w-full justify-center" to="/login">
              {t('auth.backToLogin')}
            </Link>
          </div>
        ) : null}

        {token && inspection.isPending ? (
          <p className="flex items-center gap-2 py-6 text-[13.5px] text-[var(--ink-secondary)]">
            <Loader2 className="h-4 w-4 animate-spin text-[var(--brand-ink)]" aria-hidden="true" />
            {t('auth.connecting')}
          </p>
        ) : null}

        {token && inspection.isError ? (
          <div className="space-y-4">
            <p className="form-error" role="alert">{t('auth.oauthInvalidOrExpired')}</p>
            <Link className="secondary-button h-10 w-full justify-center" to="/login">
              {t('auth.backToLogin')}
            </Link>
          </div>
        ) : null}

        {token && inspection.isSuccess ? (
          <div className="space-y-5">
            <div className="flex items-center gap-2 rounded-xl border border-[var(--border)] bg-[var(--sidebar)] px-4 py-3 text-[13.5px] text-[var(--ink)]">
              <CheckCircle2 className="h-4 w-4 shrink-0 text-[var(--brand-ink)]" aria-hidden="true" />
              <span>
                {t('auth.oauthVerifiedIdentity', {
                  platform: platformLabel ?? inspection.data.platform,
                  username: inspection.data.platform_username ?? inspection.data.suggested_name,
                })}
              </span>
            </div>

            {inspection.data.already_linked ? (
              <div className="space-y-4">
                <p className="m-0 text-[13.5px] leading-relaxed text-[var(--ink-secondary)]">
                  {t('auth.oauthAlreadyLinked', { platform: platformLabel ?? inspection.data.platform })}
                </p>
                <Link className="primary-button h-10 w-full justify-center" to="/login">
                  {t('auth.backToLogin')}
                </Link>
              </div>
            ) : currentUser.isSuccess ? (
              <div className="space-y-4">
                <ErrorNotice error={linkMutation.error} />
                <p className="m-0 text-[13.5px] leading-relaxed text-[var(--ink-secondary)]">
                  {t('auth.oauthLinkToCurrentAccount', {
                    platform: platformLabel ?? inspection.data.platform,
                    username: inspection.data.platform_username ?? inspection.data.suggested_name,
                    email: currentUser.data.email,
                  })}
                </p>
                <button
                  type="button"
                  className="primary-button h-10 w-full justify-center"
                  disabled={linkMutation.isPending}
                  onClick={() => linkMutation.mutate()}
                >
                  <span>{t('account.linkConfirmButton')}</span>
                  {!linkMutation.isPending ? <ArrowRight className="h-4 w-4" aria-hidden="true" /> : null}
                </button>
              </div>
            ) : (currentUser.error instanceof ApiError && currentUser.error.status === 401) ? (
              <div className="space-y-5">
                {inspection.data.email_exists && inspection.data.suggested_email ? (
                  <div
                    className="space-y-3 rounded-xl border border-[var(--brand-border)] bg-[var(--brand-soft)] p-3.5 text-[13px] text-[var(--brand-ink)]"
                    role="status"
                  >
                    <p className="m-0 flex items-start gap-2 leading-relaxed">
                      <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
                      <span>
                        {t('auth.oauthEmailExistsNotice', {
                          email: inspection.data.suggested_email,
                          platform: platformLabel ?? inspection.data.platform,
                        })}
                      </span>
                    </p>
                    <Link
                      className="primary-button h-10 w-full justify-center"
                      to="/login"
                      state={{ from: `${location.pathname}${location.search}` }}
                    >
                      {t('auth.oauthSignInAndLink')}
                    </Link>
                  </div>
                ) : (
                  <Link
                    className="secondary-button h-10 w-full justify-center"
                    to="/login"
                    state={{ from: `${location.pathname}${location.search}` }}
                  >
                    {t('account.linkSignInInstead')}
                  </Link>
                )}

                <div className="border-t border-[var(--border)] pt-5">
                  <h3 className="mb-3.5 mt-0 text-[14.5px] font-semibold text-[var(--ink)]">
                    {t('auth.oauthCreateAndLinkTitle')}
                  </h3>
                  <form className="space-y-4" onSubmit={submitRegister}>
                    <label className="block space-y-1.5 text-[13px] font-medium text-[var(--ink)]">
                      <span>{t('auth.name')}</span>
                      <input
                        name="name"
                        defaultValue={inspection.data.suggested_name}
                        autoComplete="name"
                        required
                        className="h-10 w-full rounded-xl border border-[var(--border-strong)] bg-[var(--field)] px-3.5 text-[16px] font-normal text-[var(--ink)] outline-none transition focus:border-[var(--brand)] focus:ring-3 focus:ring-[var(--brand-soft)] sm:text-[14px]"
                      />
                    </label>

                    <label className="block space-y-1.5 text-[13px] font-medium text-[var(--ink)]">
                      <span>{t('auth.email')}</span>
                      <input
                        name="email"
                        type="email"
                        defaultValue={inspection.data.email_exists ? '' : (inspection.data.suggested_email ?? '')}
                        placeholder={inspection.data.suggested_email ?? ''}
                        autoComplete="email"
                        required
                        className="h-10 w-full rounded-xl border border-[var(--border-strong)] bg-[var(--field)] px-3.5 text-[16px] font-normal text-[var(--ink)] outline-none transition focus:border-[var(--brand)] focus:ring-3 focus:ring-[var(--brand-soft)] sm:text-[14px]"
                      />
                    </label>

                    <label className="block space-y-1.5 text-[13px] font-medium text-[var(--ink)]">
                      <span>{t('auth.optionalPassword')}</span>
                      <input
                        name="password"
                        type="password"
                        autoComplete="new-password"
                        className="h-10 w-full rounded-xl border border-[var(--border-strong)] bg-[var(--field)] px-3.5 text-[16px] font-normal text-[var(--ink)] outline-none transition focus:border-[var(--brand)] focus:ring-3 focus:ring-[var(--brand-soft)] sm:text-[14px]"
                      />
                      <small className="block text-[12px] font-normal leading-relaxed text-[var(--ink-muted)]">
                        {t('auth.optionalPasswordHelp', {
                          platform: platformLabel ?? inspection.data.platform,
                        })}
                      </small>
                    </label>

                    <label className="block space-y-1.5 text-[13px] font-medium text-[var(--ink)]">
                      <span>{t('auth.adminToken')}</span>
                      <input
                        aria-label={t('auth.adminToken')}
                        name="admin_token"
                        type="password"
                        autoComplete="off"
                        className="h-10 w-full rounded-xl border border-[var(--border-strong)] bg-[var(--field)] px-3.5 text-[16px] font-normal text-[var(--ink)] outline-none transition focus:border-[var(--brand)] focus:ring-3 focus:ring-[var(--brand-soft)] sm:text-[14px]"
                      />
                      <small className="block text-[12px] font-normal leading-relaxed text-[var(--ink-muted)]">
                        {t('auth.adminTokenHelp')}
                      </small>
                    </label>

                    {passwordError ? <p className="form-error" role="alert">{passwordError}</p> : null}
                    <ErrorNotice error={registerMutation.error} />

                    {adminNotice ? (
                      <div
                        className="space-y-3 rounded-xl border border-[var(--brand-border)] bg-[var(--brand-soft)] p-3.5 text-[13px] text-[var(--brand-ink)]"
                        role="status"
                      >
                        <p className="m-0 leading-relaxed">{adminNotice}</p>
                        <button
                          type="button"
                          className="secondary-button"
                          onClick={() => completedResult && finishAuthAndRedirect(completedResult)}
                        >
                          {t('auth.continueAsMember')}
                        </button>
                      </div>
                    ) : null}

                    <button
                      type="submit"
                      className="primary-button h-10 w-full justify-center rounded-xl text-[14px]"
                      disabled={registerMutation.isPending || Boolean(adminNotice)}
                    >
                      <span>{registerMutation.isPending ? t('auth.submitting') : t('auth.oauthCreateAndLinkButton')}</span>
                      {!registerMutation.isPending ? <ArrowRight className="h-4 w-4" aria-hidden="true" /> : null}
                    </button>
                  </form>
                </div>
              </div>
            ) : null}
          </div>
        ) : null}
      </section>
    </main>
  )
}
