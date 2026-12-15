import { useQuery } from '@tanstack/react-query'
import { ArrowLeft, ChevronRight, ExternalLink, Loader2, Workflow, X } from 'lucide-react'
import type { ReactNode } from 'react'
import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'

import type { DelegateSession } from '../api/types'
import { StatusBadge } from '../components/Page'
import { loadMessageHistory, loadSessionDelegates } from './chatApi'
import { Transcript } from './Transcript'

export interface DelegateTasksDrawerProps {
  sessionId: string
  open: boolean
  activeDelegateCount: number
  onClose: () => void
}

export function DelegateTasksDrawer({
  sessionId,
  open,
  activeDelegateCount,
  onClose,
}: DelegateTasksDrawerProps): ReactNode {
  const { i18n, t } = useTranslation()
  const [selectedSessionId, setSelectedSessionId] = useState<string | null>(null)

  useEffect(() => {
    if (!open) return
    const handleKeyDown = (event: KeyboardEvent): void => {
      if (event.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [onClose, open])

  const delegates = useQuery({
    queryKey: ['session-delegates', sessionId],
    queryFn: () => loadSessionDelegates(sessionId),
    enabled: open,
    refetchInterval: open && activeDelegateCount > 0 ? 2_000 : false,
  })

  const selectedDelegate = (delegates.data ?? []).find(
    (item) => item.session_id === selectedSessionId,
  ) ?? null

  const detail = useQuery({
    queryKey: ['delegate-history', selectedDelegate?.session_id],
    queryFn: () => loadMessageHistory(selectedDelegate!.session_id),
    enabled: open && selectedDelegate !== null,
    refetchInterval: open && selectedDelegate?.status === 'running' ? 2_000 : false,
  })

  if (!open) return null

  return (
    <div
      className="fixed inset-0 z-50 flex justify-end bg-black/35 backdrop-blur-[1px]"
      role="dialog"
      aria-modal="true"
      aria-label={t('chat.tasksTitle', { defaultValue: 'Delegated subagent tasks' })}
      onClick={(event) => {
        if (event.target === event.currentTarget) onClose()
      }}
    >
      <aside className="flex h-full w-full max-w-[480px] flex-col border-l border-[var(--border)] bg-[var(--canvas)] shadow-[var(--shadow-lg)]">
        <header className="flex h-13 shrink-0 items-center justify-between gap-2 border-b border-[var(--border)] px-4">
          <div className="flex min-w-0 items-center gap-2">
            {selectedDelegate ? (
              <button
                type="button"
                className="inline-flex items-center gap-1 rounded-lg px-2 py-1 text-[12.5px] font-medium text-[var(--ink-secondary)] hover:bg-[var(--surface-subtle)] hover:text-[var(--ink)]"
                onClick={() => setSelectedSessionId(null)}
              >
                <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{t('chat.backToTasks', { defaultValue: 'All tasks' })}</span>
              </button>
            ) : (
              <>
                <Workflow className="h-4 w-4 shrink-0 text-[var(--brand-ink)]" aria-hidden="true" />
                <h2 className="m-0 truncate text-[14px] font-semibold text-[var(--ink)]">
                  {t('chat.tasksTitle', { defaultValue: 'Delegated subagent tasks' })}
                </h2>
              </>
            )}
          </div>
          <div className="flex shrink-0 items-center gap-1.5">
            {selectedDelegate ? (
              <Link
                to={`/chat/${selectedDelegate.session_id}`}
                onClick={onClose}
                className="inline-flex items-center gap-1 rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2.5 py-1 text-[12px] font-medium text-[var(--ink-secondary)] transition-colors hover:bg-[var(--surface-subtle)] hover:text-[var(--ink)]"
              >
                <span>{t('chat.openFullView', { defaultValue: 'Open full view' })}</span>
                <ExternalLink className="h-3 w-3" aria-hidden="true" />
              </Link>
            ) : null}
            <button
              type="button"
              className="inline-flex h-8 w-8 items-center justify-center rounded-lg text-[var(--ink-muted)] hover:bg-[var(--surface-subtle)] hover:text-[var(--ink)]"
              aria-label={t('nav.closeMenu', { defaultValue: 'Close' })}
              onClick={onClose}
            >
              <X className="h-4 w-4" aria-hidden="true" />
            </button>
          </div>
        </header>

        <div className="flex-1 overflow-y-auto p-4">
          {selectedDelegate ? (
            <div className="space-y-4">
              <div className="rounded-xl border border-[var(--border)] bg-[var(--surface)] p-3.5">
                <div className="flex flex-wrap items-center gap-2">
                  <DelegateStatusBadge status={selectedDelegate.status} />
                  {selectedDelegate.background ? (
                    <StatusBadge tone="neutral">
                      {t('chat.delegateBackground', { defaultValue: 'Background' })}
                    </StatusBadge>
                  ) : null}
                  <span className="ml-auto text-[11.5px] text-[var(--ink-muted)] tabular-nums">
                    {formatDelegateTime(selectedDelegate.created_at, i18n.resolvedLanguage)}
                  </span>
                </div>
                <h3 className="mt-2 mb-0 text-[14px] font-semibold leading-snug text-[var(--ink)]">
                  {cleanDelegateTitle(selectedDelegate.title)}
                </h3>
              </div>

              {detail.isPending ? (
                <p className="flex items-center gap-2 text-[13px] text-[var(--ink-muted)]">
                  <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                  <span>{t('nav.loadingChats', { defaultValue: 'Loading…' })}</span>
                </p>
              ) : detail.isError ? (
                <p className="form-error" role="alert">
                  {t('chat.historyLoadFailed', { defaultValue: 'Could not load the conversation history.' })}
                </p>
              ) : detail.data ? (
                <Transcript
                  messages={detail.data.messages}
                  running={detail.data.status === 'running'}
                  toolProgress={null}
                  streamingChannel={null}
                />
              ) : null}
            </div>
          ) : delegates.isPending ? (
            <p className="flex items-center gap-2 text-[13px] text-[var(--ink-muted)]">
              <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
              <span>{t('nav.loadingChats', { defaultValue: 'Loading…' })}</span>
            </p>
          ) : delegates.isError ? (
            <p className="form-error" role="alert">
              {t('chat.tasksLoadFailed', { defaultValue: 'Could not load delegated tasks.' })}
            </p>
          ) : delegates.data?.length ? (
            <ul className="m-0 space-y-2.5 list-none p-0">
              {delegates.data.map((item) => (
                <li key={item.session_id}>
                  <button
                    type="button"
                    className="flex w-full items-start gap-3 rounded-xl border border-[var(--border)] bg-[var(--surface)] p-3.5 text-left transition-colors hover:border-[var(--border-strong)] hover:bg-[var(--surface-subtle)]"
                    onClick={() => setSelectedSessionId(item.session_id)}
                  >
                    <div className="min-w-0 flex-1 space-y-1.5">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <DelegateStatusBadge status={item.status} />
                        {item.background ? (
                          <StatusBadge tone="neutral">
                            {t('chat.delegateBackground', { defaultValue: 'Background' })}
                          </StatusBadge>
                        ) : null}
                        <span className="ml-auto text-[11.5px] text-[var(--ink-muted)] tabular-nums">
                          {formatDelegateTime(item.created_at, i18n.resolvedLanguage)}
                        </span>
                      </div>
                      <p className="m-0 line-clamp-2 text-[13.5px] font-medium leading-snug text-[var(--ink)]">
                        {cleanDelegateTitle(item.title)}
                      </p>
                    </div>
                    <ChevronRight className="mt-1 h-4 w-4 shrink-0 text-[var(--ink-muted)]" aria-hidden="true" />
                  </button>
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-[13px] text-[var(--ink-muted)]">
              {t('chat.tasksEmpty', { defaultValue: 'No delegated tasks for this conversation yet.' })}
            </p>
          )}
        </div>
      </aside>
    </div>
  )
}

function DelegateStatusBadge({ status }: { status: DelegateSession['status'] }): ReactNode {
  const { t } = useTranslation()
  if (status === 'running') {
    return (
      <StatusBadge tone="brand">
        {t('chat.delegateStatusRunning', { defaultValue: 'Running' })}
      </StatusBadge>
    )
  }
  if (status === 'completed') {
    return (
      <StatusBadge tone="success">
        {t('chat.delegateStatusCompleted', { defaultValue: 'Completed' })}
      </StatusBadge>
    )
  }
  if (status === 'failed') {
    return (
      <StatusBadge tone="danger">
        {t('chat.delegateStatusFailed', { defaultValue: 'Failed' })}
      </StatusBadge>
    )
  }
  return (
    <StatusBadge tone="neutral">
      {t('chat.delegateStatusCancelled', { defaultValue: 'Cancelled' })}
    </StatusBadge>
  )
}

function cleanDelegateTitle(title: string): string {
  return title.replace(/^Delegate:\s*/i, '') || title
}

function formatDelegateTime(value: string, language: string | undefined): string {
  return new Intl.DateTimeFormat(language === 'zh-CN' ? 'zh-CN' : 'en', {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  }).format(new Date(value))
}
