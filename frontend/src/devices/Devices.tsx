import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Check,
  Copy,
  Download,
  KeyRound,
  Laptop,
  Plug,
  Plus,
  RefreshCw,
  Shield,
  Terminal,
  Trash2,
} from 'lucide-react'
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
import { cn } from '../ui/cn'

type ResourceGrant = components['schemas']['ResourceGrantResponse']
type ChannelBinding = components['schemas']['ChannelBindingResponse']
type GrantSubjectKind = components['schemas']['GrantSubjectKind']
type GrantRole = components['schemas']['GrantRole']
type DevicePairingCode = components['schemas']['DevicePairingCodeResponse']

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

function defaultServerAddress(): string {
  return typeof window !== 'undefined' && window.location?.origin ? window.location.origin : ''
}

function ServerAddressCopy({ address, compact = false }: { address: string; compact?: boolean }): ReactNode {
  const { t } = useTranslation()
  const [copyState, setCopyState] = useState<'idle' | 'copied' | 'failed'>('idle')

  const copy = async (): Promise<void> => {
    try {
      await navigator.clipboard.writeText(address)
      setCopyState('copied')
    } catch {
      setCopyState('failed')
    }
  }

  if (!address) return null

  if (compact) {
    return (
      <span className="inline-flex flex-wrap items-center gap-2">
        <code className="break-all">{address}</code>
        <button
          type="button"
          className="secondary-button h-7 px-2.5 text-[12px]"
          aria-live="polite"
          onClick={() => void copy()}
        >
          {copyState === 'copied' ? <Check className="h-3.5 w-3.5 text-[var(--success)]" aria-hidden="true" /> : <Copy className="h-3.5 w-3.5" aria-hidden="true" />}
          <span>{copyState === 'copied' ? t('devices.copiedServerAddress') : copyState === 'failed' ? t('devices.copyFailed') : t('devices.copyServerAddress')}</span>
        </button>
      </span>
    )
  }

  return (
    <div className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-[var(--border)] bg-[var(--surface)] px-4 py-3 shadow-[var(--shadow-sm)]">
      <div className="min-w-0 flex-1 space-y-0.5">
        <div className="text-[12px] font-medium text-[var(--ink-muted)]">{t('devices.serverAddress')}</div>
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <code className="break-all text-[13px] font-medium text-[var(--ink)]">{address}</code>
          <span className="text-[12px] text-[var(--ink-muted)]">{t('devices.serverAddressHelp')}</span>
        </div>
      </div>
      <button
        type="button"
        className="secondary-button h-8 shrink-0 px-3 text-[12.5px]"
        aria-live="polite"
        onClick={() => void copy()}
      >
        {copyState === 'copied' ? <Check className="h-3.5 w-3.5 text-[var(--success)]" aria-hidden="true" /> : <Copy className="h-3.5 w-3.5" aria-hidden="true" />}
        <span>{copyState === 'copied' ? t('devices.copiedServerAddress') : copyState === 'failed' ? t('devices.copyFailed') : t('devices.copyServerAddress')}</span>
      </button>
    </div>
  )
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
    <div className="secret-once rounded-xl border border-[var(--brand-border)] bg-[var(--brand-soft)]/50 p-3">
      <code className="border-0 bg-[var(--surface)]">{token}</code>
      <div className="secret-actions">
        <button type="button" className="secondary-button h-9" aria-live="polite" onClick={() => void copy()}>
          {copyState === 'copied' ? <Check className="h-3.5 w-3.5 text-[var(--success)]" aria-hidden="true" /> : <Copy className="h-3.5 w-3.5" aria-hidden="true" />}
          <span>{copyState === 'copied' ? t('devices.copiedToken') : copyState === 'failed' ? t('devices.copyFailed') : t('devices.copyToken')}</span>
        </button>
        <button type="button" className="primary-button h-9" onClick={onDismiss}>{t('devices.savedToken')}</button>
      </div>
    </div>
  )
}

