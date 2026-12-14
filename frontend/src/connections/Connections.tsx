import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { type FormEvent, type ReactNode, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useParams } from 'react-router-dom'

import { apiJson } from '../api/client'
import type { components } from '../api/openapi'
import type { ConnectionAuth, Device, McpConnection, ServerMcpServerConfig } from '../api/types'

type McpConnectionGrant = components['schemas']['McpConnectionGrantResponse']
type GrantSubjectKind = components['schemas']['GrantSubjectKind']

export type { McpConnection } from '../api/types'
import { useAuthenticatedUser } from '../auth/context'
import { Card, ErrorNotice, PageHeader, StatusBadge } from '../components/Page'

type SecretAction = 'keep' | 'replace' | 'clear'
type ConnectionDraft = Pick<McpConnection, 'config' | 'auth' | 'enabled' | 'device_id'> & {
  client_secret?: { action: SecretAction; values?: Record<string, string> }
}

export function ConnectionsPage({ initialSite = 'all' }: { initialSite?: string }): ReactNode {
  const user = useAuthenticatedUser()
  const { name } = useParams()
  return <Connections key={`${user.id}:${name ?? ''}`} initialSite={initialSite} deviceName={name} />
}

function Connections({ initialSite, deviceName }: { initialSite: string; deviceName?: string }): ReactNode {
  const { t } = useTranslation()
  const user = useAuthenticatedUser()
  const client = useQueryClient()
  const key = ['mcp-connections', user.id]
  const [site, setSite] = useState(initialSite)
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
  return (
    <div className="page-scroll">
      <PageHeader title={deviceName ? `${t('connections.title')} · ${deviceName}` : t('connections.title')} description={t('connections.description')} actions={<button disabled={!!deviceName && !scopedDevices.length} onClick={() => setEditing('new')}>{t('connections.add')}</button>} />
      <div className="settings-stack">
      {!deviceName && <div className="form-grid"><label>{t('connections.site')} <select value={site} onChange={(event) => setSite(event.target.value)}>
        <option value="all">{t('connections.allSites')}</option><option value="server">Server</option><option value="device">Device</option>
      </select></label></div>}
      <ErrorNotice error={connections.error ?? devices.error ?? save.error} />
      {editing && <Card title={t(editing === 'new' ? 'connections.add' : 'common.edit')}>
        <ConnectionForm key={editing === 'new' ? 'new' : `${editing.id}:${editing.revision}`} value={editing === 'new' ? undefined : editing} devices={scopedDevices} admin={user.is_admin && !deviceName} pending={save.isPending} onCancel={() => setEditing(null)} onSave={(draft) => save.mutate(draft)} />
      </Card>}
        {connections.isPending ? <p>{t('common.loading')}</p> : !visible.length && <p>{t('connections.empty')}</p>}
        {visible.map((row) => <ConnectionCard key={row.id} row={row} deviceName={devices.data?.find((device) => device.id === row.device_id)?.name} onEdit={() => setEditing(row)} onChanged={() => void client.invalidateQueries({ queryKey: key })} />)}
      </div>
    </div>
  )
}

