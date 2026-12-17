import { useMutation } from '@tanstack/react-query'
import { type FormEvent, type ReactNode, useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Link, useSearchParams } from 'react-router-dom'

import { ApiError, apiJson } from '../api/client'
import { ErrorNotice } from '../components/Page'
import { LanguageSelector } from '../i18n/LanguageSelector'
import { ThemeToggle } from '../theme/ThemeToggle'
import { Brand } from '../ui/BrandMark'

const INPUT_CLASS =
  'h-10 w-full rounded-xl border border-[var(--border-strong)] bg-[var(--field)] px-3.5 text-[16px] font-normal text-[var(--ink)] outline-none transition focus:border-[var(--brand)] focus:ring-3 focus:ring-[var(--brand-soft)] sm:text-[14px]'

function EmailPageShell({
  title,
  subtitle,
  children,
}: {
  title: string
  subtitle: string
  children: ReactNode
}): ReactNode {
  return (
    <main className="relative flex min-h-dvh flex-col items-center justify-center bg-[var(--canvas)] px-5 pb-12 pt-18 text-[var(--ink)] sm:px-12 sm:py-16">
      <div className="fixed right-4 top-[calc(1rem+env(safe-area-inset-top,0px))] z-20 flex items-center gap-2 sm:right-5 sm:top-5">
        <LanguageSelector />
        <ThemeToggle compact />
      </div>
      <div className="w-full max-w-[392px]">
        <div className="mb-8">
          <Brand />
        </div>
        <span className="text-[11.5px] font-semibold uppercase tracking-[0.1em] text-[var(--brand-ink)]">
          OPENOCTOPUS
        </span>
        <h1 className="mt-2 text-[28px] font-semibold leading-tight tracking-[-0.03em] text-[var(--ink)]">
          {title}
        </h1>
        <p className="mb-7 mt-1.5 text-[14px] leading-relaxed text-[var(--ink-secondary)]">
          {subtitle}
        </p>
        {children}
      </div>
    </main>
  )
}

export function ForgotPasswordPage(): ReactNode {
  const { t } = useTranslation()
  const [accepted, setAccepted] = useState(false)
  const request = useMutation({
    mutationFn: (email: string) =>
      apiJson<{ accepted: boolean }>('/api/auth/forgot-password', {
        method: 'POST',
        body: JSON.stringify({ email }),
      }),
    onSuccess: () => setAccepted(true),
  })

  const submit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    const email = String(new FormData(event.currentTarget).get('email') ?? '').trim()
    request.mutate(email)
  }

  return (
    <EmailPageShell title={t('auth.forgotTitle')} subtitle={t('auth.forgotSubtitle')}>
      {accepted ? (
        <div className="space-y-4 rounded-xl border border-[var(--brand-border)] bg-[var(--brand-soft)] p-4 text-[13.5px] leading-relaxed text-[var(--brand-ink)]" role="status">
          <p className="m-0">{t('auth.forgotSent')}</p>
        </div>
      ) : (
        <form onSubmit={submit} className="space-y-4">
          <label className="block space-y-1.5 text-[13px] font-medium text-[var(--ink)]">
            <span>{t('auth.email')}</span>
            <input name="email" type="email" autoComplete="email" required className={INPUT_CLASS} />
          </label>
          {request.error ? <ErrorNotice error={request.error} /> : null}
          <button
            className="primary-button mt-2 h-10 w-full rounded-xl text-[14px]"
            disabled={request.isPending}
          >
            {request.isPending ? t('auth.submitting') : t('auth.sendResetLink')}
          </button>
        </form>
      )}
      <p className="mt-7 text-center text-[13.5px] text-[var(--ink-secondary)]">
        <Link to="/login" className="font-semibold text-[var(--brand-ink)] underline-offset-4 hover:underline">
          {t('auth.backToLogin')}
        </Link>
      </p>
    </EmailPageShell>
  )
}

