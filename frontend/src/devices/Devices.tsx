import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { type FormEvent, type ReactNode, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Link, useNavigate, useParams } from 'react-router-dom'

import { apiJson } from '../api/client'
import type { components } from '../api/openapi'
import type {
  Device,
  DeviceConfig,
  DeviceConfigPatch,
} from '../api/types'
import { Card, ErrorNotice, PageHeader, StatusBadge } from '../components/Page'

type ResourceGrant = components['schemas']['ResourceGrantResponse']
type ChannelBinding = components['schemas']['ChannelBindingResponse']
type GrantSubjectKind = components['schemas']['GrantSubjectKind']
type GrantRole = components['schemas']['GrantRole']

const DEVICES_KEY = ['devices'] as const
const MAX_AUTOMATIC_REFRESHES = 6

function deviceListQuery() {
  return {
    queryKey: DEVICES_KEY,
    queryFn: () => apiJson<Device[]>('/api/devices'),
    refetchInterval: (query: { state: { dataUpdateCount: number } }) => query.state.dataUpdateCount < MAX_AUTOMATIC_REFRESHES ? 15_000 : false,
    refetchIntervalInBackground: false,
    staleTime: 10_000,
  }
}

function lines(value: FormDataEntryValue | null): string[] {
  return String(value ?? '')
    .split('\n')
    .map((item) => item.trim())
    .filter(Boolean)
}

function IssuedToken({ token, onDismiss }: { token: string; onDismiss: () => void }): ReactNode {
  const { t } = useTranslation()
  const [copyState, setCopyState] = useState<'idle' | 'copied' | 'failed'>('idle')

  const copy = async (): Promise<void> => {
    try {
      await navigator.clipboard.writeText(token)
      setCopyState('copied')
    } catch {
      setCopyState('failed')
    }
  }

  return (
    <div className="secret-once">
      <code>{token}</code>
      <div className="secret-actions">
        <button type="button" className="secondary-button" aria-live="polite" onClick={() => void copy()}>
          {copyState === 'copied' ? t('devices.copiedToken') : copyState === 'failed' ? t('devices.copyFailed') : t('devices.copyToken')}
        </button>
        <button type="button" className="secondary-button" onClick={onDismiss}>{t('devices.savedToken')}</button>
      </div>
    </div>
  )
}

