import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  CheckCircle2,
  ExternalLink,
  KeyRound,
  Loader2,
  Power,
  Search,
  ShieldCheck,
  Trash2,
} from 'lucide-react'
import { type FormEvent, useMemo, useState, type ReactNode } from 'react'
import { useTranslation } from 'react-i18next'

import { apiJson, ApiError } from '../api/client'
import type { McpConnection, PluginCatalogItem, PluginEnableResult } from '../api/types'
import { useAuthenticatedUser } from '../auth/context'
import { ErrorNotice, StatusBadge } from '../components/Page'

type PluginStatusTone = 'success' | 'brand' | 'neutral' | 'warning'

const CATEGORY_TONES: Record<string, PluginStatusTone> = {
  browser_web: 'brand',
  productivity: 'success',
  developer: 'brand',
  collaboration: 'success',
  analytics: 'brand',
  crm: 'success',
  meetings: 'success',
  support: 'success',
  content: 'success',
  observability: 'brand',
  core: 'neutral',
  safety: 'warning',
}

export function PluginCatalogSection(): ReactNode {
  const { t } = useTranslation()
  const user = useAuthenticatedUser()
  const client = useQueryClient()
  const [category, setCategory] = useState('all')
  const [query, setQuery] = useState('')
  const [active, setActive] = useState<string | null>(null)

  const plugins = useQuery({
    queryKey: ['plugins', user.id],
    queryFn: ({ signal }) => apiJson<PluginCatalogItem[]>('/api/plugins', { signal }),
    staleTime: 15_000,
  })
  const catalog = useMemo(
    () => (Array.isArray(plugins.data) ? plugins.data : []),
    [plugins.data],
  )

  const categories = useMemo(() => {
    const seen = new Map<string, number>()
    for (const item of catalog) {
      seen.set(item.category, (seen.get(item.category) ?? 0) + 1)
    }
    return [...seen.entries()]
  }, [catalog])

  const visible = useMemo(() => {
    const needle = query.trim().toLowerCase()
    return catalog.filter((item) => {
      if (category !== 'all' && item.category !== category) return false
      if (!needle) return true
      return (
        item.display_name.toLowerCase().includes(needle) ||
        item.summary.toLowerCase().includes(needle) ||
        item.plugin_id.toLowerCase().includes(needle)
      )
    })
  }, [catalog, category, query])

  const onChanged = (): void => {
    void client.invalidateQueries({ queryKey: ['plugins', user.id] })
    void client.invalidateQueries({ queryKey: ['mcp-connections', user.id] })
    void client.invalidateQueries({ queryKey: ['capabilities', user.id] })
  }

  const activeItem = catalog.find((item) => item.plugin_id === active) ?? null

  return (
    <section className="space-y-3" data-testid="plugin-catalog">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 className="m-0 text-[15px] font-semibold text-[var(--ink)]">
          {t('plugins.builtInTitle')}
        </h2>
        <label className="relative inline-flex items-center">
          <Search className="pointer-events-none absolute left-2.5 h-3.5 w-3.5 text-[var(--ink-muted)]" aria-hidden="true" />
          <input
            className="h-9 w-56 rounded-xl border border-[var(--border-strong)] bg-[var(--surface)] pl-8 pr-3 text-[13px] text-[var(--ink)] outline-none focus:border-[var(--brand)]"
            placeholder={t('plugins.searchPlaceholder')}
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            aria-label={t('plugins.searchPlaceholder')}
          />
        </label>
      </div>

      <div className="flex flex-wrap gap-1.5" role="tablist" aria-label={t('plugins.categories')}>
        <button
          type="button"
          role="tab"
          aria-selected={category === 'all'}
          className={categoryTabClass(category === 'all')}
          onClick={() => setCategory('all')}
        >
          {t('plugins.categoryAll')}
        </button>
        {categories.map(([name, count]) => (
          <button
            key={name}
            type="button"
            role="tab"
            aria-selected={category === name}
            className={categoryTabClass(category === name)}
            onClick={() => setCategory(name)}
          >
            {t(`plugins.category.${name}`)} ({count})
          </button>
        ))}
      </div>

      <ErrorNotice error={plugins.error} />

      {plugins.isPending ? (
        <p className="page-status">{t('common.loading')}</p>
      ) : !visible.length ? (
        <p className="page-status">{t('plugins.empty')}</p>
      ) : (
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          {visible.map((item) => (
            <PluginCard key={item.plugin_id} item={item} onOpen={() => setActive(item.plugin_id)} />
          ))}
        </div>
      )}

      {activeItem ? (
        <PluginConfigModal item={activeItem} onClose={() => setActive(null)} onChanged={onChanged} />
      ) : null}
    </section>
  )
}

