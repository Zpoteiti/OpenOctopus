import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { CheckCircle2, Link2, Loader2 } from 'lucide-react'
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
import { ErrorNotice } from '../components/Page'
import { LanguageSelector } from '../i18n/LanguageSelector'
import { ThemeToggle } from '../theme/ThemeToggle'
import { Brand } from '../ui/BrandMark'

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
              OPENOCTOPUS · @OvO
            </span>
            <h2 className="m-0 text-[20px] font-semibold tracking-[-0.02em] text-[var(--ink)]">
              {t('account.linkPageTitle')}
            </h2>
          </div>
        </div>

        {!token ? (
          <p className="form-error" role="alert">{t('account.linkMissingToken')}</p>
        ) : null}

        {token && inspection.isPending ? (
          <p className="flex items-center gap-2 py-6 text-[13.5px] text-[var(--ink-secondary)]">
            <Loader2 className="h-4 w-4 animate-spin text-[var(--brand-ink)]" aria-hidden="true" />
            {t('auth.connecting')}
          </p>
        ) : null}

        {token && inspection.isError ? (
          <p className="form-error" role="alert">{t('account.linkInvalidOrExpired')}</p>
        ) : null}

        <ErrorNotice error={consume.error ?? register.error} />

        {linked ? (
          <div className="space-y-4">
            <div className="flex items-start gap-2.5 rounded-xl border border-[var(--brand-border)] bg-[var(--brand-soft)] p-3.5 text-[13.5px] text-[var(--brand-ink)]" role="status">
              <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
              <span>{t('account.linkSuccess')}</span>
            </div>
            <Link className="primary-button h-10 w-full" to="/account">
              {t('account.title')}
            </Link>
          </div>
        ) : null}

        {token && inspection.isSuccess && !linked ? (
          <div className="space-y-5">
            <p className="m-0 rounded-xl border border-[var(--border)] bg-[var(--sidebar)] px-4 py-3 text-[13.5px] leading-relaxed text-[var(--ink)]">
              {t('account.linkReadyForUser', {
                platform: t(`channels.platform.${inspection.data.platform}`),
                username: inspection.data.platform_username ?? t('account.linkUsernameFallback'),
              })}
            </p>

            {currentUser.isSuccess ? (
              <button
                className="primary-button h-10 w-full"
                type="button"
                disabled={consume.isPending}
                onClick={() => consume.mutate()}
              >
                {t('account.linkConfirmButton')}
              </button>
            ) : (currentUser.error instanceof ApiError && currentUser.error.status === 401) ? (
              <div className="space-y-5">
                <Link
                  className="secondary-button h-10 w-full"
                  to="/login"
                  state={{ from: `${location.pathname}${location.search}` }}
                >
                  {t('account.linkSignInInstead')}
                </Link>

                <div className="border-t border-[var(--border)] pt-5">
                  <h3 className="mb-3.5 mt-0 text-[14.5px] font-semibold text-[var(--ink)]">
                    {t('account.linkRegisterAndLink')}
                  </h3>
                  <form className="form-grid" onSubmit={submitRegister}>
                    <label>{t('auth.name')}<input name="name" required /></label>
                    <label>{t('auth.email')}<input name="email" type="email" required /></label>
                    <label className="full-row">
                      {t('auth.password')}
                      <input name="password" type="password" minLength={8} required />
                    </label>
                    <div className="form-actions full-row">
                      <button className="primary-button h-10 w-full" type="submit" disabled={register.isPending}>
                        {t('account.linkRegisterAndLink')}
                      </button>
                    </div>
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
