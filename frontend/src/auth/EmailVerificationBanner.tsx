import { useMutation, useQuery } from '@tanstack/react-query'
import { type ReactNode, useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'

import { apiJson } from '../api/client'
import { getOAuthProviders } from '../channels/api'
import { useAuthenticatedUser } from './context'

const RESEND_SECONDS = 60

export function EmailVerificationBanner(): ReactNode {
  const { t } = useTranslation()
  const user = useAuthenticatedUser()
  const providers = useQuery({
    queryKey: ['oauth-providers'],
    queryFn: getOAuthProviders,
    staleTime: 60_000,
    retry: false,
  })
  const [remaining, setRemaining] = useState(0)
  const [sent, setSent] = useState(false)
  const resend = useMutation({
    mutationFn: () =>
      apiJson<{ accepted: boolean }>('/api/auth/resend-verification', { method: 'POST' }),
    onSuccess: () => {
      setSent(true)
      setRemaining(RESEND_SECONDS)
    },
  })

  useEffect(() => {
    if (remaining <= 0) return
    const timer = window.setInterval(() => {
      setRemaining((value) => (value <= 1 ? 0 : value - 1))
    }, 1000)
    return () => window.clearInterval(timer)
  }, [remaining])

  if (user.email_verified !== false || !providers.data?.email_enabled) return null

  return (
    <div
      role="status"
      className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--brand-border)] bg-[var(--brand-soft)] px-4 py-2 text-[12.5px] text-[var(--brand-ink)]"
    >
      <span className="font-medium">
        {t('auth.verificationBanner', { email: user.email })}
      </span>
      <span className="flex items-center gap-2">
        {sent ? (
          <span className="text-[var(--ink-secondary)]">{t('auth.verificationSent')}</span>
        ) : null}
        <button
          type="button"
          className="rounded-lg border border-[var(--brand-border)] px-2.5 py-1 font-semibold transition-colors hover:bg-[var(--surface)] disabled:opacity-50"
          disabled={resend.isPending || remaining > 0}
          onClick={() => resend.mutate()}
        >
          {remaining > 0
            ? t('auth.verificationResendIn', { seconds: remaining })
            : t('auth.resendVerification')}
        </button>
      </span>
    </div>
  )
}
