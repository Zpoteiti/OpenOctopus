import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  CheckCircle2,
  ChevronRight,
  ExternalLink,
  KeyRound,
  Pencil,
  Plug,
  Plus,
  Power,
  RefreshCw,
  ShieldCheck,
  Trash2,
  Unplug,
} from 'lucide-react'
import { type FormEvent, type ReactNode, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useParams } from 'react-router-dom'

import { apiJson } from '../api/client'
import type { components } from '../api/openapi'
import type { ConnectionAuth, Device, McpConnection, ServerMcpServerConfig } from '../api/types'
import { useAuthenticatedUser } from '../auth/context'
import { Card, ErrorNotice, PageHeader, StatusBadge } from '../components/Page'
import { cn } from '../ui/cn'
import { PluginCatalogSection } from './PluginCatalog'
import { SkillsPanel } from './SkillsPanel'

type McpConnectionGrant = components['schemas']['McpConnectionGrantResponse']
type GrantSubjectKind = components['schemas']['GrantSubjectKind']

export type { McpConnection } from '../api/types'

type SecretAction = 'keep' | 'replace' | 'clear'
type ConnectionDraft = Pick<McpConnection, 'config' | 'auth' | 'enabled' | 'device_id'> & {
  personal_server?: boolean
  credential_values?: Record<string, string>
  client_secret?: { action: SecretAction; values?: Record<string, string> }
}

export function ConnectionsPage({ initialSite = 'all' }: { initialSite?: string }): ReactNode {
  const user = useAuthenticatedUser()
  const { name } = useParams()
  return <Connections key={`${user.id}:${name ?? ''}`} initialSite={initialSite} deviceName={name} />
}

type CenterTab = 'plugins' | 'skills'

function Connections({ initialSite, deviceName }: { initialSite: string; deviceName?: string }): ReactNode {
  const { t } = useTranslation()
  const user = useAuthenticatedUser()
  const client = useQueryClient()
  const key = ['mcp-connections', user.id]
  const [site, setSite] = useState(initialSite)
  const [tab, setTab] = useState<CenterTab>('plugins')
  const [editing, setEditing] = useState<McpConnection | 'new' | null>(null)
  const connections = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => apiJson<McpConnection[]>('/api/mcp/connections', { signal }),
    refetchInterval: (query) => query.state.data?.some((item) => !!item.attempt_id || item.clear_pending) ? 1500 : 5000,
  })
  const devices = useQuery({ queryKey: ['devices', user.id], queryFn: ({ signal }) => apiJson<Device[]>('/api/devices', { signal }) })
  const save = useMutation({
    mutationFn: (draft: ConnectionDraft) => apiJson<McpConnection>(editing && editing !== 'new' ? `/api/mcp/connections/${editing.id}` : '/api/mcp/connections', {
      method: editing && editing !== 'new' ? 'PUT' : 'POST',
      body: JSON.stringify({ ...draft, ...(editing && editing !== 'new' ? { revision: editing.revision } : {}) }),
    }),
    onSuccess: () => { setEditing(null); void client.invalidateQueries({ queryKey: key }) },
  })
  const scopedDevices = deviceName ? devices.data?.filter((device) => device.name === deviceName) ?? [] : devices.data ?? []
  const visible = connections.data?.filter((row) => deviceName ? row.device_id === scopedDevices[0]?.id : site === 'all' || (site === 'server' ? !row.device_id : !!row.device_id)) ?? []

  const showTabs = !deviceName
  const skillsTab = showTabs && tab === 'skills'

  return (
    <div className="page-scroll">
      <PageHeader
        eyebrow="MCP"
        title={
          deviceName
            ? `${t('connections.title')} · ${deviceName}`
            : t('plugins.pageTitle')
        }
        description={skillsTab ? t('skills.pageDescription') : t('connections.description')}
        actions={skillsTab ? undefined : (
          <button
            className="primary-button"
            disabled={!!deviceName && !scopedDevices.length}
            onClick={() => setEditing('new')}
          >
            <Plus className="h-4 w-4" aria-hidden="true" />
            <span>{t('connections.add')}</span>
          </button>
        )}
      />

      {showTabs ? (
        <div
          className="mx-auto mb-5 flex max-w-[980px] items-center gap-1.5 border-b border-[var(--border)]"
          role="tablist"
          aria-label={t('connections.centerTabs')}
        >
          {(['plugins', 'skills'] as const).map((value) => (
            <button
              key={value}
              type="button"
              role="tab"
              aria-selected={tab === value}
              className={cn(
                '-mb-px rounded-t-xl border border-b-0 px-3.5 py-2 text-[13px] font-medium transition-colors',
                tab === value
                  ? 'border-[var(--border)] bg-[var(--surface)] text-[var(--ink)]'
                  : 'border-transparent text-[var(--ink-muted)] hover:text-[var(--ink)]',
              )}
              onClick={() => setTab(value)}
            >
              {value === 'plugins' ? t('connections.tabPlugins') : t('connections.tabSkills')}
            </button>
          ))}
        </div>
      ) : null}

      {skillsTab ? (
        <div className="settings-stack">
          <SkillsPanel />
        </div>
      ) : (
      <div className="settings-stack">
        {!deviceName ? <PluginCatalogSection /> : null}

        {!deviceName ? (
          <div className="flex flex-wrap items-center justify-between gap-3">
            <label className="inline-flex items-center gap-2.5 text-[13px] font-medium text-[var(--ink-secondary)]">
              <span>{t('connections.site')}</span>
              <select
                className="h-9 rounded-xl border border-[var(--border-strong)] bg-[var(--surface)] px-3 text-[13.5px] font-medium text-[var(--ink)] shadow-[var(--shadow-sm)] outline-none focus:border-[var(--brand)]"
                value={site}
                onChange={(event) => setSite(event.target.value)}
              >
                <option value="all">{t('connections.allSites')}</option>
                <option value="server">Server</option>
                <option value="device">Device</option>
              </select>
            </label>
          </div>
        ) : null}

        <ErrorNotice error={connections.error ?? devices.error ?? save.error} />

        {editing ? (
          <Card title={t(editing === 'new' ? 'connections.add' : 'common.edit')}>
            <ConnectionForm
              key={editing === 'new' ? 'new' : `${editing.id}:${editing.revision}`}
              value={editing === 'new' ? undefined : editing}
              devices={scopedDevices}
              admin={user.is_admin && !deviceName}
              lockedDevice={!!deviceName}
              pending={save.isPending}
              onCancel={() => setEditing(null)}
              onSave={(draft) => save.mutate(draft)}
            />
          </Card>
        ) : null}

        {connections.isPending ? (
          <p className="page-status">{t('common.loading')}</p>
        ) : !visible.length ? (
          <div className="flex flex-col items-center justify-center rounded-2xl border border-dashed border-[var(--border-strong)] bg-[var(--surface)]/50 px-6 py-14 text-center">
            <Plug className="mb-3 h-7 w-7 text-[var(--ink-muted)] opacity-50" strokeWidth={1.5} aria-hidden="true" />
            <p className="m-0 text-[14px] text-[var(--ink-muted)]">{t('connections.empty')}</p>
          </div>
        ) : null}

        {visible.map((row) => (
          <ConnectionCard
            key={row.id}
            row={row}
            deviceName={devices.data?.find((device) => device.id === row.device_id)?.name}
            onEdit={() => setEditing(row)}
            onChanged={() => void client.invalidateQueries({ queryKey: key })}
          />
        ))}
      </div>
      )}
    </div>
  )
}

