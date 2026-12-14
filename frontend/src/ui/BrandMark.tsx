import type { ReactNode } from 'react'
import { useTranslation } from 'react-i18next'

import { cn } from './cn'

export function BrandMark({ size = 28, className }: { size?: number; className?: string }): ReactNode {
  return (
    <span
      aria-hidden="true"
      className={cn(
        'inline-flex shrink-0 items-center justify-center rounded-lg bg-[#0F766E] text-white shadow-[var(--shadow-sm)] ring-1 ring-inset ring-white/15',
        className,
      )}
      style={{ width: size, height: size }}
    >
      <svg
        width={Math.round(size * 0.64)}
        height={Math.round(size * 0.64)}
        viewBox="0 0 24 24"
        fill="none"
        xmlns="http://www.w3.org/2000/svg"
      >
        {/* Minimalist geometric OpenOctopus emblem: central dome + radial reach arcs */}
        <circle cx="12" cy="9.5" r="4.5" stroke="currentColor" strokeWidth="2" />
        <path
          d="M5.5 18.5C6.2 15.6 8.6 14 12 14C15.4 14 17.8 15.6 18.5 18.5"
          stroke="currentColor"
          strokeWidth="2"
          strokeLinecap="round"
        />
        <path
          d="M9.5 14.5C9.3 16.8 8.7 18.6 7.8 20"
          stroke="currentColor"
          strokeWidth="1.8"
          strokeLinecap="round"
        />
        <path
          d="M14.5 14.5C14.7 16.8 15.3 18.6 16.2 20"
          stroke="currentColor"
          strokeWidth="1.8"
          strokeLinecap="round"
        />
        <circle cx="10.6" cy="9.5" r="0.9" fill="currentColor" />
        <circle cx="13.4" cy="9.5" r="0.9" fill="currentColor" />
      </svg>
    </span>
  )
}

export function Brand({ compact = false, showCaption = true }: { compact?: boolean; showCaption?: boolean }): ReactNode {
  const { t } = useTranslation()
  return (
    <div className="flex items-center gap-2.5 select-none">
      <BrandMark size={compact ? 26 : 30} />
      <div className="min-w-0 leading-tight">
        <strong className="block truncate text-[15px] font-semibold tracking-[-0.02em] text-[var(--ink)]">
          OpenOctopus
        </strong>
        {showCaption ? (
          <small className="mt-0.5 block truncate text-[11.5px] font-normal text-[var(--ink-muted)]">
            {t('brand.caption')}
          </small>
        ) : null}
      </div>
    </div>
  )
}
