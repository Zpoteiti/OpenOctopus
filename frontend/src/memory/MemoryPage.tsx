import { BookMarked, Check, FilePlus2, FileText, RefreshCw, Save, Sparkles, Trash2 } from 'lucide-react'
import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { useTranslation } from 'react-i18next'

import { ApiError, apiJson } from '../api/client'
import { Card, ErrorNotice, PageHeader } from '../components/Page'
import { cn } from '../ui/cn'
import { readTextFile, saveTextFile } from '../workspace/api'

interface Note { path: string; content: string; version: string | null }
interface Page { paths: string[]; next_offset: number | null }

export function MemoryPage(): ReactNode {
  const { t } = useTranslation()
  const [paths, setPaths] = useState<string[]>([])
  const [nextOffset, setNextOffset] = useState<number | null>(null)
  const [note, setNote] = useState<Note | null>(null)
  const [content, setContent] = useState('')
  const [newPath, setNewPath] = useState('')
  const [busy, setBusy] = useState(true)
  const [error, setError] = useState<unknown>(null)
  const [saved, setSaved] = useState(false)
  const [personaOpen, setPersonaOpen] = useState(false)
  const request = useRef(0)
  const url = (path: string) => `/api/memory/${encodeURIComponent(path)}`

  const load = useCallback((path: string) => {
    const id = ++request.current
    return Promise.all([
      apiJson<Page>('/api/memory'), apiJson<Note>(url(path)),
    ]).then(([page, selected]) => {
      if (id !== request.current) return
      setPaths(page.paths); setNextOffset(page.next_offset)
      setNote(selected); setContent(selected.content)
    }).catch((failure: unknown) => {
      if (id === request.current) setError(failure)
    }).finally(() => {
      if (id === request.current) setBusy(false)
    })
  }, [])

  useEffect(() => { void load('MEMORY.md'); return () => { request.current += 1 } }, [load])

  async function open(path: string) {
    setBusy(true); setError(null); setSaved(false)
    await load(path)
  }

  async function save() {
    if (!note) return
    setBusy(true); setError(null); setSaved(false)
    try {
      const updated = await apiJson<Note>(url(note.path), {
        method: 'PUT', body: JSON.stringify({ content, expected_version: note.version }),
      })
      setNote(updated); setSaved(true)
      setPaths((current) => [...new Set([...current, updated.path])].sort())
    } catch (failure) {
      setError(failure)
    } finally { setBusy(false) }
  }

  async function remove() {
    if (!note?.version) return
    setBusy(true); setError(null); setSaved(false)
    try {
      await apiJson(`${url(note.path)}?expected_version=${encodeURIComponent(note.version)}`, { method: 'DELETE' })
      await load('MEMORY.md')
    } catch (failure) {
      setError(failure)
    } finally { setBusy(false) }
  }

  async function more() {
    if (nextOffset === null) return
    setBusy(true); setError(null)
    try {
      const page = await apiJson<Page>(`/api/memory?offset=${nextOffset}`)
      setPaths((current) => [...new Set([...current, ...page.paths])]); setNextOffset(page.next_offset)
    } catch (failure) { setError(failure) }
    finally { setBusy(false) }
  }

  const allPaths = [...new Set(['MEMORY.md', ...paths])]

  return (
    <div className="page-scroll">
      <PageHeader
        eyebrow={t('nav.memory')}
        title={t('memory.title')}
        description={t('memory.description')}
        actions={(
          <button
            type="button"
            className={cn(
              'secondary-button h-9 px-3.5 text-[13px]',
              personaOpen && 'border-[var(--brand-border)] bg-[var(--brand-soft)] text-[var(--brand-ink)]',
            )}
            aria-pressed={personaOpen}
            onClick={() => setPersonaOpen((current) => !current)}
          >
            <Sparkles className="h-4 w-4" aria-hidden="true" />
            <span>{t('memory.persona')}</span>
          </button>
        )}
      />

      <div className="mx-auto max-w-[980px] space-y-4">
        {personaOpen ? <PersonaEditor onClose={() => setPersonaOpen(false)} /> : null}

        {error != null ? (
          <p className="form-error" role="alert">
            {error instanceof ApiError && error.status === 409
              ? t('memory.conflict')
              : error instanceof Error
                ? error.message
                : t('memory.failed')}
          </p>
        ) : null}

        {saved ? (
          <p
            className="flex items-center gap-2 rounded-xl border border-[var(--brand-border)] bg-[var(--brand-soft)] px-3.5 py-2.5 text-[13px] font-medium text-[var(--brand-ink)]"
            role="status"
          >
            <Check className="h-4 w-4 shrink-0" aria-hidden="true" />
            <span>{t('memory.saved')}</span>
          </p>
        ) : null}

        <div className="grid min-h-[420px] grid-cols-1 overflow-hidden rounded-2xl border border-[var(--border)] bg-[var(--surface)] shadow-[var(--shadow-sm)] lg:min-h-[580px] lg:grid-cols-[260px_minmax(0,1fr)]">
          {/* Left notes list rail */}
          <aside className="flex flex-col border-b border-[var(--border)] bg-[var(--sidebar)] lg:border-b-0 lg:border-r">
            <div className="border-b border-[var(--border)] px-4 py-3">
              <h2 className="m-0 text-[12px] font-semibold uppercase tracking-[0.06em] text-[var(--ink-muted)]">
                {t('memory.notes')}
              </h2>
            </div>

            <nav className="flex flex-1 gap-1.5 overflow-x-auto p-2.5 lg:block lg:space-y-1 lg:overflow-y-auto" aria-label={t('memory.notes')}>
              {allPaths.map((path) => {
                const isActive = note?.path === path
                const isPrimary = path === 'MEMORY.md'
                return (
                  <button
                    key={path}
                    type="button"
                    disabled={busy}
                    aria-current={isActive ? 'page' : undefined}
                    onClick={() => void open(path)}
                    className={cn(
                      'flex shrink-0 items-center gap-2.5 rounded-xl px-3 py-2 text-left text-[13px] font-medium transition-colors disabled:opacity-50 lg:w-full',
                      isActive
                        ? 'bg-[var(--surface)] text-[var(--ink)] shadow-[var(--shadow-sm)] ring-1 ring-[var(--border)]'
                        : 'text-[var(--ink-secondary)] hover:bg-[var(--surface-hover)] hover:text-[var(--ink)]',
                    )}
                  >
                    {isPrimary ? (
                      <BookMarked className="h-4 w-4 shrink-0 text-[var(--brand-ink)]" aria-hidden="true" />
                    ) : (
                      <FileText className="h-4 w-4 shrink-0 text-[var(--ink-muted)]" aria-hidden="true" />
                    )}
                    <span className="min-w-0 flex-1 truncate font-mono text-[12.5px]">{path}</span>
                  </button>
                )
              })}

              {nextOffset !== null ? (
                <button
                  type="button"
                  className="secondary-button mt-2 w-full"
                  disabled={busy}
                  onClick={() => void more()}
                >
                  {t('memory.more')}
                </button>
              ) : null}
            </nav>

            <form
              className="space-y-2 border-t border-[var(--border)] p-3"
              onSubmit={(event) => {
                event.preventDefault()
                if (newPath.trim()) void open(newPath.trim())
              }}
            >
              <label className="block space-y-1.5 text-[12px] font-medium text-[var(--ink-secondary)]">
                <span>{t('memory.newPath')}</span>
                <input
                  value={newPath}
                  disabled={busy}
                  onChange={(event) => setNewPath(event.target.value)}
                  placeholder="topics/preferences.md"
                  className="h-9 w-full rounded-lg border border-[var(--border-strong)] bg-[var(--field)] px-2.5 font-mono text-[12.5px] text-[var(--ink)] outline-none focus:border-[var(--brand)] focus:ring-3 focus:ring-[var(--brand-soft)]"
                />
              </label>
              <button
                type="submit"
                className="secondary-button h-8 w-full text-[12.5px]"
                disabled={busy || !newPath.trim()}
              >
                <FilePlus2 className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{t('memory.open')}</span>
              </button>
            </form>
          </aside>

          {/* Right studio editor */}
          <section className="flex min-w-0 flex-col bg-[var(--surface)]">
            {note ? (
              <>
                <header className="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--border)] px-3.5 py-3 sm:px-5 sm:py-3.5">
                  <div className="flex min-w-0 items-center gap-2">
                    <h2 className="m-0 truncate font-mono text-[14px] font-semibold text-[var(--ink)]">
                      {note.path}
                    </h2>
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    <button
                      type="button"
                      className="secondary-button h-8 px-3 text-[12.5px]"
                      disabled={busy}
                      onClick={() => void open(note.path)}
                    >
                      <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>{t('memory.reload')}</span>
                    </button>
                    <button
                      type="button"
                      className="danger-button h-8 px-3 text-[12.5px]"
                      disabled={busy || !note.version}
                      onClick={() => void remove()}
                    >
                      <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>{t('memory.delete')}</span>
                    </button>
                    <button
                      type="button"
                      className="primary-button h-8 px-3.5 text-[12.5px]"
                      disabled={busy}
                      onClick={() => void save()}
                    >
                      <Save className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>{t('memory.save')}</span>
                    </button>
                  </div>
                </header>

                <div className="flex flex-1 flex-col p-3.5 sm:p-5">
                  <label className="flex flex-1 flex-col gap-2">
                    <span className="sr-only">{t('memory.content')}</span>
                    <textarea
                      aria-label={t('memory.content')}
                      rows={20}
                      maxLength={65536}
                      value={content}
                      disabled={busy}
                      onChange={(event) => { setContent(event.target.value); setSaved(false) }}
                      className="min-h-[260px] w-full flex-1 resize-y rounded-xl border border-[var(--border)] bg-[var(--canvas)] p-3.5 font-mono text-[16px] leading-[1.7] text-[var(--ink)] outline-none transition focus:border-[var(--brand)] focus:ring-3 focus:ring-[var(--brand-soft)] sm:min-h-[380px] sm:p-4 sm:text-[13.5px] lg:min-h-[440px]"
                    />
                  </label>
                </div>
              </>
            ) : (
              <div className="flex flex-1 items-center justify-center p-10 text-[13.5px] text-[var(--ink-muted)]">
                {t('common.loading')}
              </div>
            )}
          </section>
        </div>
      </div>
    </div>
  )
}

