import { Globe } from 'lucide-react'
import type { ReactNode } from 'react'
import { useTranslation } from 'react-i18next'

import { cn } from '../ui/cn'
import { LANGUAGE_OPTIONS, normalizeLanguage } from './index'

export function LanguageSelector({ className }: { className?: string }): ReactNode {
  const { i18n, t } = useTranslation()
  const language = normalizeLanguage(i18n.resolvedLanguage)

  return (
    <label
      className={cn(
        'language-selector inline-flex h-8 items-center gap-1.5 rounded-lg border border-[var(--border-strong)] bg-[var(--surface)] px-2.5 text-[12.5px] font-medium text-[var(--ink-secondary)] shadow-[var(--shadow-sm)] transition-colors hover:bg-[var(--surface-subtle)] hover:text-[var(--ink)]',
        className,
      )}
    >
      <Globe className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
      <span className="sr-only">{t('language.label')}</span>
      <select
        className="cursor-pointer appearance-none bg-transparent pr-1 text-[12.5px] font-medium text-inherit outline-none"
        aria-label={t('language.label')}
        value={language}
        onChange={(event) => void i18n.changeLanguage(event.target.value)}
      >
        {LANGUAGE_OPTIONS.map(({ code, label }) => (
          <option key={code} value={code} className="bg-[var(--surface)] text-[var(--ink)]">
            {label}
          </option>
        ))}
      </select>
    </label>
  )
}