function ConnectionCard({
  row,
  deviceName,
  onEdit,
  onChanged,
}: {
  row: McpConnection
  deviceName?: string
  onEdit: () => void
  onChanged: () => void
}): ReactNode {
  const { t } = useTranslation()
  const user = useAuthenticatedUser()
  const [credentials, setCredentials] = useState(false)
  const [confirmDelete, setConfirmDelete] = useState(false)
  const [attempt, setAttempt] = useState<string | null>(null)
  const [notice, setNotice] = useState('')
  const attemptId = row.attempt_id ?? attempt
  const authorization = useQuery({
    queryKey: ['mcp-authorization', user.id, row.id, attemptId],
    queryFn: ({ signal }) => apiJson<{ kind: 'oauth' | 'browser'; url: string | null }>(`/api/mcp/authorizations/${attemptId}`, { signal }),
    enabled: !row.device_id && !!attemptId && row.authorization !== 'authorized',
    retry: false,
    refetchInterval: (query) => query.state.error || query.state.data?.url ? false : 1000,
  })
  const action = useMutation({
    mutationFn: ({ path, method = 'POST', data = {} }: { path: string; method?: string; data?: object }) => (
      apiJson<{ attempt_id?: string; provider_revocation?: string } | undefined>(`/api/mcp/connections/${row.id}${path}`, {
        method,
        body: JSON.stringify({ revision: row.revision, ...data }),
      })
    ),
    onSuccess: (result) => {
      setAttempt(result?.attempt_id ?? null)
      setCredentials(false)
      setConfirmDelete(false)
      setNotice(result?.provider_revocation ? t(`connections.revocation.${result.provider_revocation}`) : '')
      onChanged()
    },
  })
  const browserReply = useMutation({
    mutationFn: (accepted: boolean) => apiJson(`/api/mcp/authorizations/${attemptId}/reply`, {
      method: 'POST',
      body: JSON.stringify({ accepted }),
    }),
    onSuccess: onChanged,
  })
  const busy = action.isPending

  const siteLabel = row.device_id
    ? (deviceName ?? 'Device')
    : row.scope === 'personal_server'
      ? t('connections.personalServerSite')
      : t('connections.orgServerSite')

  return (
    <Card
      title={row.name}
      description={`${siteLabel} · ${row.config.transport}`}
      actions={row.can_manage ? (
        <button className="secondary-button h-8 px-3 text-[12.5px]" onClick={onEdit}>
          <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
          <span>{t('common.edit')}</span>
        </button>
      ) : undefined}
    >
      <div className="space-y-4">
        <div className="flex flex-wrap items-center gap-2">
          <StatusBadge tone={row.enabled ? 'success' : 'neutral'}>
            {t(row.enabled ? 'connections.enabled' : 'connections.disabled')}
          </StatusBadge>
          <StatusBadge tone={row.authorization === 'authorized' ? 'brand' : 'neutral'}>
            {t(`connections.authorization.${row.authorization}`)}
          </StatusBadge>
          <StatusBadge tone={row.availability === 'ready' ? 'success' : 'neutral'}>
            {t(`connections.availability.${row.availability}`)}
          </StatusBadge>
          {row.capabilities.length ? (
            <StatusBadge tone="neutral">
              {t('connections.capabilityCount', {
                count: row.capabilities.filter((capability) => capability.surface === 'tool').length,
              })}
            </StatusBadge>
          ) : null}
          <span className="ml-auto text-[12.5px] font-medium text-[var(--ink-secondary)]">
            {t(row.auth.ownership === 'shared' ? 'connections.shared' : 'connections.personal')}
          </span>
        </div>

        {(row.runtime || row.checked_at) ? (
          <div className="flex flex-wrap gap-x-5 gap-y-1 text-[12.5px] text-[var(--ink-muted)]">
            {row.runtime ? (
              <span>
                {t('connections.runtime', {
                  active: row.runtime.active_sessions,
                  idle: row.runtime.idle_sessions,
                  closing: row.runtime.closing_sessions,
                  calls: row.runtime.active_calls,
                })}
              </span>
            ) : null}
            {row.checked_at ? (
              <span>{t('connections.lastCheck')}: {new Date(row.checked_at).toLocaleString()}</span>
            ) : null}
          </div>
        ) : null}

        <ErrorNotice error={action.error ?? (row.error ? new Error(row.error) : null)} />

        {notice ? <p className="form-notice" role="status">{notice}</p> : null}
        {row.clear_pending ? <p className="form-notice" role="status">{t('connections.revocation.pending')}</p> : null}
        {!row.clear_pending && row.provider_revocation ? (
          <p className="form-notice" role="status">{t(`connections.revocation.${row.provider_revocation}`)}</p>
        ) : null}

        {/* Muse-inspired high-trust authorization confirmation strip when an auth attempt is active */}
        {row.attempt_id && row.can_authorize ? (
          <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[var(--brand-border)] bg-[var(--brand-soft)]/55 p-3.5">
            <div className="flex items-center gap-2.5 text-[13.5px] text-[var(--ink)]">
              <ShieldCheck className="h-4.5 w-4.5 shrink-0 text-[var(--brand-ink)]" aria-hidden="true" />
              {row.device_id ? (
                <p className="m-0">{t('connections.finishOnDevice', { name: deviceName })}</p>
              ) : authorization.data?.url ? (
                <a
                  className="primary-button h-8 px-3 text-[12.5px]"
                  href={authorization.data.url}
                  target="_blank"
                  rel="noreferrer noopener"
                >
                  <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>{t('connections.continueLogin')}</span>
                </a>
              ) : (
                <p className="m-0" role="status">{t('connections.preparingLogin')}</p>
              )}
            </div>
            <div className="flex flex-wrap items-center gap-2">
              {authorization.data?.kind === 'browser' ? (
                <button
                  className="primary-button h-8 px-3 text-[12.5px]"
                  disabled={browserReply.isPending}
                  onClick={() => browserReply.mutate(true)}
                >
                  <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>{t('connections.finishBrowser')}</span>
                </button>
              ) : null}
              <button
                className="secondary-button h-8 px-3 text-[12.5px]"
                onClick={() => action.mutate({ path: '/authorization', method: 'DELETE' })}
              >
                {t('common.cancel')}
              </button>
            </div>
          </div>
        ) : null}

        {/* Action row */}
        <div className="danger-actions">
          {row.auth.method === 'oauth' && row.can_authorize ? (
            <button
              className="primary-button h-8 px-3 text-[12.5px]"
              disabled={busy || row.availability === 'offline' || row.authorization === 'authorizing'}
              onClick={() => action.mutate({ path: '/authorize' })}
            >
              <ShieldCheck className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{t(row.authorization === 'authorized' ? 'connections.reauthorize' : 'connections.authorize')}</span>
            </button>
          ) : null}

          {row.auth.method === 'static' && row.can_authorize ? (
            <button
              className="secondary-button h-8 px-3 text-[12.5px]"
              disabled={busy}
              onClick={() => setCredentials(!credentials)}
            >
              <KeyRound className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{t('connections.credentials')}</span>
            </button>
          ) : null}

          <button
            className="secondary-button h-8 px-3 text-[12.5px]"
            disabled={busy || row.availability === 'offline' || row.authorization === 'login_required' || row.authorization === 'authorizing'}
            onClick={() => action.mutate({ path: '/check' })}
          >
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            <span>{t('connections.check')}</span>
          </button>

          {row.can_manage ? (
            <button
              className="secondary-button h-8 px-3 text-[12.5px]"
              disabled={busy}
              onClick={() => action.mutate({
                path: '',
                method: 'PUT',
                data: {
                  config: row.config,
                  auth: row.auth,
                  device_id: row.device_id,
                  enabled: !row.enabled,
                  ...(row.scope === 'personal_server' ? { personal_server: true } : {}),
                },
              })}
            >
              <Power className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{t(row.enabled ? 'connections.disable' : 'connections.enable')}</span>
            </button>
          ) : null}

          {(row.authorization === 'authorized' || (row.authorization === 'not_required' && row.availability === 'ready')) && row.can_authorize ? (
            <button
              className="secondary-button h-8 px-3 text-[12.5px]"
              disabled={busy}
              onClick={() => action.mutate({ path: '/disconnect' })}
            >
              <Unplug className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{t('connections.disconnect')}</span>
            </button>
          ) : null}

          {row.can_manage ? (
            <button
              className="danger-link ml-auto inline-flex items-center gap-1"
              disabled={busy}
              onClick={() => setConfirmDelete(true)}
            >
              <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{t('common.delete')}</span>
            </button>
          ) : null}
        </div>

        {confirmDelete ? (
          <div
            role="alert"
            className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[color-mix(in_srgb,var(--danger),transparent_70%)] bg-[var(--danger-soft)] p-3.5"
          >
            <p className="m-0 text-[13px] font-medium text-[var(--danger)]">{t('connections.deleteConfirm', { name: row.name })}</p>
            <div className="flex items-center gap-2">
              <button className="danger-button h-8 px-3 text-[12.5px]" disabled={busy} onClick={() => action.mutate({ path: '', method: 'DELETE' })}>
                {t('common.delete')}
              </button>
              <button className="secondary-button h-8 px-3 text-[12.5px]" onClick={() => setConfirmDelete(false)}>
                {t('common.cancel')}
              </button>
            </div>
          </div>
        ) : null}

        {credentials ? (
          <div className="rounded-xl border border-[var(--border)] bg-[var(--sidebar)]/60 p-4">
            <CredentialForm pending={busy} onSave={(secrets) => action.mutate({ path: '/credentials', method: 'PUT', data: { secrets } })} />
          </div>
        ) : null}

        {row.catalog ? (
          <details className="rounded-xl border border-[var(--border)] bg-[var(--sidebar)]/50 px-3.5 py-2.5">
            <summary className="flex cursor-pointer items-center gap-2 text-[13px] font-medium text-[var(--ink-secondary)] hover:text-[var(--ink)]">
              <ChevronRight className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              <span>{t('connections.myCapabilities')}</span>
              <span className="ml-auto font-mono text-[12px] text-[var(--ink-muted)] tabular-nums">
                {catalogNames(row.catalog).length}
              </span>
            </summary>
            <ul className="m-0 mt-3 flex flex-wrap gap-1.5 border-t border-[var(--border)] pt-3 list-none p-0">
              {catalogNames(row.catalog).map((name) => (
                <li key={name}>
                  <code className="inline-block rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2 py-0.5 text-[12px] text-[var(--ink)]">
                    {name}
                  </code>
                </li>
              ))}
            </ul>
          </details>
        ) : null}

        {user.is_admin && !row.device_id && row.scope !== 'personal_server' && row.auth.ownership === 'shared' ? (
          <SharedConnectionGrants connectionId={row.id} />
        ) : null}
      </div>
    </Card>
  )
}