function categoryTabClass(active: boolean): string {
  return [
    'h-8 rounded-full border px-3 text-[12.5px] font-medium transition-colors',
    active
      ? 'border-[var(--brand)] bg-[var(--brand-soft)] text-[var(--brand-ink)]'
      : 'border-[var(--border-strong)] bg-[var(--surface)] text-[var(--ink-secondary)] hover:border-[var(--brand)]',
  ].join(' ')
}

function PluginCard({ item, onOpen }: { item: PluginCatalogItem; onOpen: () => void }): ReactNode {
  const { t } = useTranslation()
  return (
    <button
      type="button"
      onClick={onOpen}
      data-testid={`plugin-card-${item.plugin_id}`}
      className="flex h-full flex-col gap-2 rounded-2xl border border-[var(--border-strong)] bg-[var(--surface)] p-4 text-left shadow-[var(--shadow-sm)] transition-shadow hover:shadow-[var(--shadow-md)]"
    >
      <span className="flex items-center justify-between gap-2">
        <strong className="truncate text-[14px] font-semibold text-[var(--ink)]">{item.display_name}</strong>
        <StatusBadge tone={item.enabled ? 'success' : 'neutral'}>
          {t(item.enabled ? 'plugins.status.enabled' : `plugins.status.${item.status}`)}
        </StatusBadge>
      </span>
      <span className="line-clamp-2 text-[12.5px] leading-relaxed text-[var(--ink-secondary)]">{item.summary}</span>
      <span className="mt-auto flex flex-wrap items-center gap-1.5">
        <StatusBadge tone={CATEGORY_TONES[item.category] ?? 'neutral'}>
          {t(`plugins.category.${item.category}`)}
        </StatusBadge>
        {item.auth_kind !== 'none' ? (
          <StatusBadge tone="neutral">
            {item.auth_kind === 'oauth' ? t('plugins.auth.oauth') : t('plugins.auth.apiKey')}
          </StatusBadge>
        ) : (
          <StatusBadge tone="neutral">{t('plugins.auth.builtin')}</StatusBadge>
        )}
        {item.admin_only ? <StatusBadge tone="warning">{t('plugins.auth.adminOnly')}</StatusBadge> : null}
      </span>
    </button>
  )
}

