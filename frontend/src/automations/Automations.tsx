import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Clock, ExternalLink, Pencil, Plus, RotateCcw, Save, Trash2 } from 'lucide-react'
import { type FormEvent, type ReactNode, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'

import { ApiError, apiJson } from '../api/client'
import type { User } from '../api/types'
import { Card, ErrorNotice, PageHeader, StatusBadge } from '../components/Page'
import { readTextFile, saveTextFile } from '../workspace/api'
import {
  createCronJob,
  deleteCronJob,
  getCronJob,
  listCronJobs,
  updateCronJob,
  type CronJob,
  type CronJobSummary,
  type CronSchedule,
  type CronWrite,
} from './api'
import { getDream, listDream, restoreDream, type DreamDetail, type DreamItem } from './dreamApi'

const HEARTBEAT_PATH = 'HEARTBEAT.md'
const HEARTBEAT_TEMPLATE = `# Heartbeat

## Active Tasks

<!-- Add recurring checks here. Use Cron for exact execution times. -->
`

type ScheduleKind = CronSchedule['type']

interface CronDraft {
  id: string | null
  name: string
  message: string
  kind: ScheduleKind
  everySeconds: string
  cronExpr: string
  at: string
  timezone: string
}

interface HeartbeatFile {
  content: string
  etag: string | null
}

export function AutomationsPage({ user }: { user: User }): ReactNode {
  const { i18n, t } = useTranslation()
  const queryClient = useQueryClient()
  const timezone = userTimezone(user)
  const [draft, setDraft] = useState<CronDraft | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<CronJobSummary | null>(null)
  const [actionError, setActionError] = useState<unknown>(null)
  const [heartbeatDraft, setHeartbeatDraft] = useState<HeartbeatFile | null>(null)

  const cron = useInfiniteQuery({
    queryKey: ['cron-jobs'],
    initialPageParam: 0,
    queryFn: ({ pageParam }) => listCronJobs(pageParam),
    getNextPageParam: (lastPage) => lastPage.next_offset ?? undefined,
  })
  const heartbeat = useQuery({
    queryKey: ['heartbeat-file'],
    queryFn: loadHeartbeatFile,
  })
  const heartbeatHistory = useQuery({
    queryKey: ['heartbeat-history', user.id],
    queryFn: () => heartbeatHistoryExists(user.id),
  })
  const dream = useInfiniteQuery({
    queryKey: ['dream'],
    initialPageParam: 0,
    queryFn: ({ pageParam }) => listDream(pageParam),
    getNextPageParam: (lastPage) => lastPage.next_offset ?? undefined,
    refetchInterval: (query) => query.state.data?.pages.some((page) => (
      page.items.some((item) => item.status === 'pending' || item.status === 'restoring')
    )) ? 5_000 : false,
    refetchIntervalInBackground: false,
  })
  const dreamItems = dream.data?.pages.flatMap((page) => page.items) ?? []
  const dreamAvailability = dream.data?.pages[0]?.availability

  const saveHeartbeat = useMutation({
    mutationFn: (file: HeartbeatFile) => saveTextFile(HEARTBEAT_PATH, 'server', file.content, file.etag),
    onSuccess: (result, file) => {
      const saved = {
        content: file.content,
        etag: result.etag,
      }
      setHeartbeatDraft(saved)
      queryClient.setQueryData<HeartbeatFile>(['heartbeat-file'], saved)
    },
  })

  const saveCron = useMutation({
    mutationFn: ({ id, body }: { id: string | null; body: CronWrite }) => (
      id ? updateCronJob(id, body) : createCronJob(body)
    ),
    onSuccess: async () => {
      setDraft(null)
      await queryClient.invalidateQueries({ queryKey: ['cron-jobs'] })
    },
  })

  const removeCron = useMutation({
    mutationFn: (id: string) => deleteCronJob(id),
    onSuccess: async () => {
      setDeleteTarget(null)
      await queryClient.invalidateQueries({ queryKey: ['cron-jobs'] })
    },
  })

  const startEdit = async (job: CronJobSummary): Promise<void> => {
    setActionError(null)
    try {
      setDraft(cronDraft(await getCronJob(job.id), timezone))
    } catch (error) {
      setActionError(error)
    }
  }

  const jobs = cron.data?.pages.flatMap((page) => page.items) ?? []
  const heartbeatFile = heartbeatDraft ?? heartbeat.data ?? null

  return (
    <div className="page-scroll">
      <PageHeader
        eyebrow={t('automations.eyebrow')}
        title={t('automations.title')}
        description={t('automations.description')}
      />
      <ErrorNotice error={actionError ?? cron.error ?? saveCron.error ?? removeCron.error} />
      <div className="settings-stack automations-stack">
        <Card
          title={t('automations.cronTitle')}
          description={t('automations.cronDescription')}
          actions={draft ? null : (
            <button type="button" className="primary-button" onClick={() => {
              setActionError(null)
              setDraft(emptyCronDraft(timezone))
            }}>
              <Plus className="h-4 w-4" aria-hidden="true" />
              <span>{t('automations.createAutomation')}</span>
            </button>
          )}
        >
          {draft ? (
            <div className="mb-5 rounded-xl border border-[var(--border)] bg-[var(--sidebar)]/55 p-4">
              <CronForm
                draft={draft}
                pending={saveCron.isPending}
                onChange={setDraft}
                onCancel={() => setDraft(null)}
                onSubmit={(body) => saveCron.mutate({ id: draft.id, body })}
              />
            </div>
          ) : null}

          {cron.isPending ? <p className="page-status">{t('automations.loadingCron')}</p> : null}
          {!cron.isPending && !jobs.length ? <p className="empty-card-copy">{t('automations.noCron')}</p> : null}
          {jobs.length ? (
            <div className="divide-y divide-[var(--border)]">
              {jobs.map((job) => (
                <article className="automation-row flex flex-wrap items-center justify-between gap-4 py-4 first:pt-0 last:pb-0" key={job.id}>
                  <div className="min-w-0 space-y-1.5">
                    <div className="flex items-center gap-2">
                      <Clock className="h-4 w-4 shrink-0 text-[var(--brand-ink)]" aria-hidden="true" />
                      <h3 className="m-0 truncate text-[14.5px] font-semibold text-[var(--ink)]">{job.name}</h3>
                    </div>
                    <p className="m-0 font-mono text-[12.5px] text-[var(--ink-secondary)]">
                      <ScheduleLabel schedule={job.schedule} language={i18n.resolvedLanguage} t={t} />
                    </p>
                    <dl className="m-0 flex flex-wrap gap-x-5 gap-y-1 pt-0.5 text-[12px]">
                      <div className="flex items-center gap-1.5">
                        <dt className="text-[var(--ink-muted)]">{t('automations.lastRun')}</dt>
                        <dd className="m-0 text-[var(--ink-secondary)]">
                          {job.last_fired_at
                            ? <Timestamp value={job.last_fired_at} timezone={timezone} language={i18n.resolvedLanguage} />
                            : t('automations.neverRun')}
                        </dd>
                      </div>
                      <div className="flex items-center gap-1.5">
                        <dt className="text-[var(--ink-muted)]">{t('automations.nextRun')}</dt>
                        <dd className="m-0 text-[var(--ink-secondary)]">
                          <Timestamp value={job.next_fire_at} timezone={timezone} language={i18n.resolvedLanguage} />
                        </dd>
                      </div>
                    </dl>
                  </div>
                  <div className="flex shrink-0 flex-wrap items-center gap-2">
                    {job.session_id ? (
                      <Link className="secondary-button h-8 px-3 text-[12.5px]" to={`/chat/${encodeURIComponent(job.session_id)}?automation=cron`}>
                        <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
                        <span>{t('automations.viewHistory')}</span>
                      </Link>
                    ) : <StatusBadge>{t('automations.noRuns')}</StatusBadge>}
                    <button
                      type="button"
                      className="secondary-button h-8 px-3 text-[12.5px]"
                      aria-label={t('automations.editNamed', { name: job.name })}
                      onClick={() => void startEdit(job)}
                    >
                      <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>{t('common.edit')}</span>
                    </button>
                    <button
                      type="button"
                      className="danger-button h-8 px-3 text-[12.5px]"
                      aria-label={t('automations.deleteNamed', { name: job.name })}
                      onClick={() => setDeleteTarget(job)}
                    >
                      <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>{t('common.delete')}</span>
                    </button>
                  </div>
                </article>
              ))}
            </div>
          ) : null}
          {cron.hasNextPage ? (
            <div className="form-actions mt-4 border-t border-[var(--border)] pt-4">
              <button
                type="button"
                className="secondary-button"
                disabled={cron.isFetchingNextPage}
                onClick={() => void cron.fetchNextPage()}
              >{t('automations.loadMore')}</button>
            </div>
          ) : null}
        </Card>

        <Card title={t('automations.heartbeatTitle')} description={t('automations.heartbeatDescription')}>
          <div className="space-y-4">
            {dreamAvailability?.state === 'unchecked' ? <p className="form-notice" role="status">{t('admin.heartbeatJevCheckHelp')} {t('admin.jevReason.unchecked')}</p> : null}
            {dreamAvailability && dreamAvailability.state !== 'available' && dreamAvailability.state !== 'unchecked' ? <p className="form-notice" role="status">{t('automations.heartbeatJevHelp')} {t(`admin.jevReason.${dreamAvailability.state}`)}</p> : null}
            <div className="flex flex-wrap items-center gap-x-4 gap-y-2 rounded-xl border border-[var(--border)] bg-[var(--sidebar)]/65 px-3.5 py-2.5 text-[13px] text-[var(--ink-secondary)]">
              <span>{t('automations.accountTimezone', { timezone })}</span>
              <Link to="/account" className="font-medium text-[var(--brand-ink)] hover:underline">{t('automations.changeTimezone')}</Link>
              {heartbeatHistory.data ? (
                <Link to={`/chat/${encodeURIComponent(user.id)}?automation=heartbeat`} className="font-medium text-[var(--brand-ink)] hover:underline">
                  {t('automations.viewHistory')}
                </Link>
              ) : heartbeatHistory.isSuccess ? <span className="text-[var(--ink-muted)]">{t('automations.noHeartbeatRuns')}</span> : null}
            </div>
            <p className="field-help">{t('automations.heartbeatTimingHelp')}</p>
            {heartbeat.isPending || heartbeatFile === null ? (
              <p className="page-status">{t('automations.loadingHeartbeat')}</p>
            ) : (
              <div className="space-y-3">
                <label className="grid gap-1.5 text-[13px] font-medium text-[var(--ink)]">
                  <span>{t('automations.heartbeatFile')}</span>
                  <textarea
                    rows={12}
                    maxLength={32000}
                    value={heartbeatFile.content}
                    onChange={(event) => setHeartbeatDraft({ ...heartbeatFile, content: event.target.value })}
                    className="w-full resize-y rounded-xl border border-[var(--border-strong)] bg-[var(--field)] p-3.5 font-mono text-[13px] leading-relaxed text-[var(--ink)] outline-none focus:border-[var(--brand)] focus:ring-3 focus:ring-[var(--brand-soft)]"
                  />
                </label>
                <div className="form-actions">
                  <button
                    type="button"
                    className="primary-button"
                    disabled={saveHeartbeat.isPending}
                    onClick={() => saveHeartbeat.mutate(heartbeatFile)}
                  >
                    <Save className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>{t('automations.saveHeartbeat')}</span>
                  </button>
                </div>
              </div>
            )}
            <ErrorNotice error={heartbeat.error ?? heartbeatHistory.error ?? saveHeartbeat.error} />
          </div>
        </Card>

        <DreamSection
          items={dreamItems}
          availability={dreamAvailability}
          nextRun={dream.data?.pages[0]?.next_run_at}
          loading={dream.isPending}
          error={dream.error}
          hasMore={dream.hasNextPage}
          loadingMore={dream.isFetchingNextPage}
          onLoadMore={() => void dream.fetchNextPage()}
          timezone={timezone}
        />
      </div>

      {deleteTarget ? (
        <div className="fixed inset-0 z-40 flex items-center justify-center bg-black/35 p-4 backdrop-blur-[2px]" role="presentation">
          <div
            className="w-full max-w-[420px] space-y-4 rounded-2xl border border-[var(--border-strong)] bg-[var(--surface)] p-6 shadow-[var(--shadow-lg)]"
            role="dialog"
            aria-modal="true"
            aria-labelledby="delete-cron-title"
            onKeyDown={(event) => {
              if (event.key === 'Escape') setDeleteTarget(null)
            }}
          >
            <h2 id="delete-cron-title" className="m-0 text-[17px] font-semibold text-[var(--ink)]">{t('automations.deleteTitle')}</h2>
            <p className="m-0 text-[13.5px] leading-relaxed text-[var(--ink-secondary)]">{t('automations.deleteWarning', { name: deleteTarget.name })}</p>
            <div className="form-actions pt-1">
              <button type="button" className="secondary-button" onClick={() => setDeleteTarget(null)}>{t('common.cancel')}</button>
              <button
                type="button"
                className="danger-button"
                disabled={removeCron.isPending}
                autoFocus
                onClick={() => removeCron.mutate(deleteTarget.id)}
              >{t('automations.confirmDelete')}</button>
            </div>
          </div>
        </div>
      ) : null}
    </div>
  )
}

function DreamSection({
  items, availability, nextRun, loading, error, hasMore, loadingMore, onLoadMore, timezone,
}: {
  items: DreamItem[]
  availability?: { state: string; checked_at: string | null }
  nextRun?: string
  loading: boolean
  error: unknown
  hasMore: boolean
  loadingMore: boolean
  onLoadMore: () => void
  timezone: string
}): ReactNode {
  const { i18n, t } = useTranslation()
  const client = useQueryClient()
  const [expanded, setExpanded] = useState<string | null>(null)
  const details = useQuery({
    queryKey: ['dream-detail', expanded],
    queryFn: () => getDream(expanded as string),
    enabled: expanded !== null,
    refetchInterval: (query) => query.state.data?.status === 'pending' || query.state.data?.status === 'restoring' ? 5_000 : false,
    refetchIntervalInBackground: false,
  })
  const restore = useMutation({
    mutationFn: (id: string) => restoreDream(id),
    onSuccess: async (result, id) => {
      client.setQueryData(['dream-detail', id], result)
      await client.invalidateQueries({ queryKey: ['dream'] })
    },
  })
  const latest = items.reduce<DreamItem | undefined>((current, item) => (
    !current || Date.parse(item.started_at) > Date.parse(current.started_at) ? item : current
  ), undefined)
  return (
    <Card title={t('automations.dreamTitle')} description={t('automations.dreamDescription')}>
      <div className="space-y-4">
        {availability?.state === 'unchecked' ? <p className="form-notice" role="status">{t('admin.jevReason.unchecked')}</p> : null}
        {availability && availability.state !== 'available' && availability.state !== 'unchecked' ? (
          <p className="form-notice" role="status">
            <strong>{t('admin.dreamUnavailable')}</strong> {t(`admin.jevReason.${availability.state}`)}
          </p>
        ) : null}
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2 rounded-xl border border-[var(--border)] bg-[var(--sidebar)]/65 px-3.5 py-2.5 text-[13px] text-[var(--ink-secondary)]">
          <span>{t('automations.dreamSchedule', { timezone })}</span>
          <Link to="/memory" className="font-medium text-[var(--brand-ink)] hover:underline">{t('automations.dreamMemory')}</Link>
          {nextRun ? <span>{t('automations.dreamNextRun')} <Timestamp value={nextRun} timezone={timezone} language={i18n.resolvedLanguage} /></span> : null}
          {latest ? <span>{t('automations.dreamLastRun')} <Timestamp value={latest.finished_at ?? latest.started_at} timezone={timezone} language={i18n.resolvedLanguage} /></span> : null}
        </div>
        {loading ? <p className="page-status">{t('automations.dreamLoading')}</p> : null}
        {error ? <p className="field-help" role="status">{t('automations.dreamLoadError')}</p> : null}
        {!loading && !items.length && !error ? <p className="empty-card-copy">{t('automations.dreamEmpty')}</p> : null}
        <div className="divide-y divide-[var(--border)]">
          {items.map((item) => (
            <DreamHistoryRow
              key={item.id}
              item={item}
              detail={expanded === item.id ? details.data : undefined}
              detailLoading={expanded === item.id && details.isPending}
              detailError={expanded === item.id ? details.error : undefined}
              restoring={restore.isPending && restore.variables === item.id}
              restoreError={restore.isError && restore.variables === item.id ? restore.error : null}
              onToggle={() => setExpanded((current) => current === item.id ? null : item.id)}
              onRestore={() => restore.mutate(item.id)}
              timezone={timezone}
            />
          ))}
        </div>
        {hasMore ? (
          <div className="form-actions border-t border-[var(--border)] pt-4">
            <button className="secondary-button" disabled={loadingMore} onClick={onLoadMore}>{t('automations.loadMore')}</button>
          </div>
        ) : null}
      </div>
    </Card>
  )
}

function DreamHistoryRow({
  item, detail, detailLoading, detailError, restoring, restoreError, onToggle, onRestore, timezone,
}: {
  item: DreamItem
  detail?: DreamDetail
  detailLoading: boolean
  detailError: unknown
  restoring: boolean
  restoreError: unknown
  onToggle: () => void
  onRestore: () => void
  timezone: string
}): ReactNode {
  const { i18n, t } = useTranslation()
  const changed = detail?.before !== null && detail?.before !== undefined && detail?.after !== null && detail?.after !== undefined && detail.before !== detail.after
  const restoreConflict = restoreError instanceof ApiError && restoreError.status === 409
  return (
    <article className="automation-row space-y-3 py-4 first:pt-0 last:pb-0">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="automation-row-main space-y-1">
          <h3 className="m-0 flex items-center gap-2 font-normal">
            <StatusBadge tone={item.status === 'updated' ? 'success' : item.status === 'failed' ? 'danger' : 'neutral'}>
              {t(`automations.dreamStatus.${item.status}`)}
            </StatusBadge>
          </h3>
          <p className="m-0 font-mono text-[12.5px] text-[var(--ink-secondary)]">
            <Timestamp value={item.finished_at ?? item.started_at} timezone={timezone} language={i18n.resolvedLanguage} /> · {t('automations.dreamMessages', { count: item.message_count })}
          </p>
          {item.error ? <p className="form-error mt-1" role="alert">{t(dreamErrorKey(item.error))}</p> : null}
        </div>
        <div className="automation-row-actions flex flex-wrap items-center gap-2">
          <button className="secondary-button h-8 px-3 text-[12.5px]" type="button" onClick={onToggle}>{t('automations.dreamDetails')}</button>
          {detail && changed && item.status === 'updated' && !item.restored_at && !restoreConflict ? (
            <button className="secondary-button h-8 px-3 text-[12.5px]" type="button" disabled={restoring} onClick={onRestore}>
              <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{t('automations.dreamRestore')}</span>
            </button>
          ) : null}
        </div>
      </div>
      {detailLoading ? <p className="field-help">{t('automations.dreamLoading')}</p> : null}
      {detailError ? <p className="form-error" role="alert">{dreamApiErrorMessage(detailError, t)}</p> : null}
      {restoreError ? <p className="form-error" role="alert">{restoreApiErrorMessage(restoreError, t)}</p> : null}
      {detail ? (
        <div className="automation-dream-detail space-y-3 rounded-xl border border-[var(--border)] bg-[var(--sidebar)]/55 p-3.5">
          {changed ? (
            <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
              <details className="rounded-lg border border-[var(--border)] bg-[var(--surface)] p-3">
                <summary className="cursor-pointer text-[12.5px] font-semibold text-[var(--ink-secondary)]">{t('automations.dreamBefore')}</summary>
                <pre className="mb-0 mt-2 max-h-[280px] overflow-auto rounded-lg bg-[var(--sidebar)] p-2.5 text-[12px] leading-relaxed whitespace-pre-wrap">{detail.before}</pre>
              </details>
              <details className="rounded-lg border border-[var(--brand-border)] bg-[var(--surface)] p-3">
                <summary className="cursor-pointer text-[12.5px] font-semibold text-[var(--brand-ink)]">{t('automations.dreamAfter')}</summary>
                <pre className="mb-0 mt-2 max-h-[280px] overflow-auto rounded-lg bg-[var(--sidebar)] p-2.5 text-[12px] leading-relaxed whitespace-pre-wrap">{detail.after}</pre>
              </details>
            </div>
          ) : null}
          {detail.restored_at ? (
            <p className="m-0 text-[12.5px] text-[var(--ink-muted)]">
              {t('automations.dreamRestoredAt')} <Timestamp value={detail.restored_at} timezone={timezone} language={i18n.resolvedLanguage} />
            </p>
          ) : null}
        </div>
      ) : null}
    </article>
  )
}

function dreamErrorKey(code: string | null): string {
  if (!code) return 'automations.dreamError.processing_failed'
  if (code.startsWith('provider_')) return 'automations.dreamError.provider'
  switch (code) {
    case 'jev_not_configured':
    case 'jev_unreachable':
    case 'jev_unauthorized':
    case 'jev_invalid_response':
    case 'jev_unavailable':
    case 'jev_input_limit':
    case 'invalid_proposal':
    case 'memory_too_large':
    case 'workspace_file_changed':
    case 'processing_failed':
      return `automations.dreamError.${code}`
    default:
      return 'automations.dreamError.processing_failed'
  }
}

function dreamApiErrorMessage(error: unknown, t: ReturnType<typeof useTranslation>['t']): string {
  return t(dreamErrorKey(error instanceof ApiError ? error.code : null))
}

function restoreApiErrorMessage(error: unknown, t: ReturnType<typeof useTranslation>['t']): string {
  if (error instanceof ApiError && error.status === 409) return t('automations.dreamRestoreConflict')
  if (error instanceof ApiError && error.code !== 'request_failed') return t(dreamErrorKey(error.code))
  return t('automations.dreamRestoreError')
}

function CronForm({
  draft,
  pending,
  onChange,
  onCancel,
  onSubmit,
}: {
  draft: CronDraft
  pending: boolean
  onChange: (draft: CronDraft) => void
  onCancel: () => void
  onSubmit: (body: CronWrite) => void
}): ReactNode {
  const { t } = useTranslation()
  const submit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    onSubmit(cronWrite(draft))
  }
  return (
    <form className="form-grid automation-form" onSubmit={submit}>
      <label>{t('automations.name')}<input required value={draft.name} maxLength={120} onChange={(event) => onChange({ ...draft, name: event.target.value })} /></label>
      <label>
        {t('automations.scheduleType')}
        <select value={draft.kind} onChange={(event) => onChange({ ...draft, kind: event.target.value as ScheduleKind })}>
          <option value="every">{t('automations.every')}</option>
          <option value="cron">{t('automations.cron')}</option>
          <option value="at">{t('automations.once')}</option>
        </select>
      </label>
      <label className="full-row">{t('automations.task')}<textarea rows={5} required maxLength={32000} value={draft.message} onChange={(event) => onChange({ ...draft, message: event.target.value })} /></label>
      {draft.kind === 'every' ? (
        <label>{t('automations.everySeconds')}<input type="number" min="60" max="31536000" required value={draft.everySeconds} onChange={(event) => onChange({ ...draft, everySeconds: event.target.value })} /></label>
      ) : null}
      {draft.kind === 'cron' ? (
        <label>{t('automations.cronExpression')}<input required maxLength={256} value={draft.cronExpr} placeholder="0 9 * * 1-5" onChange={(event) => onChange({ ...draft, cronExpr: event.target.value })} /></label>
      ) : null}
      {draft.kind === 'at' ? (
        <label>{t('automations.runAt')}<input required maxLength={128} value={draft.at} placeholder="2026-09-03T10:00:00+08:00" onChange={(event) => onChange({ ...draft, at: event.target.value })} /></label>
      ) : null}
      {draft.kind !== 'every' ? (
        <label>{t('automations.timezone')}<input required maxLength={64} value={draft.timezone} onChange={(event) => onChange({ ...draft, timezone: event.target.value })} /></label>
      ) : null}
      <div className="form-actions full-row">
        <button type="button" className="secondary-button" disabled={pending} onClick={onCancel}>{t('common.cancel')}</button>
        <button className="primary-button" disabled={pending}>{draft.id ? t('automations.saveChanges') : t('automations.create')}</button>
      </div>
    </form>
  )
}