function SharedConnectionGrants({ connectionId }: { connectionId: string }): ReactNode {
  const { t } = useTranslation()
  const client = useQueryClient()
  const [subjectKind, setSubjectKind] = useState<GrantSubjectKind>('user')
  const [subjectId, setSubjectId] = useState('')
  const grants = useQuery({
    queryKey: ['mcp-connection-grants', connectionId],
    queryFn: ({ signal }) => apiJson<McpConnectionGrant[]>(`/api/mcp/connections/${connectionId}/grants`, { signal }),
  })
  const upsert = useMutation({
    mutationFn: () => apiJson<McpConnectionGrant>(`/api/mcp/connections/${connectionId}/grants`, {
      method: 'PUT',
      body: JSON.stringify({ subject_kind: subjectKind, subject_id: subjectId.trim() }),
    }),
    onSuccess: () => {
      setSubjectId('')
      void client.invalidateQueries({ queryKey: ['mcp-connection-grants', connectionId] })
    },
  })
  const revoke = useMutation({
    mutationFn: (grant: McpConnectionGrant) => apiJson<void>(
      `/api/mcp/connections/${connectionId}/grants/${grant.subject_kind}/${grant.subject_id}`,
      { method: 'DELETE' },
    ),
    onSuccess: () => void client.invalidateQueries({ queryKey: ['mcp-connection-grants', connectionId] }),
  })
  return (
    <details className="rounded-xl border border-[var(--border)] bg-[var(--sidebar)]/50 px-3.5 py-2.5">
      <summary className="flex cursor-pointer items-center gap-2 text-[13px] font-medium text-[var(--ink-secondary)] hover:text-[var(--ink)]">
        <ChevronRight className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
        <span>{t('acl.grantsTitle')}</span>
      </summary>
      <div className="mt-3 space-y-4 border-t border-[var(--border)] pt-3">
        <form className="form-grid" onSubmit={(event) => { event.preventDefault(); if (subjectId.trim()) upsert.mutate() }}>
          <label>
            {t('acl.subjectKind')}
            <select value={subjectKind} onChange={(e) => setSubjectKind(e.target.value as GrantSubjectKind)}>
              <option value="user">{t('acl.subjectUser')}</option>
              <option value="channel">{t('acl.subjectChannel')}</option>
            </select>
          </label>
          <label>
            {t('acl.subjectId')}
            <input value={subjectId} onChange={(e) => setSubjectId(e.target.value)} placeholder={t('acl.subjectIdPlaceholder')} required />
          </label>
          <ErrorNotice error={upsert.error ?? revoke.error} />
          <div className="form-actions full-row">
            <button className="secondary-button" disabled={upsert.isPending || !subjectId.trim()}>{t('acl.addGrant')}</button>
          </div>
        </form>
        {grants.data?.length ? (
          <ul className="m-0 divide-y divide-[var(--border)] list-none p-0">
            {grants.data.map((grant) => (
              <li key={`${grant.subject_kind}:${grant.subject_id}`} className="flex items-center justify-between gap-3 py-2.5 text-[13px]">
                <span className="text-[var(--ink)]">
                  {grant.subject_label ?? grant.subject_id}{' '}
                  <small className="text-[var(--ink-muted)]">({t(`acl.subject.${grant.subject_kind}`)})</small>
                </span>
                <button type="button" className="danger-button h-8 px-3 text-[12.5px]" disabled={revoke.isPending} onClick={() => revoke.mutate(grant)}>
                  {t('acl.revokeGrant')}
                </button>
              </li>
            ))}
          </ul>
        ) : null}
      </div>
    </details>
  )
}