function PairingCommandPanel({
  pairing,
  onRegenerate,
  regenerating = false,
}: {
  pairing: DevicePairingCode
  onRegenerate?: () => void
  regenerating?: boolean
}): ReactNode {
  const { t, i18n } = useTranslation()
  const [osTab, setOsTab] = useState<'unix' | 'windows'>(() => (
    typeof navigator !== 'undefined' && /win/i.test(navigator.userAgent) ? 'windows' : 'unix'
  ))
  const [copyState, setCopyState] = useState<'idle' | 'copied' | 'failed'>('idle')
  const command = osTab === 'unix' ? pairing.commands.unix : pairing.commands.powershell

  const copyCommand = async (): Promise<void> => {
    try {
      await navigator.clipboard.writeText(command)
      setCopyState('copied')
    } catch {
      setCopyState('failed')
    }
  }

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2" role="tablist" aria-label={t('devices.quickPairTitle')}>
        <button
          type="button"
          role="tab"
          aria-selected={osTab === 'unix'}
          className={osTab === 'unix' ? 'primary-button h-8 px-3 text-[12.5px]' : 'secondary-button h-8 px-3 text-[12.5px]'}
          onClick={() => { setOsTab('unix'); setCopyState('idle') }}
        >
          {t('devices.pairOsUnix')}
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={osTab === 'windows'}
          className={osTab === 'windows' ? 'primary-button h-8 px-3 text-[12.5px]' : 'secondary-button h-8 px-3 text-[12.5px]'}
          onClick={() => { setOsTab('windows'); setCopyState('idle') }}
        >
          {t('devices.pairOsWindows')}
        </button>
        {onRegenerate ? (
          <button
            type="button"
            className="secondary-button h-8 px-3 text-[12.5px] sm:ml-auto"
            disabled={regenerating}
            onClick={onRegenerate}
          >
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            <span>{regenerating ? t('devices.generatingPairCode') : t('devices.generatePairCode')}</span>
          </button>
        ) : null}
      </div>
      <div className="secret-once rounded-xl border border-[var(--brand-border)] bg-[var(--brand-soft)]/50 p-3">
        <code className="border-0 bg-[var(--surface)] break-all">{command}</code>
        <div className="secret-actions">
          <button type="button" className="primary-button h-9" aria-live="polite" onClick={() => void copyCommand()}>
            {copyState === 'copied' ? <Check className="h-3.5 w-3.5" aria-hidden="true" /> : <Copy className="h-3.5 w-3.5" aria-hidden="true" />}
            <span>{copyState === 'copied' ? t('devices.copiedCommand') : copyState === 'failed' ? t('devices.copyFailed') : t('devices.copyCommand')}</span>
          </button>
        </div>
      </div>
      <p className="m-0 text-[12.5px] text-[var(--ink-muted)]">
        {t('devices.pairExpiresAt', { time: new Date(pairing.expires_at).toLocaleString(i18n.language) })}
      </p>
      <p className="m-0 text-[12.5px] text-[var(--ink-muted)]">
        {osTab === 'unix'
          ? t('devices.pairGatekeeperHint')
          : t('devices.pairSmartScreenHint')}
      </p>
    </div>
  )
}