export function ResetPasswordPage(): ReactNode {
  const { t } = useTranslation()
  const [params] = useSearchParams()
  const token = params.get('token') ?? ''
  const [done, setDone] = useState(false)
  const [mismatch, setMismatch] = useState(false)
  const reset = useMutation({
    mutationFn: (password: string) =>
      apiJson<undefined>('/api/auth/reset-password', {
        method: 'POST',
        body: JSON.stringify({ token, new_password: password }),
      }),
    onSuccess: () => setDone(true),
  })

  const submit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    const password = String(data.get('password') ?? '')
    const confirm = String(data.get('confirm') ?? '')
    setMismatch(password !== confirm)
    if (password !== confirm) return
    reset.mutate(password)
  }

  return (
    <EmailPageShell title={t('auth.resetTitle')} subtitle={t('auth.resetSubtitle')}>
      {done ? (
        <div className="space-y-4 rounded-xl border border-[var(--brand-border)] bg-[var(--brand-soft)] p-4 text-[13.5px] leading-relaxed text-[var(--brand-ink)]" role="status">
          <p className="m-0">{t('auth.resetSuccess')}</p>
          <Link to="/login" className="primary-button h-9 w-full justify-center rounded-xl text-[14px]">
            {t('auth.login')}
          </Link>
        </div>
      ) : (
        <form onSubmit={submit} className="space-y-4">
          <label className="block space-y-1.5 text-[13px] font-medium text-[var(--ink)]">
            <span>{t('auth.newPassword')}</span>
            <input
              name="password"
              type="password"
              minLength={8}
              autoComplete="new-password"
              required
              className={INPUT_CLASS}
            />
          </label>
          <label className="block space-y-1.5 text-[13px] font-medium text-[var(--ink)]">
            <span>{t('auth.confirmPassword')}</span>
            <input
              name="confirm"
              type="password"
              minLength={8}
              autoComplete="new-password"
              required
              className={INPUT_CLASS}
            />
          </label>
          {mismatch ? <p className="m-0 text-[12.5px] text-[var(--danger)]">{t('auth.passwordMismatch')}</p> : null}
          {reset.error ? <ErrorNotice error={reset.error} /> : null}
          <button
            className="primary-button mt-2 h-10 w-full rounded-xl text-[14px]"
            disabled={reset.isPending || !token}
          >
            {reset.isPending ? t('auth.submitting') : t('auth.resetPassword')}
          </button>
        </form>
      )}
      <p className="mt-7 text-center text-[13.5px] text-[var(--ink-secondary)]">
        <Link to="/login" className="font-semibold text-[var(--brand-ink)] underline-offset-4 hover:underline">
          {t('auth.backToLogin')}
        </Link>
      </p>
    </EmailPageShell>
  )
}

export function VerifyEmailPage(): ReactNode {
  const { t } = useTranslation()
  const [params] = useSearchParams()
  const token = params.get('token') ?? ''
  const [state, setState] = useState<'verifying' | 'success' | 'failed'>(
    token ? 'verifying' : 'failed',
  )
  const [error, setError] = useState<unknown>(null)
  const started = useRef(false)

  useEffect(() => {
    if (!token || started.current) return
    started.current = true
    void apiJson<{ accepted: boolean }>('/api/auth/verify-email', {
      method: 'POST',
      body: JSON.stringify({ token }),
    })
      .then(() => setState('success'))
      .catch((caught: unknown) => {
        setError(caught instanceof ApiError ? caught : new Error(t('auth.verifyFailed')))
        setState('failed')
      })
  }, [t, token])

  return (
    <EmailPageShell title={t('auth.verifyTitle')} subtitle={t('auth.verifySubtitle')}>
      {state === 'verifying' ? (
        <p className="m-0 text-[13.5px] text-[var(--ink-secondary)]" role="status">
          {t('auth.verifying')}
        </p>
      ) : state === 'success' ? (
        <div className="space-y-4 rounded-xl border border-[var(--brand-border)] bg-[var(--brand-soft)] p-4 text-[13.5px] leading-relaxed text-[var(--brand-ink)]" role="status">
          <p className="m-0">{t('auth.verifySuccess')}</p>
          <Link to="/login" className="primary-button h-9 w-full justify-center rounded-xl text-[14px]">
            {t('auth.login')}
          </Link>
        </div>
      ) : (
        <div className="space-y-4">
          {token ? (
            <ErrorNotice error={error ?? new Error(t('auth.verifyFailed'))} />
          ) : (
            <p className="m-0 text-[13.5px] text-[var(--danger)]">{t('auth.verifyMissingToken')}</p>
          )}
          <Link to="/login" className="secondary-button h-9 w-full justify-center rounded-xl text-[14px]">
            {t('auth.backToLogin')}
          </Link>
        </div>
      )}
    </EmailPageShell>
  )
}
