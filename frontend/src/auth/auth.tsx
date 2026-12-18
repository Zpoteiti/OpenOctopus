import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ArrowRight, FolderKanban, Laptop, Link2, Loader2 } from 'lucide-react'
import { type FormEvent, type ReactNode, useEffect, useRef, useState } from 'react'
import { Link, Navigate, Outlet, useLocation, useNavigate } from 'react-router-dom'
import { useTranslation } from 'react-i18next'

import { ApiError, apiJson } from '../api/client'
import type { AuthResponse, LoginRequest, RegisterRequest, User } from '../api/types'
import { type ExternalChannel, getOAuthProviders } from '../channels/api'
import { ErrorNotice } from '../components/Page'
import { LanguageSelector } from '../i18n/LanguageSelector'
import { ThemeToggle } from '../theme/ThemeToggle'
import { Brand } from '../ui/BrandMark'
import { AuthenticatedUserContext, useAuthenticatedUser } from './context'

export { Brand }

const CURRENT_USER_KEY = ['current-user'] as const

function currentUserQuery() {
  return {
    queryKey: CURRENT_USER_KEY,
    queryFn: () => apiJson<User>('/api/me'),
    retry: false,
    staleTime: 30_000,
  }
}

export function RequireAuth(): ReactNode {
  const { t } = useTranslation()
  const location = useLocation()
  const query = useQuery(currentUserQuery())

  if (query.isPending) return <FullPageStatus label={t('auth.connecting')} loading />
  if (query.error instanceof ApiError && query.error.status === 401) {
    return <Navigate to="/login" replace state={{ from: location.pathname }} />
  }
  if (query.isError) {
    return (
      <FullPageStatus
        label={t('auth.unavailable')}
        action={
          <button
            type="button"
            className="secondary-button"
            onClick={() => void query.refetch()}
          >
            {t('common.retry')}
          </button>
        }
      />
    )
  }
  return (
    <AuthenticatedUserContext.Provider value={query.data}>
      <Outlet key={query.data.id} />
    </AuthenticatedUserContext.Provider>
  )
}

export function RequireAdmin(): ReactNode {
  const user = useAuthenticatedUser()
  return user.is_admin ? <Outlet /> : <Navigate to="/chat" replace />
}

