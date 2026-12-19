import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { BarChart3 } from 'lucide-react'
import { type FormEvent, type ReactNode, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Link, NavLink, useNavigate } from 'react-router-dom'

import { apiJson } from '../api/client'
import type {
  AdminConfig,
  AdminUser,
} from '../api/types'
import { useAuthenticatedUser } from '../auth/context'
import { Card, ErrorNotice, PageHeader, StatusBadge } from '../components/Page'
import { formatCompactTokens } from '../usage/format'

const ADMIN_CONFIG_KEY = ['admin-config'] as const
const USER_PAGE_SIZE = 50

function lines(value: FormDataEntryValue | null): string[] {
  return String(value ?? '').split('\n').map((item) => item.trim()).filter(Boolean)
}

function addText(body: Record<string, unknown>, key: string, value: FormDataEntryValue | null): void {
  const text = String(value ?? '').trim()
  if (text) body[key] = text
}

function addNumber(body: Record<string, unknown>, key: string, value: FormDataEntryValue | null): void {
  const text = String(value ?? '').trim()
  if (text) body[key] = Number(text)
}

function addNullableNumber(body: Record<string, unknown>, key: string, value: FormDataEntryValue | null): void {
  const text = String(value ?? '').trim()
  body[key] = text ? Number(text) : null
}