export function DeviceListPage(): ReactNode {
  const { t } = useTranslation()
  const client = useQueryClient()
  const devices = useQuery(deviceListQuery())
  const [showCreate, setShowCreate] = useState(false)
  const [issuedToken, setIssuedToken] = useState<{ name: string; token: string } | null>(null)
  const createDevice = useMutation({
    mutationFn: (body: Record<string, unknown>) => apiJson<{ token: string; device: Device }>('/api/devices', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
    onSuccess: (result) => {
      setIssuedToken({ name: result.device.name, token: result.token })
      setShowCreate(false)
      void client.invalidateQueries({ queryKey: DEVICES_KEY })
    },
  })

  const submit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    createDevice.mutate({
      name: String(data.get('name') ?? ''),
      workspace_path: String(data.get('workspace_path') ?? '~/openoctopus/workspace'),
      restrict_to_workspace: data.get('restrict_to_workspace') === 'on',
    })
  }

  return (
    <div className="page-scroll">
      <PageHeader
        eyebrow={t('devices.eyebrow')}
        title={t('devices.title')}
        description={t('devices.description')}
        actions={(
          <>
            <a className="secondary-button" href="https://github.com/Zpoteiti/OpenOctopus/releases" target="_blank" rel="noreferrer">{t('devices.downloadClient')}</a>
            <button className="secondary-button" data-testid="devices-refresh" onClick={() => void devices.refetch()}>{t('common.refresh')}</button>
            <button className="primary-button" aria-label={t('devices.add')} onClick={() => setShowCreate(true)}>＋ {t('devices.add')}</button>
          </>
        )}
      />
      <div className="settings-stack">
        {issuedToken ? (
          <Card title={t('devices.tokenTitle', { name: issuedToken.name })} description={t('devices.tokenOnce')}>
            <IssuedToken key={issuedToken.token} token={issuedToken.token} onDismiss={() => setIssuedToken(null)} />
          </Card>
        ) : null}
        {showCreate ? (
          <Card title={t('devices.addTitle')} description={t('devices.slugHelp')}>
            <form className="form-grid" onSubmit={submit}>
              <label>{t('devices.name')}<input name="name" required placeholder={t('devices.nameExample')} /></label>
              <label>
                {t('devices.workspacePath')}
                <input name="workspace_path" defaultValue="~/openoctopus/workspace" required />
              </label>
              <label className="toggle-field">
                <input name="restrict_to_workspace" type="checkbox" defaultChecked />
                {t('devices.restrict')}
              </label>
              <p className="field-help full-row">{t('devices.guardrailHelp')}</p>
              <ErrorNotice error={createDevice.error} />
              <div className="form-actions full-row">
                <button type="button" className="secondary-button" onClick={() => setShowCreate(false)}>{t('common.cancel')}</button>
                <button className="primary-button" disabled={createDevice.isPending}>{t('devices.create')}</button>
              </div>
            </form>
          </Card>
        ) : null}
        <ErrorNotice error={devices.error} />
        <div className="card-grid">
          {devices.data?.map((device) => (
            <Link className="device-card" to={`/devices/${device.name}`} key={device.id}>
              <div className="device-card-top">
                <span className="device-glyph" aria-hidden="true">{device.role === 'owner' ? 'PC' : 'ACL'}</span>
                <StatusBadge>{t(`devices.role.${device.role}`)}</StatusBadge>
                <StatusBadge tone={device.online ? 'success' : 'neutral'}>{device.online ? t('common.online') : t('common.offline')}</StatusBadge>
              </div>
              <h2>{device.name}</h2>
              <p>{device.workspace_path}</p>
              <dl className="compact-stats">
                <div><dt>{t('devices.owner')}</dt><dd>{device.owner_name ?? device.owner_id}</dd></div>
                <div><dt>MCP</dt><dd>{device.mcp_config_count}</dd></div>
                <div><dt>{t('devices.configVersion')}</dt><dd>{device.config_revision}</dd></div>
              </dl>
            </Link>
          ))}
        </div>
        {devices.isPending ? <p className="empty-state">{t('devices.loading')}</p> : null}
        {!devices.isPending && !devices.data?.length ? <p className="empty-state">{t('devices.empty')}</p> : null}
      </div>
    </div>
  )
}