function catalogNames(catalog: Record<string, unknown>): string[] {
  return ['tools', 'resources', 'resource_templates', 'prompts'].flatMap((surface) => {
    const items = catalog[surface]
    return Array.isArray(items) ? items.flatMap((item: unknown) => item && typeof item === 'object' && 'raw_name' in item && typeof item.raw_name === 'string' ? [item.raw_name] : []) : []
  })
}

function CredentialForm({ pending, onSave }: { pending: boolean; onSave: (value: { action: SecretAction; values: Record<string, string> }) => void }): ReactNode {
  const { t } = useTranslation()
  const [action, setAction] = useState<SecretAction>('keep')
  const [error, setError] = useState<Error | null>(null)
  return (
    <form
      className="form-grid"
      onSubmit={(event) => {
        event.preventDefault()
        const form = event.currentTarget
        const values: Record<string, string> = {}
        for (const line of String(new FormData(form).get('values') ?? '').split('\n').filter(Boolean)) {
          const separator = line.indexOf('=')
          if (separator < 1) { setError(new Error(t('connections.keyValueHelp'))); return }
          const key = line.slice(0, separator).trim()
          if (key in values) { setError(new Error(t('connections.duplicateKey'))); return }
          values[key] = line.slice(separator + 1)
        }
        setError(null)
        onSave({ action, values: action === 'replace' ? values : {} })
        form.reset()
      }}
    >
      <label>
        {t('connections.credentials')}
        <select value={action} onChange={(event) => setAction(event.target.value as SecretAction)}>
          {(['keep', 'replace', 'clear'] as const).map((item) => (
            <option key={item} value={item}>{t(`connections.secret.${item}`)}</option>
          ))}
        </select>
      </label>
      {action === 'replace' ? (
        <label className="full-row">
          {t('connections.keyValueHelp')}
          <textarea name="values" rows={4} autoComplete="off" spellCheck={false} required />
        </label>
      ) : null}
      <ErrorNotice error={error} />
      <div className="form-actions full-row">
        <button className="primary-button" disabled={pending}>{t('common.save')}</button>
      </div>
    </form>
  )
}

