import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { type FormEvent, type ReactNode, useContext, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Link, useNavigate, useParams } from 'react-router-dom'

import { apiJson } from '../api/client'
import type {
  Device,
  DeviceConfig,
  DeviceConfigPatch,
} from '../api/types'
import { AuthenticatedUserContext } from '../auth/context'
import { Card, ErrorNotice, PageHeader, StatusBadge } from '../components/Page'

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
  const currentUser = useContext(AuthenticatedUserContext)
  const isAdmin = Boolean(currentUser?.is_admin)
  const client = useQueryClient()
  const devices = useQuery(deviceListQuery())
  const [showCreate, setShowCreate] = useState(false)
  const [createScope, setCreateScope] = useState<'personal' | 'shared'>('personal')
  const [issuedToken, setIssuedToken] = useState<{ name: string; token: string } | null>(null)
  const createDevice = useMutation({
    mutationFn: (body: Record<string, unknown>) => apiJson<{ token: string; device: Device }>('/api/devices', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
    onSuccess: (result) => {
      setIssuedToken({ name: result.device.name, token: result.token })
      setShowCreate(false)
      setCreateScope('personal')
      void client.invalidateQueries({ queryKey: DEVICES_KEY })
    },
  })

  const submit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    const scope = isAdmin ? createScope : 'personal'
    createDevice.mutate({
      name: String(data.get('name') ?? ''),
      scope,
      ...(scope === 'personal'
        ? { group_exposure: String(data.get('group_exposure') ?? 'private') }
        : { shared_access: String(data.get('shared_access') ?? 'all_users') }),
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
              {isAdmin ? (
                <label>
                  {t('devices.scope')}
                  <select name="scope" value={createScope} onChange={(event) => setCreateScope(event.target.value as 'personal' | 'shared')}>
                    <option value="personal">{t('devices.scopePersonal')}</option>
                    <option value="shared">{t('devices.scopeShared')}</option>
                  </select>
                </label>
              ) : null}
              {createScope === 'personal' ? (
                <label>
                  {t('devices.groupExposure')}
                  <select name="group_exposure" defaultValue="private">
                    <option value="private">{t('devices.groupExposurePrivate')}</option>
                    <option value="files_read">{t('devices.groupExposureFilesRead')}</option>
                    <option value="full">{t('devices.groupExposureFull')}</option>
                  </select>
                </label>
              ) : (
                <label>
                  {t('devices.sharedAccess')}
                  <select name="shared_access" defaultValue="all_users">
                    <option value="all_users">{t('devices.sharedAccessAllUsers')}</option>
                    <option value="bound_channels_only">{t('devices.sharedAccessBoundChannels')}</option>
                  </select>
                </label>
              )}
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
                <span className="device-glyph" aria-hidden="true">{device.scope === 'shared' ? 'TEAM' : 'PC'}</span>
                <StatusBadge>{device.scope === 'shared' ? t('devices.scopeShared') : t('devices.scopePersonal')}</StatusBadge>
                <StatusBadge tone={device.online ? 'success' : 'neutral'}>{device.online ? t('common.online') : t('common.offline')}</StatusBadge>
              </div>
              <h2>{device.name}</h2>
              <p>{device.workspace_path}</p>
              <dl className="compact-stats">
                <div><dt>MCP</dt><dd>{device.mcp_config_count}</dd></div>
                <div><dt>{t('devices.providerVisible')}</dt><dd>{device.mcp_provider_visible_capability_count}</dd></div>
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
  const config = useQuery({
    queryKey: ['device-config', name],
    queryFn: () => apiJson<DeviceConfig>(`/api/devices/${encodeURIComponent(name)}/config`),
    enabled: Boolean(name),
  })
  const device = devices.data?.find((candidate) => candidate.name === name)
  const [issuedToken, setIssuedToken] = useState<string | null>(null)
  const [confirmRegenerate, setConfirmRegenerate] = useState(false)
  const [confirmDelete, setConfirmDelete] = useState(false)
  const [policyRevision, setPolicyRevision] = useState<number | null>(null)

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

  if (devices.isPending || config.isPending) return <p className="page-status">{t('devices.loadingConfig')}</p>
  if (!device) return <div className="page-scroll"><PageHeader title={t('devices.notFound')} /><ErrorNotice error={devices.error} /></div>

  const exposureLabel = (value: Device['group_exposure']): string => {
    if (value === 'files_read') return t('devices.groupExposureFilesRead')
    if (value === 'full') return t('devices.groupExposureFull')
    return t('devices.groupExposurePrivate')
  }
  const sharedAccessLabel = (value: Device['shared_access']): string => (
    value === 'bound_channels_only'
      ? t('devices.sharedAccessBoundChannels')
      : t('devices.sharedAccessAllUsers')
  )

  const markDirty = (): void => {
    setPolicyRevision((current) => current ?? device.config_revision)
  }
  const submit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    const rawExposure = data.get('group_exposure')
    const rawSharedAccess = data.get('shared_access')
    save.mutate({
      base_config_revision: policyRevision ?? device.config_revision,
      name: String(data.get('name') ?? device.name),
      ...(device.scope === 'personal' && rawExposure
        ? { group_exposure: String(rawExposure) as Device['group_exposure'] }
        : {}),
      ...(device.scope === 'shared' && rawSharedAccess
        ? { shared_access: String(rawSharedAccess) as Device['shared_access'] }
        : {}),
      workspace_path: String(data.get('workspace_path') ?? ''),
      restrict_to_workspace: data.get('restrict_to_workspace') === 'on',
      shell_timeout_max: Number(data.get('shell_timeout_max')),
      env_allowlist: lines(data.get('env_allowlist')).flatMap((item) => item.split(',').map((part) => part.trim()).filter(Boolean)),
      ssrf_denylist: lines(data.get('ssrf_denylist')),
    })
  }

  return (
    <div className="page-scroll">
      <PageHeader
        eyebrow={t('devices.eyebrow')}
        title={device.name}
        description={t('devices.routeDescription')}
        actions={(
          <>
            <StatusBadge>{device.scope === 'shared' ? t('devices.scopeShared') : t('devices.scopePersonal')}</StatusBadge>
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
        {!device.can_manage ? <p className="field-help">{t('devices.readOnlyShared')}</p> : null}
        <Card title={t('devices.information')}>
          <dl className="detail-grid">
            <div><dt>{t('devices.scope')}</dt><dd>{device.scope === 'shared' ? t('devices.scopeShared') : t('devices.scopePersonal')}</dd></div>
            {device.scope === 'shared'
              ? <div><dt>{t('devices.sharedAccess')}</dt><dd>{sharedAccessLabel(device.shared_access)}</dd></div>
              : <div><dt>{t('devices.groupExposure')}</dt><dd>{exposureLabel(device.group_exposure)}</dd></div>}
            <div><dt>{t('devices.tokenHint')}</dt><dd><code>{device.token_hint}</code></dd></div>
            <div><dt>{t('devices.configVersion')}</dt><dd>{config.data?.device.config_revision ?? device.config_revision}</dd></div>
            <div><dt>{t('devices.createdAt')}</dt><dd>{new Date(device.created_at).toLocaleString(i18n.language)}</dd></div>
          </dl>
        </Card>
        {device.can_manage ? (
        <Card title={t('devices.workspaceExec')} description={t('devices.workspaceExecHelp')}>
          <form key={policyRevision ?? device.config_revision} className="form-grid" onChange={markDirty} onFocusCapture={markDirty} onSubmit={submit}>
            <label>{t('devices.name')}<input name="name" defaultValue={device.name} required /></label>
            {device.scope === 'personal' ? (
              <label>
                {t('devices.groupExposure')}
                <select name="group_exposure" defaultValue={device.group_exposure}>
                  <option value="private">{t('devices.groupExposurePrivate')}</option>
                  <option value="files_read">{t('devices.groupExposureFilesRead')}</option>
                  <option value="full">{t('devices.groupExposureFull')}</option>
                </select>
              </label>
            ) : (
              <label>
                {t('devices.sharedAccess')}
                <select name="shared_access" defaultValue={device.shared_access}>
                  <option value="all_users">{t('devices.sharedAccessAllUsers')}</option>
                  <option value="bound_channels_only">{t('devices.sharedAccessBoundChannels')}</option>
                </select>
              </label>
            )}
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
        <Card
          title={t('devices.mcpTitle')}
          description={t('devices.mcpSummary', { configs: device.mcp_config_count, capabilities: device.mcp_provider_visible_capability_count })}
          actions={<Link className="secondary-button" to={`/devices/${device.name}/mcp`}>{t('devices.manageMcp')}</Link>}
        ><p className="field-help">{t('devices.mcpValidation')}</p></Card>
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