async function loadHeartbeatFile(): Promise<HeartbeatFile> {
  try {
    const file = await readTextFile(HEARTBEAT_PATH, 'server')
    return file
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) {
      return { content: HEARTBEAT_TEMPLATE, etag: null }
    }
    throw error
  }
}

async function heartbeatHistoryExists(userId: string): Promise<boolean> {
  try {
    await apiJson(`/api/sessions/${encodeURIComponent(userId)}/messages?limit=1`)
    return true
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return false
    throw error
  }
}

function emptyCronDraft(timezone: string): CronDraft {
  return {
    id: null,
    name: '',
    message: '',
    kind: 'every',
    everySeconds: '3600',
    cronExpr: '0 9 * * 1-5',
    at: '',
    timezone,
  }
}

function cronDraft(job: CronJob, fallbackTimezone: string): CronDraft {
  const draft = emptyCronDraft(fallbackTimezone)
  if (job.schedule.type === 'every') {
    return { ...draft, id: job.id, name: job.name, message: job.message, everySeconds: String(job.schedule.every_seconds) }
  }
  if (job.schedule.type === 'cron') {
    return { ...draft, id: job.id, name: job.name, message: job.message, kind: 'cron', cronExpr: job.schedule.cron_expr, timezone: job.schedule.tz }
  }
  return {
    ...draft,
    id: job.id,
    name: job.name,
    message: job.message,
    kind: 'at',
    at: instantInTimezone(job.schedule.at, job.schedule.tz),
    timezone: job.schedule.tz,
  }
}

