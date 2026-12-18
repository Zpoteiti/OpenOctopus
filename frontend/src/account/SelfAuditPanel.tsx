import { useQuery } from '@tanstack/react-query'
import { Bot, KeyRound, RefreshCw, Terminal } from 'lucide-react'
import { useMemo, type ReactNode, useState } from 'react'
import { useTranslation } from 'react-i18next'

import { apiJson } from '../api/client'
import { ErrorNotice, StatusBadge } from '../components/Page'

type AuditActorKind = 'agent' | 'cli' | 'api'

type AuditEntry = {
  id: string
  user_id: string
  session_id: string | null
  actor_kind: AuditActorKind
  action: string
  target_type: string
  target_id: string | null
  summary: string
  status: 'ok' | 'denied' | 'failed'
  created_at: string
}

type AuditListResponse = { items: AuditEntry[]; next_offset: number | null }

const PAGE_SIZE = 50

const ACTOR_LABEL_KEYS: Record<AuditActorKind, string> = {
  agent: 'account.auditActorAgent',
  cli: 'account.auditActorCli',
  api: 'account.auditActorApi',
}

const STATUS_TONES: Record<AuditEntry['status'], 'success' | 'warning' | 'danger'> = {
  ok: 'success',
  denied: 'warning',
  failed: 'danger',
}

function ActorIcon({ kind }: { kind: AuditActorKind }): ReactNode {
  if (kind === 'agent') return <Bot className="h-3.5 w-3.5 text-[var(--brand-ink)]" aria-hidden="true" />
  if (kind === 'cli') return <Terminal className="h-3.5 w-3.5 text-[var(--brand-ink)]" aria-hidden="true" />
  return <KeyRound className="h-3.5 w-3.5 text-[var(--brand-ink)]" aria-hidden="true" />
}

export function SelfAuditPanel(): ReactNode {
  const { t } = useTranslation()
  const [extra, setExtra] = useState<{ items: AuditEntry[]; nextOffset: number | null } | null>(null)
  const [loadingMore, setLoadingMore] = useState(false)

  const audit = useQuery({
    queryKey: ['self-audit'],
    queryFn: () => apiJson<AuditListResponse>(`/api/audit/self?limit=${PAGE_SIZE}`),
  })

  const entries = useMemo(
    () => [...(audit.data?.items ?? []), ...(extra?.items ?? [])],
    [audit.data, extra],
  )
  const nextOffset = extra ? extra.nextOffset : (audit.data?.next_offset ?? null)

  const loadMore = async (): Promise<void> => {
    if (nextOffset === null) return
    setLoadingMore(true)
    try {
      const page = await apiJson<AuditListResponse>(
        `/api/audit/self?limit=${PAGE_SIZE}&offset=${nextOffset}`,
      )
      setExtra((current) => ({
        items: [...(current?.items ?? []), ...page.items],
        nextOffset: page.next_offset,
      }))
    } finally {
      setLoadingMore(false)
    }
  }

  return (
    <div className="space-y-4">
      <ErrorNotice error={audit.error} />

      {audit.isSuccess && entries.length === 0 ? (
        <p className="field-help">{t('account.auditEmpty')}</p>
      ) : null}

      {entries.length > 0 ? (
        <ul className="m-0 divide-y divide-[var(--border)] list-none p-0">
          {entries.map((entry) => (
            <li key={entry.id} className="py-3 first:pt-0 last:pb-0">
              <div className="flex flex-wrap items-center gap-2">
                <ActorIcon kind={entry.actor_kind} />
                <strong className="text-[12.5px] font-semibold text-[var(--ink)]">
                  {t(ACTOR_LABEL_KEYS[entry.actor_kind])}
                </strong>
                <code className="rounded-md bg-[var(--sidebar)] px-2 py-0.5 text-[12px] text-[var(--ink-secondary)]">
                  {entry.action}
                </code>
                <span className="text-[12px] text-[var(--ink-muted)]">
                  {entry.target_id ? `${entry.target_type}:${entry.target_id}` : entry.target_type}
                </span>
                <StatusBadge tone={STATUS_TONES[entry.status]}>
                  {t(`account.auditStatus${entry.status.charAt(0).toUpperCase()}${entry.status.slice(1)}`)}
                </StatusBadge>
                <time className="ml-auto text-[12px] text-[var(--ink-muted)]" dateTime={entry.created_at}>
                  {new Date(entry.created_at).toLocaleString()}
                </time>
              </div>
              <p className="m-0 mt-1 text-[12.5px] leading-relaxed text-[var(--ink-secondary)]">
                {entry.summary}
              </p>
            </li>
          ))}
        </ul>
      ) : null}

      {nextOffset !== null ? (
        <button
          type="button"
          className="secondary-button h-9"
          disabled={loadingMore}
          onClick={() => void loadMore()}
        >
          <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
          <span>{t('account.auditLoadMore')}</span>
        </button>
      ) : null}
    </div>
  )
}