function PluginConfigModal({
  item,
  onClose,
  onChanged,
}: {
  item: PluginCatalogItem
  onClose: () => void
  onChanged: () => void
}): ReactNode {
  const { t } = useTranslation()
  const user = useAuthenticatedUser()
  const [apiKey, setApiKey] = useState('')
  const [readOnly, setReadOnly] = useState(false)
  const [region, setRegion] = useState('')
  const [services, setServices] = useState<string[]>([])
  const [notice, setNotice] = useState('')
  const [busy, setBusy] = useState(false)

  const mutation = useMutation({
    mutationFn: async (): Promise<PluginEnableResult> => {
      if (item.kind === 'remote_mcp' && !item.installed) {
        const body: Record<string, unknown> = { enabled: true }
        if (apiKey.trim()) body.api_key = apiKey.trim()
        if (readOnly) body.read_only = true
        if (region) body.region = region
        if (item.plugin_id === 'google_workspace') {
          body.services = services.length ? services : undefined
        }
        const result = await apiJson<PluginEnableResult>(
          `/api/plugins/${item.plugin_id}/enable`,
          { method: 'POST', body: JSON.stringify(body) },
        )
        if (result.requires_login && result.connection_ids.length) {
          await startOAuth(result.connection_ids[0])
        }
        return result
      }
      if (item.installed) {
        if (item.kind === 'native' || item.kind === 'guardrail') {
          return apiJson<PluginEnableResult>(`/api/plugins/${item.plugin_id}`, {
            method: 'PATCH',
            body: JSON.stringify({ enabled: !item.enabled }),
          }) as Promise<PluginEnableResult>
        }
        return apiJson<PluginEnableResult>(`/api/plugins/${item.plugin_id}`, {
          method: 'PATCH',
          body: JSON.stringify({ enabled: !item.enabled }),
        }) as Promise<PluginEnableResult>
      }
      return apiJson<PluginEnableResult>(`/api/plugins/${item.plugin_id}/enable`, {
        method: 'POST',
        body: JSON.stringify({ enabled: true }),
      })
    },
    onSuccess: (result) => {
      setBusy(false)
      setNotice(
        result.requires_login
          ? t('plugins.enable.loginStarted')
          : t('plugins.enable.done', { name: item.display_name }),
      )
      onChanged()
    },
    onError: (error) => {
      setBusy(false)
      setNotice(error instanceof ApiError ? error.message : t('plugins.enable.failed'))
    },
  })

  const deleteMutation = useMutation({
    mutationFn: () =>
      apiJson<undefined>(`/api/plugins/${item.plugin_id}`, { method: 'DELETE' }),
    onSuccess: () => {
      setNotice(t('plugins.uninstalled', { name: item.display_name }))
      onChanged()
    },
    onError: (error) => {
      setNotice(error instanceof ApiError ? error.message : t('plugins.uninstallFailed'))
    },
  })

  async function startOAuth(connectionId: string): Promise<void> {
    const connection = await apiJson<McpConnection>(`/api/mcp/connections/${connectionId}`)
    const started = await apiJson<{ attempt_id: string }>(
      `/api/mcp/connections/${connectionId}/authorize`,
      { method: 'POST', body: JSON.stringify({ revision: connection.revision }) },
    )
    for (let attempt = 0; attempt < 30; attempt += 1) {
      const view = await apiJson<{ kind: string; url: string | null }>(
        `/api/mcp/authorizations/${started.attempt_id}`,
      )
      if (view.url) {
        window.open(view.url, '_blank', 'noopener,noreferrer')
        return
      }
      await new Promise((resolve) => setTimeout(resolve, 1000))
    }
  }

  const submit = (event: FormEvent): void => {
    event.preventDefault()
    setBusy(true)
    setNotice('')
    mutation.mutate()
  }

  const serviceOptions =
    item.plugin_id === 'google_workspace'
      ? item.options.find((option) => option.key === 'services')?.choices ?? []
      : []
  const regionOptions = item.options.find((option) => option.key === 'region')?.choices ?? []
  const needsApiKey =
    item.kind === 'remote_mcp' && !item.installed && item.auth_kind === 'static'
  const optionalApiKey =
    (item.kind === 'remote_mcp' && !item.installed && item.auth_kind === 'oauth') ||
    (item.kind === 'native' && (item.plugin_id === 'exa' || item.plugin_id === 'youdotcom') && !item.installed)

  return (
    <div
      className="fixed inset-0 z-40 flex items-center justify-center bg-black/35 p-4 backdrop-blur-[2px]"
      role="presentation"
      onClick={onClose}
    >
      <div
        className="max-h-[90dvh] w-full max-w-[480px] space-y-4 overflow-y-auto rounded-2xl border border-[var(--border-strong)] bg-[var(--surface)] p-5 shadow-[var(--shadow-lg)]"
        role="dialog"
        aria-modal="true"
        aria-labelledby="plugin-config-title"
        onClick={(event) => event.stopPropagation()}
        onKeyDown={(event) => {
          if (event.key === 'Escape') onClose()
        }}
        data-testid="plugin-config-modal"
      >
        <div className="flex items-start justify-between gap-3">
          <div>
            <h2 id="plugin-config-title" className="m-0 text-[16px] font-semibold text-[var(--ink)]">
              {item.display_name}
            </h2>
            <p className="m-0 mt-1 text-[12.5px] leading-relaxed text-[var(--ink-secondary)]">{item.summary}</p>
          </div>
          <StatusBadge tone={item.enabled ? 'success' : 'neutral'}>
            {t(item.enabled ? 'plugins.status.enabled' : `plugins.status.${item.status}`)}
          </StatusBadge>
        </div>

        {item.detail ? <p className="form-notice">{item.detail}</p> : null}
        {notice ? (
          <p className="form-notice" role="status">
            {notice}
          </p>
        ) : null}
        <ErrorNotice error={mutation.error ?? deleteMutation.error} />

        <form className="space-y-3" onSubmit={submit}>
          {item.plugin_id === 'google_workspace' && !item.installed ? (
            <fieldset className="space-y-1.5">
              <legend className="text-[13px] font-medium text-[var(--ink)]">{t('plugins.servicesLegend')}</legend>
              {serviceOptions.map((service) => (
                <label key={service} className="flex items-center gap-2 text-[13px] text-[var(--ink-secondary)]">
                  <input
                    type="checkbox"
                    checked={services.includes(service)}
                    onChange={(event) =>
                      setServices((current) =>
                        event.target.checked
                          ? [...current, service]
                          : current.filter((name) => name !== service),
                      )
                    }
                  />
                  {service}
                </label>
              ))}
            </fieldset>
          ) : null}

          {(needsApiKey || optionalApiKey) && !item.installed ? (
            <label className="block text-[13px] font-medium text-[var(--ink)]">
              {t('plugins.apiKeyLabel')}
              <input
                className="mt-1 w-full rounded-xl border border-[var(--border-strong)] bg-[var(--surface)] px-3 py-2 text-[13px] text-[var(--ink)] outline-none focus:border-[var(--brand)]"
                type="password"
                autoComplete="off"
                value={apiKey}
                onChange={(event) => setApiKey(event.target.value)}
                placeholder={t('plugins.apiKeyPlaceholder')}
              />
              <span className="mt-1 block text-[12px] font-normal text-[var(--ink-muted)]">
                {t('plugins.apiKeyHelp')}
              </span>
            </label>
          ) : null}

          {regionOptions.length && !item.installed ? (
            <label className="block text-[13px] font-medium text-[var(--ink)]">
              {t('plugins.regionLabel')}
              <select
                className="mt-1 w-full rounded-xl border border-[var(--border-strong)] bg-[var(--surface)] px-3 py-2 text-[13px] text-[var(--ink)]"
                value={region}
                onChange={(event) => setRegion(event.target.value)}
              >
                <option value="">—</option>
                {regionOptions.map((option) => (
                  <option key={option} value={option}>
                    {option}
                  </option>
                ))}
              </select>
            </label>
          ) : null}

          {item.options.some((option) => option.key === 'read_only') && !item.installed ? (
            <label className="toggle-field flex items-center gap-2 text-[13px] text-[var(--ink-secondary)]">
              <input
                type="checkbox"
                checked={readOnly}
                onChange={(event) => setReadOnly(event.target.checked)}
              />
              {t('plugins.readOnlyLabel')}
            </label>
          ) : null}

          <div className="form-actions flex flex-wrap items-center gap-2 pt-1">
            {item.plugin_id === 'planning' ? (
              <p className="m-0 text-[12.5px] text-[var(--ink-muted)]">{t('plugins.planningAlwaysOn')}</p>
            ) : item.admin_only ? (
              user.is_admin ? (
                <button
                  className="primary-button"
                  disabled={busy || mutation.isPending}
                  type="submit"
                >
                  {item.enabled ? t('plugins.disableAction') : t('plugins.enableAction')}
                </button>
              ) : (
                <p className="m-0 text-[12.5px] text-[var(--ink-muted)]">{t('plugins.adminManagedHint')}</p>
              )
            ) : item.installed ? (
              <>
                <button
                  className={item.enabled ? 'secondary-button' : 'primary-button'}
                  disabled={busy || mutation.isPending}
                  type="submit"
                >
                  <Power className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>{item.enabled ? t('plugins.disableAction') : t('plugins.enableAction')}</span>
                </button>
                {item.kind !== 'native' || item.plugin_id !== 'browser' ? (
                  <button
                    className="danger-link inline-flex items-center gap-1"
                    disabled={deleteMutation.isPending}
                    type="button"
                    onClick={() => deleteMutation.mutate()}
                  >
                    <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>{t('common.delete')}</span>
                  </button>
                ) : null}
              </>
            ) : item.kind === 'remote_mcp' && item.auth_kind === 'oauth' ? (
              <button className="primary-button" disabled={busy || mutation.isPending} type="submit">
                {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" /> : <ShieldCheck className="h-3.5 w-3.5" aria-hidden="true" />}
                <span>{t('plugins.enableAndLogin')}</span>
              </button>
            ) : (
              <button
                className="primary-button"
                disabled={busy || mutation.isPending || (needsApiKey && !apiKey.trim())}
                type="submit"
              >
                <KeyRound className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{t('plugins.enableAction')}</span>
              </button>
            )}
            {item.kind === 'remote_mcp' && item.installed && item.connection_ids.length ? (
              <p className="m-0 text-[12px] text-[var(--ink-muted)]">
                <ExternalLink className="mr-1 inline h-3 w-3" aria-hidden="true" />
                {t('plugins.manageInConnections')}
              </p>
            ) : null}
          </div>
        </form>

        {item.plugin_id === 'browser' ? (
          <p className="m-0 text-[12.5px] leading-relaxed text-[var(--ink-muted)]">
            {t('plugins.browserHint')}
          </p>
        ) : null}
        {item.kind === 'native' && (item.plugin_id === 'exa' || item.plugin_id === 'youdotcom') && item.installed && !item.enabled ? (
          <p className="m-0 text-[12.5px] text-[var(--ink-muted)]">
            <CheckCircle2 className="mr-1 inline h-3.5 w-3.5" aria-hidden="true" />
            {t('plugins.reenableHint')}
          </p>
        ) : null}
      </div>
    </div>
  )
}