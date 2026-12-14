import type { ReactNode } from 'react'
import { useTranslation } from 'react-i18next'

import ovoMarkUrl from '../assets/ovo-mark.png'
import { cn } from './cn'

export function BrandMark({ size = 28, className }: { size?: number; className?: string }): ReactNode {
  return (
    <img
      src={ovoMarkUrl}
      alt=""
      aria-hidden="true"
      width={size}
      height={size}
      className={cn('inline-block shrink-0 object-contain select-none', className)}
    />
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