function ConnectionForm({
  value,
  devices,
  admin,
  lockedDevice = false,
  pending,
  onCancel,
  onSave,
}: {
  value?: McpConnection
  devices: Device[]
  admin: boolean
  lockedDevice?: boolean
  pending: boolean
  onCancel: () => void
  onSave: (draft: ConnectionDraft) => void
}): ReactNode {
  const { t } = useTranslation()
  const editableDevices = devices.filter((device) => device.can_edit_mcp)
  const initialSiteKey = value
    ? (
        value.device_id
          ?? (value.scope === 'personal_server' || (!admin && !value.device_id) ? 'personal_server' : 'org_server')
      )
    : (lockedDevice ? (editableDevices[0]?.id ?? '') : (admin ? 'org_server' : 'personal_server'))
  const [site, setSite] = useState(initialSiteKey)
  const isPersonalServer = site === 'personal_server'
  const isOrgServer = site === 'org_server'
  const isServerSite = isPersonalServer || isOrgServer
  const [transport, setTransport] = useState(value?.config.transport ?? 'streamable_http')
  const [auth, setAuth] = useState(value?.auth.method ?? 'none')
  const [sharedOwnership, setSharedOwnership] = useState(value?.auth.ownership === 'shared')
  const [clientSecret, setClientSecret] = useState<SecretAction>('keep')
  const [credentialRows, setCredentialRows] = useState<{ key: string; value: string }[]>(() => {
    const existing = value?.auth.method === 'static' ? value.auth.credential_keys : []
    return existing.length ? existing.map((key) => ({ key, value: '' })) : [{ key: '', value: '' }]
  })
  const [capabilities, setCapabilities] = useState(
    !value
      ? 'all'
      : value.config.enabled_capabilities === null
        ? 'none'
        : value.config.enabled_capabilities.length
          ? 'selected'
          : 'all',
  )
  const effectiveOwnership = isOrgServer && admin && sharedOwnership ? 'shared' : 'personal'
  const showSiteSelect = lockedDevice || editableDevices.length > 0 || admin || !!value?.device_id

  const submit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    const text = (key: string): string => String(form.get(key) ?? '').trim()
    const effectiveTransport = isPersonalServer && transport === 'stdio' ? 'streamable_http' : transport
    const config = {
      name: text('name'),
      transport: effectiveTransport,
      enabled_capabilities: capabilities === 'none'
        ? null
        : capabilities === 'all'
          ? []
          : value?.capabilities.length
            ? form.getAll('capabilities').map(String)
            : text('capabilities').split('\n').map((name) => name.trim()).filter(Boolean),
      max_concurrent_calls: Number(form.get('concurrency')),
      ...(effectiveTransport === 'stdio'
        ? { command: text('command'), args: text('args').split('\n').filter(Boolean), cwd: text('cwd') || null, env: {} }
        : { url: text('url'), headers: {} }),
    } as ServerMcpServerConfig
    if (capabilities === 'selected' && config.enabled_capabilities?.length === 0) config.enabled_capabilities = null

    const rows = credentialRows
      .map((row) => ({ key: row.key.trim(), value: row.value }))
      .filter((row) => row.key.length > 0)
    const credentialValues: Record<string, string> = {}
    for (const row of rows) credentialValues[row.key] = row.value
    const includeCredentialValues =
      isServerSite && auth === 'static' && rows.length > 0 && rows.every((row) => row.value.length > 0)

    onSave({
      config,
      device_id: isServerSite ? null : (site || null),
      ...(isPersonalServer ? { personal_server: true } : {}),
      enabled: value?.enabled ?? true,
      auth: {
        method: auth,
        ownership: effectiveOwnership,
        scopes: text('scopes').split(/\s+/).filter(Boolean),
        credential_keys: rows.map((row) => row.key),
        client_id: text('clientId') || null,
        issuer: text('issuer') || null,
        token_endpoint_auth_method: text('tokenAuth') as ConnectionAuth['token_endpoint_auth_method'] || 'none',
      },
      ...(includeCredentialValues ? { credential_values: credentialValues } : {}),
      client_secret: {
        action: clientSecret,
        values: clientSecret === 'replace' ? { client_secret: String(form.get('clientSecret') ?? '') } : {},
      },
    })
  }

  return (
    <form className="form-grid" onSubmit={submit}>
      <div className="grid content-start gap-1.5">
        <label>
          {t('connections.name')} <span aria-hidden="true">*</span>
          <input
            name="name"
            aria-label={t('connections.name')}
            defaultValue={value?.name}
            placeholder="composio / github"
            pattern="[a-z][a-z0-9_]{0,31}"
            required
            onInput={(event) => {
              const input = event.currentTarget
              input.value = input.value.toLowerCase().replace(/\s+/g, '_').replace(/[^a-z0-9_]/g, '')
            }}
          />
        </label>
        <small>{t('connections.nameHint')}</small>
      </div>
      {showSiteSelect ? (
        <label>
          {t('connections.site')}
          <select
            value={site}
            disabled={!!value}
            onChange={(event) => {
              const nextSite = event.target.value
              setSite(nextSite)
              if (nextSite === 'personal_server') {
                if (transport === 'stdio') setTransport('streamable_http')
                setSharedOwnership(false)
              }
            }}
          >
            {!lockedDevice ? <option value="personal_server">{t('connections.personalServerSite')}</option> : null}
            {!lockedDevice && admin ? <option value="org_server">{t('connections.orgServerSite')}</option> : null}
            {editableDevices.map((device) => <option key={device.id} value={device.id}>{device.name}</option>)}
          </select>
        </label>
      ) : (
        <label>
          {t('connections.site')}
          <input readOnly value={t('connections.personalServerSite')} />
        </label>
      )}

      {transport === 'stdio' ? (
        <>
          <label className="full-row">{t('connections.command')} <span aria-hidden="true">*</span><input name="command" aria-label={t('connections.command')} defaultValue={value?.config.transport === 'stdio' ? value.config.command : ''} /></label>
          <label>{t('connections.args')}<textarea name="args" defaultValue={value?.config.transport === 'stdio' ? value.config.args.join('\n') : ''} /></label>
          <label>{t('connections.cwd')}<input name="cwd" defaultValue={value?.config.transport === 'stdio' ? value.config.cwd ?? '' : ''} /></label>
        </>
      ) : (
        <label className="full-row">
          {t('connections.url')} <span aria-hidden="true">*</span>
          <input name="url" type="url" aria-label={t('connections.url')} placeholder="https://connect.composio.dev/mcp" defaultValue={value?.config.transport !== 'stdio' ? value?.config.url : ''} required />
        </label>
      )}

      <label>
        {t('connections.auth')} <span aria-hidden="true">*</span>
        <select aria-label={t('connections.auth')} value={auth} onChange={(event) => setAuth(event.target.value as typeof auth)}>
          <option value="none">{t('connections.authNone')}</option>
          <option value="static">{t('connections.authStatic')}</option>
          {transport !== 'stdio' ? <option value="oauth">{t('connections.authOauth')}</option> : null}
        </select>
      </label>

      {auth === 'oauth' ? (
        <p className="full-row field-help">{t('connections.authOauthHint')}</p>
      ) : null}

      {auth === 'static' && !isServerSite ? (
        <p className="full-row field-help">{t('connections.deviceCredentialsHint')}</p>
      ) : null}

      {auth === 'static' && isServerSite ? (
        <div className="full-row space-y-2">
          <p className="m-0 text-[12.5px] text-[var(--ink-muted)]">
            {t(value ? 'connections.credentialValuesKeepHint' : 'connections.credentialValuesHint')}
          </p>
          {credentialRows.map((row, index) => (
            <div
              key={index}
              className="form-grid"
              style={{ gridTemplateColumns: 'minmax(0, 1fr) minmax(0, 1fr) auto', gap: '8px', alignItems: 'center' }}
            >
              <input
                aria-label={t('connections.credentialName')}
                placeholder={transport === 'stdio' ? 'API_KEY' : 'Authorization'}
                value={row.key}
                required={!value}
                onChange={(event) => setCredentialRows((rows) => rows.map((item, itemIndex) => (
                  itemIndex === index ? { ...item, key: event.target.value } : item
                )))}
              />
              <input
                aria-label={t('connections.credentialValue')}
                placeholder={t('connections.credentialValuePlaceholder')}
                type="password"
                autoComplete="new-password"
                value={row.value}
                required={!value}
                onChange={(event) => setCredentialRows((rows) => rows.map((item, itemIndex) => (
                  itemIndex === index ? { ...item, value: event.target.value } : item
                )))}
              />
              <button
                type="button"
                className="secondary-button"
                aria-label={t('connections.removeCredentialRow')}
                disabled={credentialRows.length === 1}
                onClick={() => setCredentialRows((rows) => rows.filter((_, itemIndex) => itemIndex !== index))}
              >
                ×
              </button>
            </div>
          ))}
          <button
            type="button"
            className="secondary-button"
            onClick={() => setCredentialRows((rows) => [...rows, { key: '', value: '' }])}
          >
            <Plus className="h-4 w-4" aria-hidden="true" />
            <span>{t('connections.addCredentialRow')}</span>
          </button>
        </div>
      ) : null}

      <details
        className="full-row rounded-xl border border-[var(--border)] bg-[var(--sidebar)]/50 px-3.5 py-2.5"
        open={transport === 'stdio' || undefined}
      >
        <summary className="flex cursor-pointer items-center gap-2 text-[13px] font-medium text-[var(--ink-secondary)] hover:text-[var(--ink)]">
          <ChevronRight className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          <span>{t('connections.advancedSettings')}</span>
        </summary>
        <div className="form-grid mt-3">
          <label>
            {t('connections.transport')}
            <select value={transport} onChange={(event) => {
              setTransport(event.target.value as typeof transport)
              if (event.target.value === 'stdio' && auth === 'oauth') setAuth('none')
            }}>
              <option value="streamable_http">HTTP</option>
              <option value="sse">SSE</option>
              {!isPersonalServer ? <option value="stdio">stdio</option> : null}
            </select>
          </label>
          <label>
            {t('connections.capabilities')}
            <select value={capabilities} onChange={(event) => setCapabilities(event.target.value)}>
              <option value="none">{t('connections.capNone')}</option>
              <option value="all">{t('connections.capAll')}</option>
              <option value="selected">{t('connections.capSelected')}</option>
            </select>
          </label>
          {capabilities === 'selected' ? (
            value?.capabilities.length ? (
              <fieldset className="choice-field full-row">
                <legend>{t('connections.myCapabilities')}</legend>
                {value.capabilities.map((capability) => (
                  <label key={capability.final_name}>
                    <input type="checkbox" name="capabilities" value={capability.final_name} defaultChecked={capability.enabled} />
                    {capability.raw_name} ({capability.surface})
                  </label>
                ))}
              </fieldset>
            ) : (
              <label className="full-row">
                {t('connections.capNames')}
                <textarea name="capabilities" defaultValue={value?.config.enabled_capabilities?.join('\n')} required />
              </label>
            )
          ) : null}
          <div className="grid content-start gap-1.5">
            <label>
              {t('connections.concurrency')}
              <input name="concurrency" type="number" min={1} max={32} defaultValue={value?.config.max_concurrent_calls ?? 8} required />
            </label>
            <small>{t('connections.concurrencyHelp')}</small>
          </div>
          {isOrgServer && admin && auth !== 'none' ? (
            <label className="toggle-field full-row">
              <input type="checkbox" name="shared" checked={sharedOwnership} onChange={(event) => setSharedOwnership(event.target.checked)} />
              <span>{t('connections.sharedChoice')}</span>
            </label>
          ) : null}
          {auth === 'oauth' ? (
            <>
              <label>{t('connections.scopes')}<input name="scopes" defaultValue={value?.auth.scopes.join(' ')} /></label>
              <label>Client ID<input name="clientId" defaultValue={value?.auth.client_id ?? ''} /></label>
              <label>{t('connections.issuer')}<input name="issuer" type="url" defaultValue={value?.auth.issuer ?? ''} /></label>
              <label>
                {t('connections.tokenAuth')}
                <select name="tokenAuth" defaultValue={value?.auth.token_endpoint_auth_method ?? 'none'}>
                  <option value="none">none</option>
                  <option value="client_secret_basic">client_secret_basic</option>
                  <option value="client_secret_post">client_secret_post</option>
                </select>
              </label>
              <label>
                Client secret
                <select value={clientSecret} onChange={(event) => setClientSecret(event.target.value as SecretAction)}>
                  {(['keep', 'replace', 'clear'] as const).map((item) => (
                    <option key={item} value={item}>{t(`connections.secret.${item}`)}</option>
                  ))}
                </select>
              </label>
              {clientSecret === 'replace' ? (
                <input aria-label="Client secret" name="clientSecret" type="password" autoComplete="new-password" required />
              ) : null}
            </>
          ) : null}
        </div>
      </details>

      <div className="form-actions full-row">
        <button type="button" className="secondary-button" onClick={onCancel}>{t('common.cancel')}</button>
        <button className="primary-button" disabled={pending || !site || (isOrgServer && !admin)}>{t('common.save')}</button>
      </div>
    </form>
  )
}