function PersonaEditor({ onClose }: { onClose: () => void }): ReactNode {
  const { t } = useTranslation()
  const [content, setContent] = useState('')
  const [etag, setEtag] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const [saved, setSaved] = useState(false)
  const request = useRef(0)

  const load = useCallback((): Promise<void> => {
    const id = ++request.current
    return readTextFile('SOUL.md', 'server')
      .then((file) => {
        if (id !== request.current) return
        setContent(file.content)
        setEtag(file.etag)
        setError(null)
        setSaved(false)
      })
      .catch((caught: unknown) => {
        if (id !== request.current) return
        if (caught instanceof ApiError && caught.status === 404) {
          setContent('')
          setEtag(null)
          return
        }
        setError(caught)
      })
      .finally(() => {
        if (id === request.current) setLoading(false)
      })
  }, [])

  useEffect(() => {
    void load()
    return () => { request.current += 1 }
  }, [load])

  async function save(): Promise<void> {
    setSaving(true)
    setError(null)
    setSaved(false)
    try {
      const result = await saveTextFile('SOUL.md', 'server', content, etag)
      setEtag(result.etag)
      setSaved(true)
    } catch (caught) {
      setError(caught)
    } finally {
      setSaving(false)
    }
  }

  return (
    <Card
      title={t('memory.persona')}
      description={t('memory.personaDescription')}
      actions={(
        <button type="button" className="secondary-button h-8 px-3 text-[12.5px]" onClick={onClose}>
          {t('common.close')}
        </button>
      )}
    >
      <div className="space-y-3">
        <ErrorNotice error={error} />
        {saved ? (
          <p className="flex items-center gap-2 rounded-xl border border-[var(--brand-border)] bg-[var(--brand-soft)] px-3.5 py-2.5 text-[13px] font-medium text-[var(--brand-ink)]" role="status">
            <Check className="h-4 w-4 shrink-0" aria-hidden="true" />
            <span>{t('memory.personaSaved')}</span>
          </p>
        ) : null}
        {loading ? (
          <p className="page-status">{t('common.loading')}</p>
        ) : (
          <>
            <label className="block space-y-1.5">
              <span className="sr-only">{t('memory.persona')}</span>
              <textarea
                aria-label={t('memory.persona')}
                rows={12}
                maxLength={65536}
                value={content}
                onChange={(event) => { setContent(event.target.value); setSaved(false) }}
                className="min-h-[220px] w-full resize-y rounded-xl border border-[var(--border-strong)] bg-[var(--field)] p-3.5 font-mono text-[16px] leading-[1.7] text-[var(--ink)] outline-none focus:border-[var(--brand)] focus:ring-3 focus:ring-[var(--brand-soft)] sm:text-[13.5px]"
              />
            </label>
            <div className="flex flex-wrap items-center justify-end gap-2">
              <button
                type="button"
                className="secondary-button h-8 px-3 text-[12.5px]"
                disabled={loading || saving}
                onClick={() => { setLoading(true); void load() }}
              >
                <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{t('memory.personaReload')}</span>
              </button>
              <button
                type="button"
                className="primary-button h-8 px-3.5 text-[12.5px]"
                disabled={loading || saving}
                onClick={() => void save()}
              >
                <Save className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{t('memory.save')}</span>
              </button>
            </div>
          </>
        )}
      </div>
    </Card>
  )
}