export function DeviceListPage(): ReactNode {
  const { t } = useTranslation()
  const client = useQueryClient()
  const devices = useQuery(deviceListQuery())
  const [showCreate, setShowCreate] = useState(false)
  const [issuedToken, setIssuedToken] = useState<{ name: string; token: string } | null>(null)
  const [issuedPairing, setIssuedPairing] = useState<DevicePairingCode | null>(null)
  const generatePairing = useMutation({
    mutationFn: (deviceName: string) => apiJson<DevicePairingCode>(
      `/api/devices/${encodeURIComponent(deviceName)}/pairing-codes`,
      { method: 'POST' },
    ),
    onSuccess: (pairing) => {
      setIssuedPairing(pairing)
    },
  })
  const createDevice = useMutation({
    mutationFn: (body: Record<string, unknown>) => apiJson<{ token: string; device: Device }>('/api/devices', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
    onSuccess: (result) => {
      setIssuedToken({ name: result.device.name, token: result.token })
      setIssuedPairing(null)
      setShowCreate(false)
      void client.invalidateQueries({ queryKey: DEVICES_KEY })
      generatePairing.mutate(result.device.name)
    },
  })

  const submit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    createDevice.mutate({
      name: String(data.get('name') ?? ''),
      workspace_path: String(data.get('workspace_path') ?? '~/openoctopus/workspace'),
      allow_exec: data.get('allow_exec') === 'on',
      allow_file_write: data.get('allow_file_write') === 'on',
      allow_web_fetch: data.get('allow_web_fetch') === 'on',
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
            <a className="secondary-button" href="https://github.com/Zpoteiti/OpenOctopus/releases" target="_blank" rel="noreferrer">
              <Download className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{t('devices.downloadClient')}</span>
            </a>
            <button className="secondary-button" data-testid="devices-refresh" onClick={() => void devices.refetch()}>
              <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{t('common.refresh')}</span>
            </button>
            <button className="primary-button" aria-label={t('devices.add')} onClick={() => setShowCreate(true)}>
              <Plus className="h-4 w-4" aria-hidden="true" />
              <span>{t('devices.add')}</span>
            </button>
          </>
        )}
      />
      <div className="settings-stack">
        <ServerAddressCopy address={issuedPairing?.server_url || defaultServerAddress()} />
        {issuedToken ? (
          <Card title={t('devices.tokenTitle', { name: issuedToken.name })} description={t('devices.quickPairDescription')}>
            <div className="space-y-4">
              {issuedPairing ? (
                <PairingCommandPanel
                  key={issuedPairing.code}
                  pairing={issuedPairing}
                  regenerating={generatePairing.isPending}
                  onRegenerate={() => generatePairing.mutate(issuedToken.name)}
                />
              ) : generatePairing.isPending ? (
                <p className="m-0 text-[13px] text-[var(--ink-muted)]">{t('devices.generatingPairCode')}</p>
              ) : null}
              <ErrorNotice error={generatePairing.error} />
              <div className="space-y-2 border-t border-[var(--border)] pt-3">
                <p className="m-0 text-[13px] font-medium text-[var(--ink-secondary)]">{t('devices.pairFallbackToken')}</p>
                <p className="m-0 text-[12.5px] text-[var(--ink-muted)]">{t('devices.tokenOnce')}</p>
                <IssuedToken
                  key={issuedToken.token}
                  token={issuedToken.token}
                  onDismiss={() => {
                    setIssuedToken(null)
                    setIssuedPairing(null)
                  }}
                />
              </div>
            </div>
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
              <fieldset className="full-row m-0 border-0 p-0">
                <legend className="m-0 mb-1 text-[13px] font-medium text-[var(--ink-secondary)]">{t('devices.capabilitiesTitle')}</legend>
                <label className="toggle-field">
                  <input name="allow_exec" type="checkbox" defaultChecked />
                  {t('devices.allowExec')}
                </label>
                <label className="toggle-field">
                  <input name="allow_file_write" type="checkbox" defaultChecked />
                  {t('devices.allowFileWrite')}
                </label>
                <label className="toggle-field">
                  <input name="allow_web_fetch" type="checkbox" defaultChecked />
                  {t('devices.allowWebFetch')}
                </label>
                <p className="field-help full-row m-0 mt-1">{t('devices.capabilitiesHelp')}</p>
              </fieldset>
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
            <Link
              className="group block rounded-2xl border border-[var(--border)] bg-[var(--surface)] p-4 shadow-[var(--shadow-sm)] transition-all hover:-translate-y-0.5 hover:border-[var(--brand-border)] hover:shadow-[var(--shadow-md)] sm:p-5"
              to={`/devices/${device.name}`}
              key={device.id}
            >
              <div className="flex items-center justify-between gap-2">
                <span
                  aria-hidden="true"
                  className={cn(
                    'inline-flex h-9 w-9 items-center justify-center rounded-xl border',
                    device.online
                      ? 'border-[var(--brand-border)] bg-[var(--brand-soft)] text-[var(--brand-ink)]'
                      : 'border-[var(--border)] bg-[var(--sidebar)] text-[var(--ink-muted)]',
                  )}
                >
                  {device.role === 'owner' ? <Laptop className="h-4.5 w-4.5" /> : <Shield className="h-4.5 w-4.5" />}
                </span>
                <div className="flex items-center gap-1.5">
                  <StatusBadge>{t(`devices.role.${device.role}`)}</StatusBadge>
                  {!device.allow_exec && !device.allow_file_write && !device.allow_web_fetch ? (
                    <StatusBadge tone="warning">{t('devices.readOnlyBadge')}</StatusBadge>
                  ) : (
                    <>
                      {!device.allow_exec ? <StatusBadge tone="danger">{t('devices.execOff')}</StatusBadge> : null}
                      {!device.allow_file_write ? <StatusBadge tone="danger">{t('devices.fileWriteOff')}</StatusBadge> : null}
                      {!device.allow_web_fetch ? <StatusBadge tone="danger">{t('devices.webFetchOff')}</StatusBadge> : null}
                    </>
                  )}
                  <StatusBadge tone={device.online ? 'success' : 'neutral'}>
                    <span
                      aria-hidden="true"
                      className={cn('h-1.5 w-1.5 rounded-full', device.online ? 'bg-[var(--brand)]' : 'bg-[var(--ink-muted)]/60')}
                    />
                    {device.online ? t('common.online') : t('common.offline')}
                  </StatusBadge>
                </div>
              </div>

              <h2 className="mb-1 mt-4 truncate text-[16.5px] font-semibold tracking-[-0.015em] text-[var(--ink)] group-hover:text-[var(--brand-ink)]">
                {device.name}
              </h2>
              <p className="m-0 truncate font-mono text-[12px] text-[var(--ink-muted)]">
                {device.workspace_path}
              </p>

              <dl className="mt-4 grid grid-cols-3 gap-2 border-t border-[var(--border)] pt-3.5">
                <div className="min-w-0">
                  <dt className="text-[11px] font-medium text-[var(--ink-muted)]">{t('devices.owner')}</dt>
                  <dd className="m-0 mt-0.5 truncate text-[13px] font-medium text-[var(--ink)]">{device.owner_name ?? device.owner_id}</dd>
                </div>
                <div className="min-w-0">
                  <dt className="text-[11px] font-medium text-[var(--ink-muted)]">MCP</dt>
                  <dd className="m-0 mt-0.5 font-mono text-[13px] font-semibold text-[var(--ink)] tabular-nums">{device.mcp_config_count}</dd>
                </div>
                <div className="min-w-0">
                  <dt className="text-[11px] font-medium text-[var(--ink-muted)]">{t('devices.configVersion')}</dt>
                  <dd className="m-0 mt-0.5 font-mono text-[13px] font-semibold text-[var(--ink)] tabular-nums">v{device.config_revision}</dd>
                </div>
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
  const [detailPairing, setDetailPairing] = useState<DevicePairingCode | null>(null)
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
  const toggleCapability = useMutation({
    mutationFn: (body: DeviceConfigPatch) => apiJson<DeviceConfig>(`/api/devices/${encodeURIComponent(name)}/config`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),
    onSuccess: async () => {
      setPolicyRevision(null)
      await client.invalidateQueries({ queryKey: DEVICES_KEY })
      await client.invalidateQueries({ queryKey: ['device-config', name] })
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
  const generateDetailPairing = useMutation({
    mutationFn: () => apiJson<DevicePairingCode>(
      `/api/devices/${encodeURIComponent(name)}/pairing-codes`,
      { method: 'POST' },
    ),
    onSuccess: (pairing) => {
      setDetailPairing(pairing)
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
            <div className="sm:col-span-2"><dt>{t('devices.serverAddress')}</dt><dd><ServerAddressCopy address={detailPairing?.server_url || defaultServerAddress()} compact /></dd></div>
          </dl>
        </Card>
        {device.can_manage ? (
        <Card title={t('devices.capabilitiesTitle')} description={t('devices.capabilitiesHelp')}>
          <fieldset className="form-grid m-0 border-0 p-0" disabled={toggleCapability.isPending}>
            <legend className="sr-only">{t('devices.capabilitiesTitle')}</legend>
            <label className="toggle-field">
              <input
                type="checkbox"
                checked={device.allow_exec}
                data-testid="device-allow-exec"
                onChange={(event) => toggleCapability.mutate({
                  base_config_revision: device.config_revision,
                  allow_exec: event.target.checked,
                })}
              />
              {t('devices.allowExec')}
            </label>
            <p className="field-help full-row m-0">{t('devices.allowExecHelp')}</p>
            <label className="toggle-field">
              <input
                type="checkbox"
                checked={device.allow_file_write}
                data-testid="device-allow-file-write"
                onChange={(event) => toggleCapability.mutate({
                  base_config_revision: device.config_revision,
                  allow_file_write: event.target.checked,
                })}
              />
              {t('devices.allowFileWrite')}
            </label>
            <p className="field-help full-row m-0">{t('devices.allowFileWriteHelp')}</p>
            <label className="toggle-field">
              <input
                type="checkbox"
                checked={device.allow_web_fetch}
                data-testid="device-allow-web-fetch"
                onChange={(event) => toggleCapability.mutate({
                  base_config_revision: device.config_revision,
                  allow_web_fetch: event.target.checked,
                })}
              />
              {t('devices.allowWebFetch')}
            </label>
            <p className="field-help full-row m-0">{t('devices.allowWebFetchHelp')}</p>
            <ErrorNotice error={toggleCapability.error} />
          </fieldset>
        </Card>
        ) : null}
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
          actions={(
            <Link className="secondary-button" to={`/devices/${device.name}/mcp`}>
              <Plug className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{t('devices.manageMcp')}</span>
            </Link>
          )}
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
          {grants.data?.length ? (
            <ul className="m-0 mt-5 divide-y divide-[var(--border)] border-t border-[var(--border)] list-none p-0">
              {grants.data.map((grant) => (
                <li key={`${grant.subject_kind}:${grant.subject_id}`} className="flex flex-wrap items-center justify-between gap-3 py-3">
                  <span>
                    <strong className="block text-[13.5px] font-medium text-[var(--ink)]">{grant.subject_label ?? grant.subject_id}</strong>
                    <small className="text-[12.5px] text-[var(--ink-muted)]">{t(`acl.subject.${grant.subject_kind}`)} · {t(`devices.role.${grant.role}`)}</small>
                  </span>
                  <button
                    type="button"
                    className="danger-button h-8 px-3 text-[12.5px]"
                    disabled={revokeGrant.isPending}
                    onClick={() => revokeGrant.mutate(grant)}
                  >
                    {t('acl.revokeGrant')}
                  </button>
                </li>
              ))}
            </ul>
          ) : null}
          {eligibleTransferTargets.length > 0 ? (
            <div className="mt-5 flex flex-wrap items-end gap-3 border-t border-[var(--border)] pt-5">
              <label className="grid w-full min-w-0 flex-1 gap-1.5 text-[13px] font-medium text-[var(--ink)] sm:min-w-[220px]">
                <span>{t('acl.transferOwner')}</span>
                <select
                  className="h-9 rounded-lg border border-[var(--border-strong)] bg-[var(--field)] px-3 text-[13.5px] font-normal text-[var(--ink)]"
                  value={transferTargetId}
                  onChange={(event) => setTransferTargetId(event.target.value)}
                >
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
                className="secondary-button h-9"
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
        <Card title={t('devices.quickPairTitle')} description={t('devices.quickPairDescription')}>
          <div className="space-y-3">
            {detailPairing ? (
              <PairingCommandPanel
                key={detailPairing.code}
                pairing={detailPairing}
                regenerating={generateDetailPairing.isPending}
                onRegenerate={() => generateDetailPairing.mutate()}
              />
            ) : (
              <button
                type="button"
                className="primary-button"
                disabled={generateDetailPairing.isPending}
                onClick={() => generateDetailPairing.mutate()}
              >
                <Terminal className="h-4 w-4" aria-hidden="true" />
                <span>{generateDetailPairing.isPending ? t('devices.generatingPairCode') : t('devices.generatePairCode')}</span>
              </button>
            )}
            <ErrorNotice error={generateDetailPairing.error} />
          </div>
        </Card>
        ) : null}
        {device.can_manage ? (
        <Card title={t('devices.tokenAndDevice')} tone="danger">
          <div className="danger-actions">
            {confirmRegenerate ? (
              <>
                <span className="text-[13px] text-[var(--ink-secondary)]">{t('devices.regenerateWarning')}</span>
                <button className="danger-button" onClick={() => regenerate.mutate()} disabled={regenerate.isPending}>{t('devices.confirmRegenerate')}</button>
                <button className="secondary-button" onClick={() => setConfirmRegenerate(false)} disabled={regenerate.isPending}>{t('common.cancel')}</button>
              </>
            ) : (
              <button className="secondary-button" onClick={() => setConfirmRegenerate(true)}>
                <KeyRound className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{t('devices.regenerateToken')}</span>
              </button>
            )}
            {confirmDelete ? (
              <>
                <span className="text-[13px] text-[var(--danger)]">{t('devices.deleteWarning')}</span>
                <button className="danger-button" onClick={() => remove.mutate()}>{t('devices.confirmDelete')}</button>
              </>
            ) : (
              <button className="danger-button" onClick={() => setConfirmDelete(true)}>
                <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{t('devices.deleteDevice')}</span>
              </button>
            )}
          </div>
          <ErrorNotice error={regenerate.error ?? remove.error} />
          {issuedToken ? (
            <div className="mt-4 space-y-2 border-t border-[var(--border)] pt-4" data-testid="regenerated-token-panel">
              <p className="m-0 text-[13.5px] font-semibold text-[var(--ink)]">{t('devices.newToken')}</p>
              <p className="m-0 text-[12.5px] text-[var(--ink-muted)]">{t('devices.oldTokenInvalid')}</p>
              <IssuedToken key={issuedToken} token={issuedToken} onDismiss={() => setIssuedToken(null)} />
            </div>
          ) : null}
        </Card>
        ) : null}
      </div>
    </div>
  )
}