function ConnectionCard({ row, deviceName, onEdit, onChanged }: { row: McpConnection; deviceName?: string; onEdit: () => void; onChanged: () => void }): ReactNode {
  const { t } = useTranslation()
  const user = useAuthenticatedUser()
  const [credentials, setCredentials] = useState(false)
  const [confirmDelete, setConfirmDelete] = useState(false)
  const [attempt, setAttempt] = useState<string | null>(null)
  const [notice, setNotice] = useState('')
  const attemptId = row.attempt_id ?? attempt
  const authorization = useQuery({
    queryKey: ['mcp-authorization', user.id, row.id, attemptId],
    queryFn: ({ signal }) => apiJson<{ kind: "oauth" | "browser"; url: string | null }>(`/api/mcp/authorizations/${attemptId}`, { signal }),
    enabled: !row.device_id && !!attemptId && row.authorization !== 'authorized', retry: false,
    refetchInterval: (query) => query.state.error || query.state.data?.url ? false : 1000,
  })
  const action = useMutation({
    mutationFn: ({ path, method = 'POST', data = {} }: { path: string; method?: string; data?: object }) => apiJson<{ attempt_id?: string; provider_revocation?: string } | undefined>(`/api/mcp/connections/${row.id}${path}`, { method, body: JSON.stringify({ revision: row.revision, ...data }) }),
    onSuccess: (result) => {
      setAttempt(result?.attempt_id ?? null)
      setCredentials(false)
      setConfirmDelete(false)
      setNotice(result?.provider_revocation ? t(`connections.revocation.${result.provider_revocation}`) : '')
      onChanged()
    },
  })
  const browserReply = useMutation({
    mutationFn: (accepted: boolean) => apiJson(`/api/mcp/authorizations/${attemptId}/reply`, { method: 'POST', body: JSON.stringify({ accepted }) }),
    onSuccess: onChanged,
  })
  const busy = action.isPending
  return <Card title={row.name} description={`${deviceName ?? 'Server'} · ${row.config.transport}`} actions={row.can_manage && <button className="secondary-button" onClick={onEdit}>{t('common.edit')}</button>}>
    <p className="mcp-summary"><StatusBadge tone={row.enabled ? 'success' : 'neutral'}>{t(row.enabled ? 'connections.enabled' : 'connections.disabled')}</StatusBadge> <StatusBadge>{t(`connections.authorization.${row.authorization}`)}</StatusBadge> <StatusBadge tone={row.availability === 'ready' ? 'success' : 'neutral'}>{t(`connections.availability.${row.availability}`)}</StatusBadge></p>
    <p>{t(row.auth.ownership === 'shared' ? 'connections.shared' : 'connections.personal')}</p>
    {row.runtime && <p className="field-help">{t('connections.runtime', { active: row.runtime.active_sessions, idle: row.runtime.idle_sessions, closing: row.runtime.closing_sessions, calls: row.runtime.active_calls })}</p>}
    {row.checked_at && <p className="field-help">{t('connections.lastCheck')}: {new Date(row.checked_at).toLocaleString()}</p>}
    <ErrorNotice error={action.error ?? (row.error ? new Error(row.error) : null)} />
    {notice && <p role="status">{notice}</p>}
    {row.clear_pending && <p role="status">{t('connections.revocation.pending')}</p>}
    {!row.clear_pending && row.provider_revocation && <p role="status">{t(`connections.revocation.${row.provider_revocation}`)}</p>}
    <div className="danger-actions">
    {row.auth.method === 'oauth' && row.can_authorize && <button disabled={busy || row.availability === 'offline' || row.authorization === 'authorizing'} onClick={() => action.mutate({ path: '/authorize' })}>{t(row.authorization === 'authorized' ? 'connections.reauthorize' : 'connections.authorize')}</button>}
    {row.auth.method === 'static' && row.can_authorize && <button disabled={busy} onClick={() => setCredentials(!credentials)}>{t('connections.credentials')}</button>}
    <button className="secondary-button" disabled={busy || row.availability === 'offline' || row.authorization === 'login_required' || row.authorization === 'authorizing'} onClick={() => action.mutate({ path: '/check' })}>{t('connections.check')}</button>
    {row.attempt_id && row.can_authorize && <>
      {row.device_id ? <p>{t('connections.finishOnDevice', { name: deviceName })}</p> : authorization.data?.url ? <a className="primary-button" href={authorization.data.url} target="_blank" rel="noreferrer noopener">{t('connections.continueLogin')}</a> : <p role="status">{t('connections.preparingLogin')}</p>}
      {authorization.data?.kind === 'browser' && <button disabled={browserReply.isPending} onClick={() => browserReply.mutate(true)}>{t('connections.finishBrowser')}</button>}
      <button className="secondary-button" onClick={() => action.mutate({ path: '/authorization', method: 'DELETE' })}>{t('common.cancel')}</button>
    </>}
    {row.can_manage && <button className="secondary-button" disabled={busy} onClick={() => action.mutate({ path: '', method: 'PUT', data: { config: row.config, auth: row.auth, device_id: row.device_id, enabled: !row.enabled } })}>{t(row.enabled ? 'connections.disable' : 'connections.enable')}</button>}
    {(row.authorization === 'authorized' || row.authorization === 'not_required' && row.availability === 'ready') && row.can_authorize && <button className="secondary-button" disabled={busy} onClick={() => action.mutate({ path: '/disconnect' })}>{t('connections.disconnect')}</button>}
    {row.can_manage && <button className="danger-link" disabled={busy} onClick={() => setConfirmDelete(true)}>{t('common.delete')}</button>}
    </div>
    {confirmDelete && <div role="alert"><p>{t('connections.deleteConfirm', { name: row.name })}</p><button disabled={busy} onClick={() => action.mutate({ path: '', method: 'DELETE' })}>{t('common.delete')}</button><button onClick={() => setConfirmDelete(false)}>{t('common.cancel')}</button></div>}
    {credentials && <CredentialForm pending={busy} onSave={(secrets) => action.mutate({ path: '/credentials', method: 'PUT', data: { secrets } })} />}
    {row.catalog && <details><summary>{t('connections.myCapabilities')}</summary><ul>{catalogNames(row.catalog).map((name) => <li key={name}><code>{name}</code></li>)}</ul></details>}
    {user.is_admin && !row.device_id && row.auth.ownership === 'shared' && <SharedConnectionGrants connectionId={row.id} />}
  </Card>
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
    <details>
      <summary>{t('acl.grantsTitle')}</summary>
      <form className="form-grid" onSubmit={(event) => { event.preventDefault(); if (subjectId.trim()) upsert.mutate() }}>
        <label>{t('acl.subjectKind')}<select value={subjectKind} onChange={(e) => setSubjectKind(e.target.value as GrantSubjectKind)}>
          <option value="user">{t('acl.subjectUser')}</option><option value="channel">{t('acl.subjectChannel')}</option>
        </select></label>
        <label>{t('acl.subjectId')}<input value={subjectId} onChange={(e) => setSubjectId(e.target.value)} placeholder={t('acl.subjectIdPlaceholder')} required /></label>
        <ErrorNotice error={upsert.error ?? revoke.error} />
        <button className="secondary-button" disabled={upsert.isPending || !subjectId.trim()}>{t('acl.addGrant')}</button>
      </form>
      <ul>
        {grants.data?.map((grant) => (
          <li key={`${grant.subject_kind}:${grant.subject_id}`}>
            <span>{grant.subject_label ?? grant.subject_id} ({t(`acl.subject.${grant.subject_kind}`)})</span>
            <button type="button" className="secondary-button" disabled={revoke.isPending} onClick={() => revoke.mutate(grant)}>{t('acl.revokeGrant')}</button>
          </li>
        ))}
      </ul>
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
  return <form className="form-grid" onSubmit={(event) => {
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
  }}>
    <label>{t('connections.credentials')}<select value={action} onChange={(event) => setAction(event.target.value as SecretAction)}>{(['keep', 'replace', 'clear'] as const).map((item) => <option key={item} value={item}>{t(`connections.secret.${item}`)}</option>)}</select></label>
    {action === 'replace' && <label>{t('connections.keyValueHelp')}<textarea name="values" autoComplete="off" spellCheck={false} required /></label>}
    <ErrorNotice error={error} /><button disabled={pending}>{t('common.save')}</button>
  </form>
}