export function AdminSettingsPage(): ReactNode {
  const { t } = useTranslation()
  const client = useQueryClient()
  const config = useQuery({
    queryKey: ADMIN_CONFIG_KEY,
    queryFn: () => apiJson<AdminConfig>('/api/admin/config'),
  })
  const browserMetrics = useQuery({
    queryKey: ['admin-browser-metrics'],
    queryFn: ({ signal }) =>
      apiJson<{ browser: { active_sessions: number; waiting_sessions: number; max_concurrency: number } }>(
        '/api/admin/runtime-metrics',
        { signal },
      ),
    enabled: Boolean(config.data?.browser_configured),
    refetchInterval: 5000,
  })
  const patchConfig = useMutation({
    mutationFn: (body: Record<string, unknown>) => apiJson<AdminConfig>('/api/admin/config', {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),
    onSuccess: (result) => client.setQueryData(ADMIN_CONFIG_KEY, result),
  })

  if (config.isPending) return <p className="page-status">{t('admin.loading')}</p>
  if (!config.data) return <div className="page-scroll"><PageHeader title={t('admin.settings')} /><ErrorNotice error={config.error} /></div>
  const value = config.data

  const saveProvider = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    const body: Record<string, unknown> = { llm_max_output_tokens: Number(data.get('llm_max_output_tokens')) }
    addText(body, 'llm_protocol', data.get('llm_protocol'))
    addText(body, 'llm_endpoint', data.get('llm_endpoint'))
    const apiKey = String(data.get('llm_api_key') ?? '')
    if (apiKey) body.llm_api_key = apiKey
    addText(body, 'llm_model', data.get('llm_model'))
    addNumber(body, 'llm_max_context_tokens', data.get('llm_max_context_tokens'))
    addNumber(body, 'llm_compaction_threshold_tokens', data.get('llm_compaction_threshold_tokens'))
    addNumber(body, 'llm_max_concurrent_requests', data.get('llm_max_concurrent_requests'))
    patchConfig.mutate(body)
  }
  const saveQuota = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    patchConfig.mutate({
      quota_bytes: Math.round(Number(data.get('quota_mib')) * 1024 * 1024),
      shared_workspace_quota_bytes: Math.round(Number(data.get('shared_quota_mib')) * 1024 * 1024),
    })
  }
  const saveFetch = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    patchConfig.mutate({ web_fetch_denylist: lines(new FormData(event.currentTarget).get('web_fetch_denylist')) })
  }
  const saveWebSearch = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    patchConfig.mutate({ web_search_enabled: Boolean(data.get('web_search_enabled')) })
  }
  const saveBrowser = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    patchConfig.mutate({ browser_enabled: Boolean(data.get('browser_enabled')) })
  }
  const saveSharedSearchKeys = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    const body: Record<string, unknown> = {}
    addText(body, 'exa_api_key', data.get('exa_api_key'))
    addText(body, 'youdotcom_api_key', data.get('youdotcom_api_key'))
    if (Object.keys(body).length) patchConfig.mutate(body)
  }
  const saveDefender = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    patchConfig.mutate({
      prompt_injection_defender_enabled: Boolean(data.get('prompt_injection_defender_enabled')),
    })
  }
  const saveToolCallJudge = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    patchConfig.mutate({
      tool_call_judge_enabled: Boolean(data.get('tool_call_judge_enabled')),
    })
  }
  const saveCloudSandbox = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    patchConfig.mutate({
      cloud_sandbox_enabled: Boolean(data.get('cloud_sandbox_enabled')),
    })
  }
  const saveSpendLimits = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    const body: Record<string, unknown> = {}
    addNullableNumber(body, 'spend_daily_usd_limit', data.get('spend_daily_usd_limit'))
    addNullableNumber(body, 'spend_daily_token_limit', data.get('spend_daily_token_limit'))
    addNullableNumber(body, 'spend_monthly_usd_limit', data.get('spend_monthly_usd_limit'))
    addNullableNumber(body, 'spend_monthly_token_limit', data.get('spend_monthly_token_limit'))
    patchConfig.mutate(body)
  }
  const saveDefaultSoul = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    patchConfig.mutate({ default_soul: String(new FormData(event.currentTarget).get('default_soul') ?? '') })
  }

  return (
    <div className="page-scroll">
      <PageHeader eyebrow={t('nav.admin')} title={t('admin.settings')} description={t('admin.settingsDescription')} actions={<AdminTabs />} />
      <ErrorNotice error={patchConfig.error} />
      <div className="settings-stack">
        <Card title={t('admin.defaultSoul')} description={t('admin.defaultSoulDescription')}>
          <form className="form-grid" onSubmit={saveDefaultSoul}>
            <label className="full-row">{t('admin.defaultSoul')}<textarea name="default_soul" rows={6} maxLength={32000} defaultValue={value.default_soul} required /></label>
            <div className="form-actions full-row"><button className="primary-button" disabled={patchConfig.isPending}>{t('admin.saveDefaultSoul')}</button></div>
          </form>
        </Card>
        <Card title={t('admin.provider')} description={t('admin.providerDescription')}>
          <form className="form-grid" onSubmit={saveProvider}>
            <label className="full-row">{t('admin.protocol')}<select name="llm_protocol" defaultValue={value.llm_protocol}><option value="anthropic">Anthropic Messages</option><option value="openai">OpenAI Chat Completions</option></select></label>
            <label className="full-row">{t('admin.apiBaseUrl')}<input name="llm_endpoint" type="url" defaultValue={value.llm_endpoint ?? ''} placeholder="https://api.siliconflow.cn" /></label>
            <label>{t('admin.apiKey')}<input name="llm_api_key" type="password" placeholder={value.llm_api_key === '<redacted>' ? t('admin.apiKeyConfigured') : t('admin.apiKeyMissing')} autoComplete="off" /></label>
            <label>{t('admin.model')}<input name="llm_model" defaultValue={value.llm_model ?? ''} placeholder="Qwen/Qwen3.5-4B" /></label>
            <label>{t('admin.contextWindow')}<input name="llm_max_context_tokens" type="number" min="1" defaultValue={value.llm_max_context_tokens ?? ''} /></label>
            <label>{t('admin.compactionThreshold')}<input name="llm_compaction_threshold_tokens" type="number" min="4001" defaultValue={value.llm_compaction_threshold_tokens ?? ''} /></label>
            <label>
              {t('admin.maxConcurrent')}
              <input
                id="llm-max-concurrent"
                name="llm_max_concurrent_requests"
                type="number"
                min="0"
                max="1000000"
                defaultValue={value.llm_max_concurrent_requests ?? ''}
                aria-label={t('admin.maxConcurrent')}
                aria-describedby="llm-max-concurrent-help"
              />
              <small id="llm-max-concurrent-help">{t('admin.unlimited')}</small>
            </label>
            <label>{t('admin.maxOutput')}<input name="llm_max_output_tokens" type="number" min="1" max="1000000" defaultValue={value.llm_max_output_tokens} required /></label>
            <div className="form-actions full-row"><button className="primary-button" disabled={patchConfig.isPending}>{t('admin.saveProvider')}</button></div>
          </form>
        </Card>
        <Card title={t('admin.quotas')} description={t('admin.quotasDescription')}>
          <form className="form-grid" onSubmit={saveQuota}>
            <label>{t('admin.personalQuota')}<input name="quota_mib" type="number" min={1 / 1024 / 1024} step="any" defaultValue={value.quota_bytes / 1024 / 1024} required /></label>
            <label>{t('admin.sharedQuota')}<input name="shared_quota_mib" type="number" min={1 / 1024 / 1024} step="any" defaultValue={value.shared_workspace_quota_bytes / 1024 / 1024} required /></label>
            <div className="form-actions full-row"><button className="primary-button" disabled={patchConfig.isPending}>{t('admin.saveQuotas')}</button></div>
          </form>
        </Card>
        <Card
          title={t('admin.webSearch')}
          description={t('admin.webSearchDescription')}
          actions={(
            <StatusBadge tone={value.web_search_configured ? 'success' : 'neutral'}>
              {value.web_search_configured ? t('admin.webSearchConfigured') : t('admin.webSearchNotConfigured')}
            </StatusBadge>
          )}
        >
          <form className="form-grid" onSubmit={saveWebSearch}>
            <label className="toggle-field full-row">
              <input
                key={String(value.web_search_enabled)}
                name="web_search_enabled"
                type="checkbox"
                defaultChecked={value.web_search_enabled}
              />
              {t('admin.webSearchToggleLabel')}
            </label>
            <p className="field-help full-row">{t('admin.webSearchDisabledHint')}</p>
            <div className="form-actions full-row">
              <button className="primary-button" disabled={patchConfig.isPending}>{t('admin.saveWebSearch')}</button>
            </div>
          </form>
        </Card>
        <Card
          title={t('admin.capabilitiesTitle')}
          description={t('admin.capabilitiesDescription')}
        >
          <div className="settings-stack">
            <div className="space-y-2">
              <div className="flex flex-wrap items-center gap-2">
                <strong className="text-[13.5px] text-[var(--ink)]">{t('admin.browserTitle')}</strong>
                <StatusBadge tone={value.browser_configured ? 'success' : 'neutral'}>
                  {value.browser_configured ? t('admin.browserConfigured') : t('admin.browserNotConfigured')}
                </StatusBadge>
                {value.browser_configured && browserMetrics.data ? (
                  <span className="text-[12.5px] text-[var(--ink-muted)] tabular-nums" data-testid="browser-concurrency">
                    {t('admin.browserConcurrency', {
                      active: browserMetrics.data.browser.active_sessions,
                      max: browserMetrics.data.browser.max_concurrency,
                    })}
                  </span>
                ) : null}
              </div>
              <form className="form-grid" onSubmit={saveBrowser}>
                <label className="toggle-field full-row">
                  <input
                    key={String(value.browser_enabled)}
                    name="browser_enabled"
                    type="checkbox"
                    defaultChecked={value.browser_enabled}
                  />
                  {t('admin.browserToggleLabel')}
                </label>
                {!value.browser_configured ? (
                  <p className="field-help full-row">{t('admin.browserNotConfiguredHint')}</p>
                ) : null}
                <div className="form-actions full-row">
                  <button className="primary-button" disabled={patchConfig.isPending}>{t('admin.saveBrowser')}</button>
                </div>
              </form>
            </div>
            <div className="space-y-2">
              <strong className="text-[13.5px] text-[var(--ink)]">{t('admin.sharedSearchTitle')}</strong>
              <p className="m-0 text-[12.5px] text-[var(--ink-muted)]">{t('admin.sharedSearchHelp')}</p>
              <form className="form-grid" onSubmit={saveSharedSearchKeys}>
                <label>
                  {t('admin.exaApiKey')}
                  <input
                    name="exa_api_key"
                    type="password"
                    autoComplete="off"
                    placeholder={value.exa_api_key === '<redacted>' ? t('admin.apiKeyConfigured') : t('admin.apiKeyMissing')}
                  />
                </label>
                <label>
                  {t('admin.youApiKey')}
                  <input
                    name="youdotcom_api_key"
                    type="password"
                    autoComplete="off"
                    placeholder={value.youdotcom_api_key === '<redacted>' ? t('admin.apiKeyConfigured') : t('admin.apiKeyMissing')}
                  />
                </label>
                <div className="form-actions full-row">
                  <button className="primary-button" disabled={patchConfig.isPending}>{t('admin.saveSharedSearchKeys')}</button>
                </div>
              </form>
            </div>
            <div className="space-y-2">
              <div className="flex flex-wrap items-center gap-2">
                <strong className="text-[13.5px] text-[var(--ink)]">{t('admin.defenderTitle')}</strong>
                <StatusBadge tone={value.prompt_injection_defender_available ? 'success' : 'warning'}>
                  {value.prompt_injection_defender_available
                    ? t('admin.defenderAvailable')
                    : t('admin.defenderUnavailable')}
                </StatusBadge>
              </div>
              <form className="form-grid" onSubmit={saveDefender}>
                <label className="toggle-field full-row">
                  <input
                    key={String(value.prompt_injection_defender_enabled)}
                    name="prompt_injection_defender_enabled"
                    type="checkbox"
                    defaultChecked={value.prompt_injection_defender_enabled}
                    disabled={!value.prompt_injection_defender_available}
                  />
                  {t('admin.defenderToggleLabel')}
                </label>
                {!value.prompt_injection_defender_available ? (
                  <p className="field-help full-row">{t('admin.defenderUnavailableHint')}</p>
                ) : null}
                <div className="form-actions full-row">
                  <button
                    className="primary-button"
                    disabled={patchConfig.isPending || !value.prompt_injection_defender_available}
                  >
                    {t('admin.saveDefender')}
                  </button>
                </div>
              </form>
            </div>
            <div className="space-y-2">
              <strong className="text-[13.5px] text-[var(--ink)]">{t('admin.toolCallJudgeTitle')}</strong>
              <p className="m-0 text-[12.5px] text-[var(--ink-muted)]">{t('admin.toolCallJudgeHelp')}</p>
              <form className="form-grid" onSubmit={saveToolCallJudge}>
                <label className="toggle-field full-row">
                  <input
                    key={String(value.tool_call_judge_enabled)}
                    name="tool_call_judge_enabled"
                    type="checkbox"
                    defaultChecked={value.tool_call_judge_enabled}
                  />
                  {t('admin.toolCallJudgeToggleLabel')}
                </label>
                <div className="form-actions full-row">
                  <button className="primary-button" disabled={patchConfig.isPending}>
                    {t('admin.saveToolCallJudge')}
                  </button>
                </div>
              </form>
            </div>
            <div className="space-y-2">
              <strong className="text-[13.5px] text-[var(--ink)]">{t('admin.cloudSandboxTitle')}</strong>
              <p className="m-0 text-[12.5px] text-[var(--ink-muted)]">{t('admin.cloudSandboxHelp')}</p>
              <form className="form-grid" onSubmit={saveCloudSandbox}>
                <label className="toggle-field full-row">
                  <input
                    key={String(value.cloud_sandbox_enabled)}
                    name="cloud_sandbox_enabled"
                    type="checkbox"
                    defaultChecked={value.cloud_sandbox_enabled}
                  />
                  {t('admin.cloudSandboxToggleLabel')}
                </label>
                <div className="form-actions full-row">
                  <button className="primary-button" disabled={patchConfig.isPending}>
                    {t('admin.saveCloudSandbox')}
                  </button>
                </div>
              </form>
            </div>
            <div className="space-y-2">
              <strong className="text-[13.5px] text-[var(--ink)]">{t('admin.spendLimitsTitle')}</strong>
              <p className="m-0 text-[12.5px] text-[var(--ink-muted)]">{t('admin.spendLimitsHelp')}</p>
              <form className="form-grid" onSubmit={saveSpendLimits}>
                <label>
                  {t('admin.spendDailyUsd')}
                  <input
                    name="spend_daily_usd_limit"
                    type="number"
                    min="0"
                    step="any"
                    defaultValue={value.spend_daily_usd_limit ?? ''}
                  />
                </label>
                <label>
                  {t('admin.spendDailyTokens')}
                  <input
                    name="spend_daily_token_limit"
                    type="number"
                    min="0"
                    step="1"
                    defaultValue={value.spend_daily_token_limit ?? ''}
                  />
                </label>
                <label>
                  {t('admin.spendMonthlyUsd')}
                  <input
                    name="spend_monthly_usd_limit"
                    type="number"
                    min="0"
                    step="any"
                    defaultValue={value.spend_monthly_usd_limit ?? ''}
                  />
                </label>
                <label>
                  {t('admin.spendMonthlyTokens')}
                  <input
                    name="spend_monthly_token_limit"
                    type="number"
                    min="0"
                    step="1"
                    defaultValue={value.spend_monthly_token_limit ?? ''}
                  />
                </label>
                <p className="field-help full-row">{t('admin.spendLimitsClearHint')}</p>
                <div className="form-actions full-row">
                  <button className="primary-button" disabled={patchConfig.isPending}>{t('admin.saveSpendLimits')}</button>
                </div>
              </form>
            </div>
          </div>
        </Card>
        <Card title={t('admin.webFetch')} description={t('admin.webFetchDescription')}>
          <form className="form-grid" onSubmit={saveFetch}>
            <label className="full-row">{t('admin.denylist')}<textarea name="web_fetch_denylist" rows={7} defaultValue={value.web_fetch_denylist.join('\n')} /></label>
            <p className="field-help full-row">{t('admin.denylistHelp')}</p>
            <div className="form-actions full-row"><button className="primary-button" disabled={patchConfig.isPending}>{t('admin.saveNetwork')}</button></div>
          </form>
        </Card>
      </div>
    </div>
  )
}

