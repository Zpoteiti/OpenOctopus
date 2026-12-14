import { AlertCircle } from 'lucide-react'
import type { ReactNode } from 'react'
import { useTranslation } from 'react-i18next'

import { ApiError } from '../api/client'
import { cn } from '../ui/cn'

export function PageHeader({
  eyebrow,
  title,
  description,
  actions,
}: {
  eyebrow?: string
  title: string
  description?: string
  actions?: ReactNode
}): ReactNode {
  return (
    <header className="mx-auto mb-5 flex max-w-[980px] flex-wrap items-start justify-between gap-4 border-b border-[var(--border)] pb-4 sm:mb-7 sm:pb-5">
      <div className="min-w-0 space-y-1.5">
        {eyebrow ? (
          <span className="inline-block text-[11.5px] font-semibold uppercase tracking-[0.08em] text-[var(--brand-ink)]">
            {eyebrow}
          </span>
        ) : null}
        <h1 className="m-0 text-[22px] font-semibold leading-tight tracking-[-0.025em] text-[var(--ink)] sm:text-[26px]">
          {title}
        </h1>
        {description ? (
          <p className="m-0 max-w-[660px] text-[14px] leading-relaxed text-[var(--ink-secondary)]">
            {description}
          </p>
        ) : null}
      </div>
      {actions ? (
        <div className="flex shrink-0 flex-wrap items-center gap-2 pt-0.5">
          {actions}
        </div>
      ) : null}
    </header>
  )
}

export function Card({
  title,
  description,
  actions,
  children,
  tone,
  className,
}: {
  title?: string
  description?: string
  actions?: ReactNode
  children: ReactNode
  tone?: 'danger'
  className?: string
}): ReactNode {
  return (
    <section
      className={cn(
        'card overflow-hidden rounded-2xl border bg-[var(--surface)] shadow-[var(--shadow-sm)]',
        tone === 'danger'
          ? 'border-[color-mix(in_srgb,var(--danger),transparent_68%)]'
          : 'border-[var(--border)]',
        className,
      )}
    >
      {title || description || actions ? (
        <header className="flex flex-wrap items-start justify-between gap-3 border-b border-[var(--border)] px-4 py-3.5 sm:gap-4 sm:px-5 sm:py-4">
          <div className="min-w-0 space-y-1">
            {title ? (
              <h2 className="m-0 text-[15px] font-semibold tracking-[-0.015em] text-[var(--ink)]">
                {title}
              </h2>
            ) : null}
            {description ? (
              <p className="m-0 max-w-[680px] text-[13px] leading-relaxed text-[var(--ink-secondary)]">
                {description}
              </p>
            ) : null}
          </div>
          {actions ? <div className="flex shrink-0 flex-wrap items-center gap-2">{actions}</div> : null}
        </header>
      ) : null}
      <div className="p-4 sm:p-5">{children}</div>
    </section>
  )
}

export function ErrorNotice({ error }: { error: unknown }): ReactNode {
  const { t } = useTranslation()
  if (!error) return null
  const message = error instanceof Error ? error.message : t('common.requestFailed')
  const code = error instanceof ApiError && error.code && !message.includes(error.code) ? error.code : null
  return (
    <p
      className="mx-auto my-3 flex max-w-[980px] items-start gap-2.5 rounded-xl border border-[color-mix(in_srgb,var(--danger),transparent_72%)] bg-[var(--danger-soft)] px-3.5 py-2.5 text-[13px] leading-relaxed text-[var(--danger)]"
      role="alert"
    >
      <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
      <span className="min-w-0">
        {message}
        {code ? (
          <>
            {' '}
            <code className="rounded bg-[var(--surface)] px-1.5 py-0.5 text-[11.5px] font-medium">
              {code}
            </code>
          </>
        ) : null}
      </span>
    </p>
  )
}

const TONE_STYLES: Record<'neutral' | 'success' | 'warning' | 'danger' | 'brand', string> = {
  neutral: 'bg-[var(--surface-subtle)] text-[var(--ink-secondary)] border-[var(--border)]',
  brand: 'bg-[var(--brand-soft)] text-[var(--brand-ink)] border-[var(--brand-border)]',
  success: 'bg-[var(--success-soft)] text-[var(--success)] border-[color-mix(in_srgb,var(--success),transparent_72%)]',
  warning: 'bg-[var(--warning-soft)] text-[var(--warning)] border-[color-mix(in_srgb,var(--warning),transparent_72%)]',
  danger: 'bg-[var(--danger-soft)] text-[var(--danger)] border-[color-mix(in_srgb,var(--danger),transparent_72%)]',
}

export function StatusBadge({
  children,
  tone = 'neutral',
  className,
}: {
  children: ReactNode
  tone?: 'neutral' | 'success' | 'warning' | 'danger' | 'brand'
  className?: string
}): ReactNode {
  return (
    <span
      className={cn(
        `status-badge status-${tone}`,
        'inline-flex items-center gap-1.5 whitespace-nowrap rounded-full border px-2.5 py-0.5 text-[12px] font-medium leading-tight',
        TONE_STYLES[tone],
        className,
      )}
    >
      {children}
    </span>
  )
}