export function AuthPage({ mode }: { mode: 'login' | 'register' }): ReactNode {
  const { t } = useTranslation()
  const navigate = useNavigate()
  const location = useLocation()
  const queryClient = useQueryClient()
  const currentUser = useQuery(currentUserQuery())
  const oauthProviders = useQuery({
    queryKey: ['oauth-providers'],
    queryFn: getOAuthProviders,
    retry: false,
    staleTime: 60_000,
  })
  const [adminNotice, setAdminNotice] = useState<string | null>(null)
  const [verificationSent, setVerificationSent] = useState(false)
  const [verificationEmail, setVerificationEmail] = useState<string | null>(null)
  const authFormRef = useRef<HTMLFormElement>(null)
  const isRegister = mode === 'register'
  const requestedFrom = (location.state as { from?: string } | null)?.from
  const safeRequestedFrom =
    requestedFrom && requestedFrom.startsWith('/') && !requestedFrom.startsWith('//')
      ? requestedFrom
      : '/chat'
  const oauthRedirectPath =
    safeRequestedFrom.startsWith('/login') || safeRequestedFrom.startsWith('/register')
      ? '/chat'
      : safeRequestedFrom

  const finishAuthentication = (result: AuthResponse): void => {
    queryClient.clear()
    queryClient.setQueryData(CURRENT_USER_KEY, result.user)
    navigate(safeRequestedFrom, { replace: true })
  }

  const auth = useMutation({
    mutationFn: async (body: LoginRequest | RegisterRequest) => {
      const endpoint = isRegister ? '/api/auth/register' : '/api/auth/login'
      return apiJson<AuthResponse>(endpoint, { method: 'POST', body: JSON.stringify(body) })
    },
    onSuccess: (result, variables) => {
      if (result.jwt === '') {
        setVerificationEmail('email' in variables ? variables.email : null)
        setVerificationSent(true)
        return
      }
      if (isRegister && 'admin_token' in variables && variables.admin_token && !result.user.is_admin) {
        setAdminNotice(t('auth.adminMismatch'))
        return
      }
      finishAuthentication(result)
    },
  })

  if (currentUser.isSuccess) return <Navigate to={safeRequestedFrom} replace />

  const enabledOAuthPlatforms: ExternalChannel[] = (['discord', 'slack'] as const).filter(
    (platform) => Boolean(oauthProviders.data?.[platform]),
  )

  const submit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    setAdminNotice(null)
    const data = new FormData(event.currentTarget)
    const email = String(data.get('email') ?? '')
    const password = String(data.get('password') ?? '')
    if (isRegister) {
      const adminToken = String(data.get('admin_token') ?? '').trim()
      auth.mutate({
        email,
        password,
        name: String(data.get('name') ?? ''),
        ...(adminToken ? { admin_token: adminToken } : {}),
      })
    } else {
      auth.mutate({ email, password })
    }
  }

  return (
    <main className="relative grid min-h-dvh grid-cols-1 bg-[var(--canvas)] text-[var(--ink)] lg:grid-cols-[1.06fr_0.94fr]">
      <div className="fixed right-4 top-[calc(1rem+env(safe-area-inset-top,0px))] z-20 flex items-center gap-2 sm:right-5 sm:top-5">
        <LanguageSelector />
        <ThemeToggle compact />
      </div>

      {/* Left editorial showcase panel */}
      <section
        aria-label={t('auth.introLabel')}
        className="relative hidden flex-col justify-between overflow-hidden border-r border-[var(--border)] bg-[var(--sidebar)] p-10 lg:flex xl:p-14"
      >
        {/* Subtle atmospheric mineral teal glow */}
        <div
          aria-hidden="true"
          className="pointer-events-none absolute -bottom-32 -left-24 h-[420px] w-[420px] rounded-full opacity-60 blur-3xl"
          style={{ background: 'radial-gradient(circle, var(--brand-soft) 0%, transparent 70%)' }}
        />

        <div className="relative z-10">
          <Brand />
        </div>

        <div className="relative z-10 my-auto max-w-[520px] py-12">
          <span className="inline-flex items-center gap-2 rounded-full border border-[var(--brand-border)] bg-[var(--brand-soft)] px-3 py-1 text-[12px] font-medium text-[var(--brand-ink)]">
            {t('auth.eyebrow')}
          </span>
          <h1 className="mt-5 text-[38px] font-semibold leading-[1.12] tracking-[-0.035em] text-[var(--ink)] xl:text-[46px]">
            {t('auth.hero')}
          </h1>
          <p className="mt-4 text-[15.5px] leading-[1.7] text-[var(--ink-secondary)]">
            {t('auth.heroDescription')}
          </p>

          <div className="mt-9 grid grid-cols-3 gap-3 border-t border-[var(--border)] pt-7">
            <div className="rounded-xl border border-[var(--border)] bg-[var(--surface)]/75 p-3.5 backdrop-blur-sm">
              <Laptop className="h-4 w-4 text-[var(--brand-ink)]" strokeWidth={1.7} aria-hidden="true" />
              <div className="mt-2.5 text-[12.5px] font-medium text-[var(--ink)]">{t('nav.devices')}</div>
            </div>
            <div className="rounded-xl border border-[var(--border)] bg-[var(--surface)]/75 p-3.5 backdrop-blur-sm">
              <FolderKanban className="h-4 w-4 text-[var(--brand-ink)]" strokeWidth={1.7} aria-hidden="true" />
              <div className="mt-2.5 text-[12.5px] font-medium text-[var(--ink)]">{t('nav.workspace')}</div>
            </div>
            <div className="rounded-xl border border-[var(--border)] bg-[var(--surface)]/75 p-3.5 backdrop-blur-sm">
              <Link2 className="h-4 w-4 text-[var(--brand-ink)]" strokeWidth={1.7} aria-hidden="true" />
              <div className="mt-2.5 text-[12.5px] font-medium text-[var(--ink)]">{t('connections.title')}</div>
            </div>
          </div>
        </div>

        <p className="relative z-10 m-0 text-[12px] text-[var(--ink-muted)]">
          OpenOctopus Workspace
        </p>
      </section>

      {/* Right auth form panel */}
      <section className="flex flex-col items-center justify-center px-5 pb-12 pt-18 sm:px-12 sm:py-16">
        <div className="w-full max-w-[392px]">
          <div className="mb-8 lg:hidden">
            <Brand />
          </div>

          <span className="text-[11.5px] font-semibold tracking-[0.1em] text-[var(--brand-ink)] uppercase">
            OPENOCTOPUS
          </span>
          <h2 className="mt-2 text-[28px] font-semibold leading-tight tracking-[-0.03em] text-[var(--ink)]">
            {isRegister ? t('auth.createAccount') : t('auth.welcomeBack')}
          </h2>
          <p className="mb-7 mt-1.5 text-[14px] leading-relaxed text-[var(--ink-secondary)]">
            {isRegister ? t('auth.registerSubtitle') : t('auth.loginSubtitle')}
          </p>

          <form onSubmit={submit} ref={authFormRef} className="space-y-4">
            {isRegister ? (
              <label className="block space-y-1.5 text-[13px] font-medium text-[var(--ink)]">
                <span>{t('auth.name')}</span>
                <input
                  name="name"
                  autoComplete="name"
                  required
                  className="h-10 w-full rounded-xl border border-[var(--border-strong)] bg-[var(--field)] px-3.5 text-[16px] font-normal text-[var(--ink)] outline-none transition focus:border-[var(--brand)] focus:ring-3 focus:ring-[var(--brand-soft)] sm:text-[14px]"
                />
              </label>
            ) : null}

            <label className="block space-y-1.5 text-[13px] font-medium text-[var(--ink)]">
              <span>{t('auth.email')}</span>
              <input
                name="email"
                type="email"
                autoComplete="email"
                required
                className="h-10 w-full rounded-xl border border-[var(--border-strong)] bg-[var(--field)] px-3.5 text-[16px] font-normal text-[var(--ink)] outline-none transition focus:border-[var(--brand)] focus:ring-3 focus:ring-[var(--brand-soft)] sm:text-[14px]"
              />
            </label>

            <label className="block space-y-1.5 text-[13px] font-medium text-[var(--ink)]">
              <span>{t('auth.password')}</span>
              <input
                name="password"
                type="password"
                minLength={isRegister ? 8 : undefined}
                autoComplete={isRegister ? 'new-password' : 'current-password'}
                required
                className="h-10 w-full rounded-xl border border-[var(--border-strong)] bg-[var(--field)] px-3.5 text-[16px] font-normal text-[var(--ink)] outline-none transition focus:border-[var(--brand)] focus:ring-3 focus:ring-[var(--brand-soft)] sm:text-[14px]"
              />
            </label>

            {!isRegister && oauthProviders.data?.email_enabled ? (
              <div className="-mt-1 text-right">
                <Link
                  to="/forgot-password"
                  className="text-[12.5px] font-medium text-[var(--brand-ink)] underline-offset-4 hover:underline"
                >
                  {t('auth.forgotPassword')}
                </Link>
              </div>
            ) : null}

            {isRegister ? (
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
            ) : null}

            {auth.error ? <ErrorNotice error={auth.error} /> : null}

            {!isRegister && auth.error instanceof ApiError && auth.error.code === 'auth_email_unverified' ? (
              <ResendVerificationActions
                getEmail={() => String(new FormData(authFormRef.current ?? new HTMLFormElement()).get('email') ?? '')}
              />
            ) : null}

            {verificationSent ? (
              <div
                className="space-y-3 rounded-xl border border-[var(--brand-border)] bg-[var(--brand-soft)] p-3.5 text-[13px] text-[var(--brand-ink)]"
                role="status"
              >
                <p className="m-0 leading-relaxed">{t('auth.verificationSentRegister')}</p>
                <ResendVerificationActions
                  variant="inline"
                  getEmail={() => verificationEmail ?? ''}
                />
                <Link to="/login" className="secondary-button h-9 justify-center">
                  {t('auth.backToLogin')}
                </Link>
              </div>
            ) : null}

            {adminNotice ? (
              <div
                className="space-y-3 rounded-xl border border-[var(--brand-border)] bg-[var(--brand-soft)] p-3.5 text-[13px] text-[var(--brand-ink)]"
                role="status"
              >
                <p className="m-0 leading-relaxed">{adminNotice}</p>
                <button
                  type="button"
                  className="secondary-button"
                  onClick={() => auth.data && finishAuthentication(auth.data)}
                >
                  {t('auth.continueAsMember')}
                </button>
              </div>
            ) : null}

            <button
              className="primary-button mt-2 h-10 w-full rounded-xl text-[14px]"
              disabled={auth.isPending || Boolean(adminNotice)}
            >
              <span>
                {auth.isPending ? t('auth.submitting') : isRegister ? t('auth.createAccount') : t('auth.login')}
              </span>
              {!auth.isPending ? <ArrowRight className="h-4 w-4" aria-hidden="true" /> : null}
            </button>
          </form>

          <p className="mt-7 text-center text-[13.5px] text-[var(--ink-secondary)]">
            {isRegister ? t('auth.hasAccount') : t('auth.noAccount')}{' '}
            <Link
              to={isRegister ? '/login' : '/register'}
              state={location.state}
              className="font-semibold text-[var(--brand-ink)] underline-offset-4 hover:underline"
            >
              {isRegister ? t('auth.backToLogin') : t('auth.registerNow')}
            </Link>
          </p>

          {enabledOAuthPlatforms.length > 0 ? (
            <div className="mt-6 space-y-3">
              <div className="relative flex items-center justify-center">
                <div className="absolute inset-x-0 border-t border-[var(--border)]" aria-hidden="true" />
                <span className="relative bg-[var(--canvas)] px-3 text-[12px] text-[var(--ink-muted)]">
                  {t('auth.orContinueWith')}
                </span>
              </div>
              <div className="space-y-2">
                {enabledOAuthPlatforms.map((platform) => (
                  <a
                    key={platform}
                    className="secondary-button h-10 w-full justify-center rounded-xl text-[14px]"
                    href={`/api/channels/${platform}/oauth/start?redirect_path=${encodeURIComponent(oauthRedirectPath)}`}
                  >
                    <span>
                      {t('auth.continueWithPlatform', {
                        platform: t(`channels.platform.${platform}`),
                      })}
                    </span>
                  </a>
                ))}
              </div>
            </div>
          ) : null}
        </div>
      </section>
    </main>
  )
}