function cronWrite(draft: CronDraft): CronWrite {
  const base = { name: draft.name, message: draft.message }
  if (draft.kind === 'every') return { ...base, every_seconds: Number(draft.everySeconds) }
  if (draft.kind === 'cron') return { ...base, cron_expr: draft.cronExpr, tz: draft.timezone }
  return { ...base, at: draft.at, tz: draft.timezone }
}

function userTimezone(user: User): string {
  return user.timezone
}

function ScheduleLabel({
  schedule,
  language,
  t,
}: {
  schedule: CronSchedule
  language?: string
  t: (key: string, options?: Record<string, unknown>) => string
}): ReactNode {
  if (schedule.type === 'every') return t('automations.everySchedule', { count: schedule.every_seconds })
  if (schedule.type === 'cron') return `${schedule.cron_expr} · ${schedule.tz}`
  return <><time dateTime={schedule.at}>{formatTimestamp(schedule.at, schedule.tz, language)}</time> · {schedule.tz}</>
}

function Timestamp({ value, timezone, language }: { value: string; timezone: string; language?: string }): ReactNode {
  return <time dateTime={value}>{formatTimestamp(value, timezone, language)}</time>
}

function formatTimestamp(value: string, timezone: string, language?: string): string {
  return new Intl.DateTimeFormat(language, {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    timeZoneName: 'short',
    timeZone: timezone,
  }).format(new Date(value))
}