export function AdminUsersPage(): ReactNode {
  const { i18n, t } = useTranslation()
  const locale = i18n.resolvedLanguage === 'zh-CN' ? 'zh-CN' : 'en'
  const currentUser = useAuthenticatedUser()
  const navigate = useNavigate()
  const client = useQueryClient()
  const [offset, setOffset] = useState(0)
  const users = useQuery({
    queryKey: ['admin-users', offset],
    queryFn: () => apiJson<AdminUser[]>(`/api/admin/users?limit=${USER_PAGE_SIZE}&offset=${offset}`),
  })
  const [pendingDelete, setPendingDelete] = useState<string | null>(null)
  const remove = useMutation({
    mutationFn: (userId: string) => apiJson(`/api/admin/users/${encodeURIComponent(userId)}`, { method: 'DELETE' }),
    onSuccess: (_result, userId) => {
      setPendingDelete(null)
      if (userId === currentUser.id) {
        client.clear()
        navigate('/login', { replace: true })
        return
      }
      void client.invalidateQueries({ queryKey: ['admin-users'] })
    },
  })

  return (
    <div className="page-scroll">
      <PageHeader eyebrow={t('nav.admin')} title={t('admin.users')} description={t('admin.usersDescription')} actions={<AdminTabs />} />
      <ErrorNotice error={users.error ?? remove.error} />
      <Card title={users.data ? t('admin.pageUsers', { count: users.data.length }) : t('admin.users')} description={t('admin.usersApiHelp')}>
        <div className="table-wrap">
          <table>
            <thead><tr><th>{t('admin.userColumn')}</th><th>{t('admin.identity')}</th><th>{t('admin.tokens7dColumn')}</th><th>{t('admin.workspaceColumn')}</th><th>{t('admin.status')}</th><th><span className="sr-only">{t('admin.action')}</span></th></tr></thead>
            <tbody>{users.data?.map((user) => (
              <tr key={user.id}>
                <td>
                  <Link
                    to={`/admin/users/${encodeURIComponent(user.id)}/usage`}
                    className="group block rounded-lg focus-visible:outline-none"
                  >
                    <strong className="transition-colors group-hover:text-[var(--brand-ink)]">{user.name}</strong>
                    <small>{user.email}</small>
                  </Link>
                </td>
                <td>{user.is_admin ? t('admin.adminRole') : t('admin.memberRole')}</td>
                <td>
                  <Link
                    to={`/admin/users/${encodeURIComponent(user.id)}/usage`}
                    className="inline-block rounded-lg transition-colors hover:text-[var(--brand-ink)]"
                  >
                    <strong className="tabular-nums">{formatCompactTokens(user.tokens_7d ?? 0, locale)}</strong>
                    <small>{t('admin.requestsCount', { count: user.requests_7d ?? 0 })}</small>
                  </Link>
                </td>
                <td>{formatBytes(user.bytes_used)} / {formatBytes(user.quota_bytes)}</td>
                <td><StatusBadge tone={user.locked ? 'danger' : 'success'}>{user.locked ? t('admin.overQuota') : t('common.normal')}</StatusBadge></td>
                <td>
                  <div className="flex items-center justify-end gap-2">
                    <Link
                      to={`/admin/users/${encodeURIComponent(user.id)}/usage`}
                      className="secondary-button h-8 px-2.5 text-[12.5px]"
                    >
                      <BarChart3 className="h-3.5 w-3.5 text-[var(--brand-ink)]" aria-hidden="true" />
                      <span>{t('admin.viewUsage')}</span>
                    </Link>
                    {pendingDelete === user.id ? <button className="danger-button" onClick={() => remove.mutate(user.id)}>{t('admin.confirmDelete')}</button> : <button className="danger-link" onClick={() => setPendingDelete(user.id)}>{t('common.delete')}</button>}
                  </div>
                </td>
              </tr>
            ))}</tbody>
          </table>
        </div>
        <div className="form-actions">
          <button className="secondary-button" data-testid="users-previous-page" disabled={offset === 0 || users.isFetching} onClick={() => setOffset((value) => Math.max(0, value - USER_PAGE_SIZE))}>{t('admin.previousPage')}</button>
          <span>{t('admin.pageNumber', { page: Math.floor(offset / USER_PAGE_SIZE) + 1 })}</span>
          <button className="secondary-button" data-testid="users-next-page" disabled={(users.data?.length ?? 0) < USER_PAGE_SIZE || users.isFetching} onClick={() => setOffset((value) => value + USER_PAGE_SIZE)}>{t('admin.nextPage')}</button>
        </div>
      </Card>
    </div>
  )
}

export function AdminTabs(): ReactNode {
  const { t } = useTranslation()
  return (
    <nav className="inline-tabs" aria-label={t('admin.adminPages')}>
      <NavLink to="/admin/settings">{t('admin.settings')}</NavLink>
      <NavLink to="/admin/users">{t('admin.users')}</NavLink>
      <NavLink to="/admin/mcp">{t('admin.sharedMcp')}</NavLink>
      <NavLink to="/admin/channels">{t('admin.channels')}</NavLink>
    </nav>
  )
}

function formatBytes(value: number): string {
  if (value < 1024 * 1024) return `${Math.round(value / 1024)} KiB`
  return `${(value / 1024 / 1024).toFixed(1)} MiB`
}