function ResendVerificationActions({
  getEmail,
  variant = 'panel',
}: {
  getEmail: () => string
  variant?: 'panel' | 'inline'
}): ReactNode {
  const { t } = useTranslation()
  const [remaining, setRemaining] = useState(0)
  const [sent, setSent] = useState(false)
  const resend = useMutation({
    mutationFn: (email: string) =>
      apiJson<{ accepted: boolean }>('/api/auth/resend-verification', {
        method: 'POST',
        body: JSON.stringify({ email }),
      }),
    onSuccess: () => {
      setSent(true)
      setRemaining(60)
    },
  })

  useEffect(() => {
    if (remaining <= 0) return
    const timer = window.setInterval(() => {
      setRemaining((value) => (value <= 1 ? 0 : value - 1))
    }, 1000)
    return () => window.clearInterval(timer)
  }, [remaining])

  const email = getEmail().trim()
  return (
    <div
      className={
        variant === 'inline'
          ? 'flex flex-wrap items-center gap-2'
          : 'space-y-2 rounded-xl border border-[var(--border)] bg-[var(--sidebar)]/60 p-3.5'
      }
      data-testid="resend-verification"
    >
      {variant === 'panel' ? (
        <p className="m-0 text-[13px] leading-relaxed text-[var(--ink-secondary)]">
          {t('auth.unverifiedHint')}
        </p>
      ) : null}
      <div className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          className="secondary-button h-9 px-3 text-[13px]"
          disabled={resend.isPending || remaining > 0 || !email}
          onClick={() => { if (email) resend.mutate(email) }}
        >
          {remaining > 0
            ? t('auth.verificationResendIn', { seconds: remaining })
            : t('auth.resendVerification')}
        </button>
        {sent ? (
          <span className="text-[12.5px] font-medium text-[var(--brand-ink)]" role="status">
            {t('auth.verificationSent')}
          </span>
        ) : null}
      </div>
      <ErrorNotice error={resend.error} />
    </div>
  )
}

function FullPageStatus({
  label,
  action,
  loading = false,
}: {
  label: string
  action?: ReactNode
  loading?: boolean
}): ReactNode {
  return (
    <main className="flex min-h-dvh flex-col items-center justify-center gap-4 bg-[var(--canvas)] px-6 text-center text-[var(--ink)]">
      <Brand />
      <p className="m-0 flex items-center gap-2 text-[14px] text-[var(--ink-secondary)]">
        {loading ? <Loader2 className="h-4 w-4 animate-spin text-[var(--brand-ink)]" aria-hidden="true" /> : null}
        {label}
      </p>
      {action}
    </main>
  )
}