function ConnectionForm({ value, devices, admin, pending, onCancel, onSave }: { value?: McpConnection; devices: Device[]; admin: boolean; pending: boolean; onCancel: () => void; onSave: (draft: ConnectionDraft) => void }): ReactNode {
  const { t } = useTranslation()
  const editableDevices = devices.filter((device) => device.can_edit_mcp)
  const [site, setSite] = useState(value?.device_id ?? (admin ? '' : editableDevices[0]?.id ?? ''))
  const [transport, setTransport] = useState(value?.config.transport ?? 'streamable_http')
  const [auth, setAuth] = useState(value?.auth.method ?? 'none')
  const [sharedOwnership, setSharedOwnership] = useState(value?.auth.ownership === 'shared')
  const [clientSecret, setClientSecret] = useState<SecretAction>('keep')
  const [capabilities, setCapabilities] = useState(value?.config.enabled_capabilities === null || !value ? 'none' : value.config.enabled_capabilities.length ? 'selected' : 'all')
  const effectiveOwnership = !site && sharedOwnership ? 'shared' : 'personal'
  const submit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    const text = (key: string): string => String(form.get(key) ?? '').trim()
    const config = {
      name: text('name'), transport,
      enabled_capabilities: capabilities === 'none' ? null : capabilities === 'all' ? [] : value?.capabilities.length ? form.getAll('capabilities').map(String) : text('capabilities').split('\n').map((name) => name.trim()).filter(Boolean),
      max_concurrent_calls: Number(form.get('concurrency')),
      ...(transport === 'stdio' ? { command: text('command'), args: text('args').split('\n').filter(Boolean), cwd: text('cwd') || null, env: {} } : { url: text('url'), headers: {} }),
    } as ServerMcpServerConfig
    if (capabilities === 'selected' && config.enabled_capabilities?.length === 0) config.enabled_capabilities = null
    onSave({ config, device_id: site || null, enabled: value?.enabled ?? false,
      auth: { method: auth, ownership: effectiveOwnership, scopes: text('scopes').split(/\s+/).filter(Boolean), credential_keys: text('credentialKeys').split(/\s+/).filter(Boolean), client_id: text('clientId') || null, issuer: text('issuer') || null, token_endpoint_auth_method: text('tokenAuth') as ConnectionAuth['token_endpoint_auth_method'] || 'none' },
      client_secret: { action: clientSecret, values: clientSecret === 'replace' ? { client_secret: String(form.get('clientSecret') ?? '') } : {} },
    })
  }
  return <form className="form-grid" onSubmit={submit}>
    <label>{t('connections.name')}<input name="name" defaultValue={value?.name} pattern="[a-z][a-z0-9_]{0,31}" required /></label>
    <label>{t('connections.site')}<select value={site} disabled={!!value} onChange={(event) => {
      setSite(event.target.value)
    }}>{admin && <option value="">Server</option>}{editableDevices.map((device) => <option key={device.id} value={device.id}>{device.name}</option>)}</select></label>
    <label>{t('connections.transport')}<select value={transport} onChange={(event) => { setTransport(event.target.value as typeof transport); if (event.target.value === 'stdio' && auth === 'oauth') setAuth('none') }}><option value="streamable_http">HTTP</option><option value="sse">SSE</option><option value="stdio">stdio</option></select></label>
    {transport === 'stdio' ? <><label>{t('connections.command')}<input name="command" defaultValue={value?.config.transport === 'stdio' ? value.config.command : ''} required /></label><label>{t('connections.args')}<textarea name="args" defaultValue={value?.config.transport === 'stdio' ? value.config.args.join('\n') : ''} /></label><label>{t('connections.cwd')}<input name="cwd" defaultValue={value?.config.transport === 'stdio' ? value.config.cwd ?? '' : ''} /></label></> : <label>URL<input name="url" type="url" defaultValue={value?.config.transport !== 'stdio' ? value?.config.url : ''} required /></label>}
    <label>{t('connections.auth')}<select value={auth} onChange={(event) => setAuth(event.target.value as typeof auth)}><option value="none">{t('connections.authNone')}</option><option value="static">{t('connections.authStatic')}</option>{transport !== 'stdio' && <option value="oauth">OAuth</option>}</select></label>
    {!site && auth !== 'none' && <label><input type="checkbox" name="shared" checked={sharedOwnership} onChange={(event) => {
      setSharedOwnership(event.target.checked)
    }} />{t('connections.sharedChoice')}</label>}
    {auth === 'static' && <label>{t('connections.credentialKeys')}<input name="credentialKeys" defaultValue={value?.auth.credential_keys.join(' ')} required={transport === 'stdio'} /></label>}
    {auth === 'oauth' && <><label>{t('connections.scopes')}<input name="scopes" defaultValue={value?.auth.scopes.join(' ')} /></label><label>Client ID<input name="clientId" defaultValue={value?.auth.client_id ?? ''} /></label><label>{t('connections.issuer')}<input name="issuer" type="url" defaultValue={value?.auth.issuer ?? ''} /></label><label>{t('connections.tokenAuth')}<select name="tokenAuth" defaultValue={value?.auth.token_endpoint_auth_method ?? 'none'}><option value="none">none</option><option value="client_secret_basic">client_secret_basic</option><option value="client_secret_post">client_secret_post</option></select></label><label>Client secret<select value={clientSecret} onChange={(event) => setClientSecret(event.target.value as SecretAction)}>{(['keep', 'replace', 'clear'] as const).map((item) => <option key={item} value={item}>{t(`connections.secret.${item}`)}</option>)}</select></label>{clientSecret === 'replace' && <input aria-label="Client secret" name="clientSecret" type="password" autoComplete="new-password" required />}</>}
    <label>{t('connections.capabilities')}<select value={capabilities} onChange={(event) => setCapabilities(event.target.value)}><option value="none">{t('connections.capNone')}</option><option value="all">{t('connections.capAll')}</option><option value="selected">{t('connections.capSelected')}</option></select></label>
    {capabilities === 'selected' && (value?.capabilities.length ? <fieldset><legend>{t('connections.myCapabilities')}</legend>{value.capabilities.map((capability) => <label key={capability.final_name}><input type="checkbox" name="capabilities" value={capability.final_name} defaultChecked={capability.enabled} />{capability.raw_name} ({capability.surface})</label>)}</fieldset> : <label>{t('connections.capNames')}<textarea name="capabilities" defaultValue={value?.config.enabled_capabilities?.join('\n')} required /></label>)}
    <label>{t('connections.concurrency')}<input name="concurrency" type="number" min={1} max={32} defaultValue={value?.config.max_concurrent_calls ?? 8} required /></label>
    <button disabled={pending || (!admin && !site)}>{t('common.save')}</button><button type="button" className="secondary-button" onClick={onCancel}>{t('common.cancel')}</button>
  </form>
}