function instantInTimezone(value: string, timezone: string): string {
  const instant = new Date(value)
  if (Number.isNaN(instant.getTime())) return value
  const parts = new Intl.DateTimeFormat('en-CA', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hourCycle: 'h23',
    timeZone: timezone,
  }).formatToParts(instant)
  const values = Object.fromEntries(parts.map((part) => [part.type, part.value]))
  const wallTime = Date.UTC(
    Number(values.year),
    Number(values.month) - 1,
    Number(values.day),
    Number(values.hour),
    Number(values.minute),
    Number(values.second),
  )
  const instantAtSecond = Math.floor(instant.getTime() / 1000) * 1000
  const offsetMinutes = Math.round((wallTime - instantAtSecond) / 60000)
  const offsetSign = offsetMinutes < 0 ? '-' : '+'
  const absoluteOffset = Math.abs(offsetMinutes)
  const offset = `${offsetSign}${String(Math.floor(absoluteOffset / 60)).padStart(2, '0')}:${String(absoluteOffset % 60).padStart(2, '0')}`
  const fraction = /\.\d+(?=Z|[+-]\d{2}:\d{2}$)/.exec(value)?.[0] ?? ''
  return `${values.year}-${values.month}-${values.day}T${values.hour}:${values.minute}:${values.second}${fraction}${offset}`
}
