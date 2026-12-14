import { Monitor, Moon, Sun } from 'lucide-react'
import { createContext, type ReactNode, useContext, useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'

import { cn } from '../ui/cn'
import { applyTheme, cycleTheme, getStoredTheme, storeTheme, type ThemePreference } from './theme'

type ThemeContextValue = {
  theme: ThemePreference
  setTheme: (theme: ThemePreference) => void
}

const ThemeContext = createContext<ThemeContextValue | null>(null)

export function ThemeProvider({ children }: { children: ReactNode }): ReactNode {
  const [theme, setThemeState] = useState(getStoredTheme)
  useEffect(() => applyTheme(theme), [theme])

  const setTheme = (next: ThemePreference): void => {
    storeTheme(next)
    setThemeState(next)
  }

  return <ThemeContext.Provider value={{ theme, setTheme }}>{children}</ThemeContext.Provider>
}

export function ThemeToggle({ compact = false, className }: { compact?: boolean; className?: string }): ReactNode {
  const { t } = useTranslation()
  const preference = useContext(ThemeContext)
  if (!preference) throw new Error('ThemeToggle must be rendered inside ThemeProvider')
  const { theme, setTheme } = preference
  const mode = t(`theme.${theme}`)
  const label = t('theme.label', { mode })

  const change = (): void => {
    const next = cycleTheme(theme)
    setTheme(next)
  }

  const Icon = theme === 'light' ? Sun : theme === 'dark' ? Moon : Monitor

  return (
    <button
      className={cn(
        'theme-toggle inline-flex h-8 items-center justify-center gap-1.5 rounded-lg border border-[var(--border-strong)] bg-[var(--surface)] px-2.5 text-[12.5px] font-medium text-[var(--ink-secondary)] shadow-[var(--shadow-sm)] transition-colors hover:bg-[var(--surface-subtle)] hover:text-[var(--ink)]',
        compact && 'w-8 px-0',
        className,
      )}
      type="button"
      onClick={change}
      aria-label={label}
      title={label}
    >
      <Icon className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
      {compact ? null : <span>{mode}</span>}
    </button>
  )
}