export function DeviceDetailPage(): ReactNode {
  const { t, i18n } = useTranslation()
  const { name = '' } = useParams()
  const navigate = useNavigate()
  const client = useQueryClient()
  const devices = useQuery(deviceListQuery())
  const device = devices.data?.find((candidate) => candidate.name === name)
  const config = useQuery({
    queryKey: ['device-config', name],
    queryFn: () => apiJson<DeviceConfig>(`/api/devices/${encodeURIComponent(name)}/config`),
    enabled: Boolean(name && device && device.role !== 'viewer'),
  })
  const grants = useQuery({
    queryKey: ['device-grants', device?.id],
    queryFn: () => apiJson<ResourceGrant[]>(`/api/devices/${device?.id}/grants`),
    enabled: Boolean(device?.can_manage),
  })
  const channels = useQuery({
    queryKey: ['channel-bindings'],
    queryFn: () => apiJson<ChannelBinding[]>('/api/channel-bindings'),
    enabled: Boolean(device?.can_manage),
  })
  const [issuedToken, setIssuedToken] = useState<string | null>(null)
  const [confirmRegenerate, setConfirmRegenerate] = useState(false)
  const [confirmDelete, setConfirmDelete] = useState(false)
  const [policyRevision, setPolicyRevision] = useState<number | null>(null)
  const [grantKind, setGrantKind] = useState<GrantSubjectKind>('user')
  const [grantSubjectId, setGrantSubjectId] = useState('')
  const [grantRole, setGrantRole] = useState<GrantRole>('viewer')
  const [transferTargetId, setTransferTargetId] = useState('')

  const save = useMutation({
    mutationFn: (body: DeviceConfigPatch) => apiJson<DeviceConfig>(`/api/devices/${encodeURIComponent(name)}/config`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),
    onSuccess: async (result) => {
      client.setQueryData(['device-config', name], result)
      setPolicyRevision(null)
      await client.invalidateQueries({ queryKey: DEVICES_KEY })
      if (result.device.name !== name) navigate(`/devices/${result.device.name}`, { replace: true })
    },
  })
  const regenerate = useMutation({
    mutationFn: () => apiJson<{ token: string }>(`/api/devices/${encodeURIComponent(name)}/regenerate-token`, { method: 'POST' }),
    onSuccess: (result) => {
      setIssuedToken(result.token)
      setConfirmRegenerate(false)
      void client.invalidateQueries({ queryKey: DEVICES_KEY })
    },
  })
  const remove = useMutation({
    mutationFn: () => apiJson(`/api/devices/${encodeURIComponent(name)}`, { method: 'DELETE' }),
    onSuccess: () => navigate('/devices', { replace: true }),
  })
  const saveGrant = useMutation({
    mutationFn: () => apiJson<ResourceGrant>(`/api/devices/${device?.id}/grants`, {
      method: 'PUT',
      body: JSON.stringify({ subject_kind: grantKind, subject_id: grantSubjectId.trim(), role: grantRole }),
    }),
    onSuccess: () => {
      setGrantSubjectId('')
      void client.invalidateQueries({ queryKey: ['device-grants', device?.id] })
    },
  })
  const revokeGrant = useMutation({
    mutationFn: (grant: ResourceGrant) => apiJson<void>(
      `/api/devices/${device?.id}/grants/${grant.subject_kind}/${grant.subject_id}`,
      { method: 'DELETE' },
    ),
    onSuccess: () => void client.invalidateQueries({ queryKey: ['device-grants', device?.id] }),
  })
  const transferOwnership = useMutation({
    mutationFn: () => apiJson<Device>(`/api/devices/${device?.id}/transfer`, {
      method: 'POST',
      body: JSON.stringify({ new_owner_id: transferTargetId }),
    }),
    onSuccess: async () => {
      setTransferTargetId('')
      await client.invalidateQueries({ queryKey: DEVICES_KEY })
      await client.invalidateQueries({ queryKey: ['device-grants', device?.id] })
    },
  })

  if (devices.isPending || (device && device.role !== 'viewer' && config.isPending)) {
    return <p className="page-status">{t('devices.loadingConfig')}</p>
  }
  if (!device) return <div className="page-scroll"><PageHeader title={t('devices.notFound')} /><ErrorNotice error={devices.error} /></div>

  const markDirty = (): void => {
    setPolicyRevision((current) => current ?? device.config_revision)
  }
  const submit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    save.mutate({
      base_config_revision: policyRevision ?? device.config_revision,
      name: String(data.get('name') ?? device.name),
      workspace_path: String(data.get('workspace_path') ?? ''),
      restrict_to_workspace: data.get('restrict_to_workspace') === 'on',
      shell_timeout_max: Number(data.get('shell_timeout_max')),
      env_allowlist: lines(data.get('env_allowlist')).flatMap((item) => item.split(',').map((part) => part.trim()).filter(Boolean)),
      ssrf_denylist: lines(data.get('ssrf_denylist')),
    })
  }

  const eligibleTransferTargets = (grants.data ?? []).filter(
    (grant) => grant.subject_kind === 'user' && grant.role === 'editor',
  )

  return (
    <div className="page-scroll">
      <PageHeader
        eyebrow={t('devices.eyebrow')}
        title={device.name}
        description={t('devices.routeDescription')}
        actions={(
          <>
            <StatusBadge>{t(`devices.role.${device.role}`)}</StatusBadge>
            <StatusBadge tone={device.online ? 'success' : 'neutral'}>{device.online ? t('common.online') : t('common.offline')}</StatusBadge>
          </>
        )}
      />
      <div className="settings-stack">
        {issuedToken ? (
          <Card title={t('devices.newToken')} description={t('devices.oldTokenInvalid')}>
            <IssuedToken key={issuedToken} token={issuedToken} onDismiss={() => setIssuedToken(null)} />
          </Card>
        ) : null}
        {!device.can_manage ? (
          <p className="field-help">
            {device.role === 'viewer' ? t('devices.readOnlyViewer') : t('devices.readOnlyEditor')}
          </p>
        ) : null}
        <Card title={t('devices.information')}>
          <dl className="detail-grid">
            <div><dt>{t('devices.owner')}</dt><dd>{device.owner_name ?? device.owner_id}</dd></div>
            <div><dt>{t('devices.roleLabel')}</dt><dd>{t(`devices.role.${device.role}`)}</dd></div>
            {device.token_hint ? <div><dt>{t('devices.tokenHint')}</dt><dd><code>{device.token_hint}</code></dd></div> : null}
            <div><dt>{t('devices.configVersion')}</dt><dd>{config.data?.device.config_revision ?? device.config_revision}</dd></div>
            <div><dt>{t('devices.createdAt')}</dt><dd>{new Date(device.created_at).toLocaleString(i18n.language)}</dd></div>
          </dl>
        </Card>
        {device.can_manage ? (
        <Card title={t('devices.workspaceExec')} description={t('devices.workspaceExecHelp')}>
          <form key={policyRevision ?? device.config_revision} className="form-grid" onChange={markDirty} onFocusCapture={markDirty} onSubmit={submit}>
            <label>{t('devices.name')}<input name="name" defaultValue={device.name} required /></label>
            <label>
              <span className="label-with-help">
                {t('devices.workspacePath')}
                <button type="button" className="info-button" aria-label={t('devices.pathExamples')} title={t('devices.pathExamplesTitle')}>i</button>
              </span>
              <input name="workspace_path" defaultValue={device.workspace_path} required />
            </label>
            <label className="toggle-field full-row"><input name="restrict_to_workspace" type="checkbox" defaultChecked={device.restrict_to_workspace} />{t('devices.restrictShort')}</label>
            <label>{t('devices.shellTimeout')}<input name="shell_timeout_max" type="number" min="0" max="86400" defaultValue={device.shell_timeout_max} required /></label>
            <label>{t('devices.inheritedEnv')}<textarea name="env_allowlist" rows={3} defaultValue={device.env_allowlist.join(', ')} /></label>
            <label className="full-row">{t('devices.webFetchDenylist')}<textarea name="ssrf_denylist" rows={5} defaultValue={device.ssrf_denylist.join('\n')} /></label>
            <p className="field-help full-row">{t('devices.networkHelp')}</p>
            <ErrorNotice error={save.error} />
            <div className="form-actions full-row"><button className="primary-button" disabled={save.isPending}>{t('devices.saveConfig')}</button></div>
          </form>
        </Card>
        ) : null}
        {device.can_edit_mcp ? (
        <Card
          title={t('devices.mcpTitle')}
          description={t('devices.mcpSummary', { configs: device.mcp_config_count, capabilities: device.mcp_provider_visible_capability_count })}
          actions={<Link className="secondary-button" to={`/devices/${device.name}/mcp`}>{t('devices.manageMcp')}</Link>}
        ><p className="field-help">{t('devices.mcpValidation')}</p></Card>
        ) : null}
        {device.can_manage ? (
        <Card title={t('acl.grantsTitle')} description={t('acl.deviceGrantsHelp')}>
          <form
            className="form-grid"
            onSubmit={(event) => {
              event.preventDefault()
              if (grantSubjectId.trim()) saveGrant.mutate()
            }}
          >
            <label>
              {t('acl.subjectKind')}
              <select
                value={grantKind}
                onChange={(event) => {
                  setGrantKind(event.target.value as GrantSubjectKind)
                  setGrantSubjectId('')
                }}
              >
                <option value="user">{t('acl.subjectUser')}</option>
                <option value="channel">{t('acl.subjectChannel')}</option>
              </select>
            </label>
            {grantKind === 'channel' && (channels.data?.length ?? 0) > 0 ? (
              <label>
                {t('acl.subjectChannel')}
                <select value={grantSubjectId} onChange={(event) => setGrantSubjectId(event.target.value)}>
                  <option value="">{t('acl.selectChannel')}</option>
                  {channels.data?.map((binding) => (
                    <option key={binding.id} value={binding.id}>
                      {binding.display_name || `${binding.platform}:${binding.chat_id}`}
                    </option>
                  ))}
                </select>
              </label>
            ) : (
              <label>
                {t('acl.subjectId')}
                <input
                  value={grantSubjectId}
                  onChange={(event) => setGrantSubjectId(event.target.value)}
                  placeholder={t('acl.subjectIdPlaceholder')}
                  required
                />
              </label>
            )}
            <label>
              {t('acl.grantRole')}
              <select value={grantRole} onChange={(event) => setGrantRole(event.target.value as GrantRole)}>
                <option value="viewer">{t('devices.role.viewer')}</option>
                <option value="editor">{t('devices.role.editor')}</option>
              </select>
            </label>
            {grantRole === 'editor' ? (
              <p className="field-help full-row" role="alert">{t('acl.deviceEditorWarning')}</p>
            ) : null}
            <ErrorNotice error={saveGrant.error ?? revokeGrant.error} />
            <div className="form-actions full-row">
              <button className="primary-button" disabled={saveGrant.isPending || !grantSubjectId.trim()}>
                {t('acl.addGrant')}
              </button>
            </div>
          </form>
          <ul>
            {grants.data?.map((grant) => (
              <li key={`${grant.subject_kind}:${grant.subject_id}`}>
                <span>
                  <strong>{grant.subject_label ?? grant.subject_id}</strong>{' '}
                  <small>{t(`acl.subject.${grant.subject_kind}`)} · {t(`devices.role.${grant.role}`)}</small>
                </span>
                <button
                  type="button"
                  className="secondary-button"
                  disabled={revokeGrant.isPending}
                  onClick={() => revokeGrant.mutate(grant)}
                >
                  {t('acl.revokeGrant')}
                </button>
              </li>
            ))}
          </ul>
          {eligibleTransferTargets.length > 0 ? (
            <div className="form-grid">
              <label>
                {t('acl.transferOwner')}
                <select value={transferTargetId} onChange={(event) => setTransferTargetId(event.target.value)}>
                  <option value="">{t('acl.selectEditor')}</option>
                  {eligibleTransferTargets.map((grant) => (
                    <option key={grant.subject_id} value={grant.subject_id}>
                      {grant.subject_label ?? grant.subject_id}
                    </option>
                  ))}
                </select>
              </label>
              <ErrorNotice error={transferOwnership.error} />
              <button
                type="button"
                className="secondary-button"
                disabled={transferOwnership.isPending || !transferTargetId}
                onClick={() => transferOwnership.mutate()}
              >
                {t('acl.confirmTransfer')}
              </button>
            </div>
          ) : null}
        </Card>
        ) : null}
        {device.can_manage ? (
        <Card title={t('devices.tokenAndDevice')} tone="danger">
          <div className="danger-actions">
            {confirmRegenerate ? (
              <>
                <span>{t('devices.regenerateWarning')}</span>
                <button className="danger-button" onClick={() => regenerate.mutate()} disabled={regenerate.isPending}>{t('devices.confirmRegenerate')}</button>
                <button className="secondary-button" onClick={() => setConfirmRegenerate(false)} disabled={regenerate.isPending}>{t('common.cancel')}</button>
              </>
            ) : (
              <button className="secondary-button" onClick={() => setConfirmRegenerate(true)}>{t('devices.regenerateToken')}</button>
            )}
            {confirmDelete ? (
              <><span>{t('devices.deleteWarning')}</span><button className="danger-button" onClick={() => remove.mutate()}>{t('devices.confirmDelete')}</button></>
            ) : <button className="danger-button" onClick={() => setConfirmDelete(true)}>{t('devices.deleteDevice')}</button>}
          </div>
          <ErrorNotice error={regenerate.error ?? remove.error} />
        </Card>
        ) : null}
      </div>
    </div>
  )
}
