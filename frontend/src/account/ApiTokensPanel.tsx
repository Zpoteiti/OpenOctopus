import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Check, Copy, KeyRound } from 'lucide-react'
import { type FormEvent, type ReactNode, useState } from 'react'
import { useTranslation } from 'react-i18next'

import { apiJson } from '../api/client'
import type { User } from '../api/types'
import { ErrorNotice, StatusBadge } from '../components/Page'

type PatScope = 'read' | 'chat' | 'manage_personal' | 'admin'

type TokenItem = {
  id: string
  name: string
  token_prefix: string
  scopes: PatScope[]
  status: 'active' | 'revoked' | 'expired'
  last_used_at: string | null
  expires_at: string | null
  revoked_at: string | null
  created_at: string
}

type TokensResponse = { items: TokenItem[] }

type TokenCreateResponse = TokenItem & { raw_token: string }

const PERSONAL_SCOPES: PatScope[] = ['read', 'chat', 'manage_personal']
const ALL_SCOPES: PatScope[] = [...PERSONAL_SCOPES, 'admin']

const STATUS_TONES: Record<TokenItem['status'], 'success' | 'neutral' | 'warning'> = {
  active: 'success',
  revoked: 'neutral',
  expired: 'warning',
}

function statusLabelKey(status: TokenItem['status']): string {
  return `account.tokenStatus${status.charAt(0).toUpperCase()}${status.slice(1)}`
}

function formatDateTime(value: string | null, emptyLabel: string): string {
  if (!value) return emptyLabel
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

export function ApiTokensPanel({ user }: { user: User }): ReactNode {
  const { t } = useTranslation()
  const client = useQueryClient()
  const [issued, setIssued] = useState<TokenCreateResponse | null>(null)
  const [name, setName] = useState('')
  const [scopes, setScopes] = useState<PatScope[]>(['read'])
  const [expiresInDays, setExpiresInDays] = useState('')

  const availableScopes = user.is_admin ? ALL_SCOPES : PERSONAL_SCOPES

  const tokens = useQuery({
    queryKey: ['api-tokens'],
    queryFn: () => apiJson<TokensResponse>('/api/tokens'),
  })

  const create = useMutation({
    mutationFn: async (): Promise<TokenCreateResponse> => {
      const body: Record<string, unknown> = { name: name.trim(), scopes }
      const days = Number(expiresInDays)
      if (expiresInDays.trim() !== '' && Number.isFinite(days) && days >= 1) {
        body.expires_in_days = Math.floor(days)
      }
      return apiJson<TokenCreateResponse>('/api/tokens', {
        method: 'POST',
        body: JSON.stringify(body),
      })
    },
    onSuccess: (result) => {
      setIssued(result)
      setName('')
      setScopes(['read'])
      setExpiresInDays('')
      void client.invalidateQueries({ queryKey: ['api-tokens'] })
    },
  })

  const revoke = useMutation({
    mutationFn: (tokenId: string) =>
      apiJson<undefined>(`/api/tokens/${encodeURIComponent(tokenId)}`, { method: 'DELETE' }),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['api-tokens'] })
    },
  })

  const submit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    create.mutate()
  }

  const toggleScope = (scope: PatScope): void => {
    setScopes((current) =>
      current.includes(scope) ? current.filter((item) => item !== scope) : [...current, scope],
    )
  }

  const items = tokens.data?.items ?? []

  return (
    <div className="space-y-4">
      <ErrorNotice error={create.error ?? revoke.error ?? tokens.error} />

      {issued ? <IssuedTokenPanel issued={issued} onDismiss={() => setIssued(null)} /> : null}

      <form className="form-grid" onSubmit={submit}>
        <label>
          {t('account.tokenName')}
          <input
            value={name}
            onChange={(event) => setName(event.target.value)}
            required
            maxLength={80}
            placeholder={t('account.tokenNamePlaceholder')}
          />
        </label>
        <fieldset className="m-0 border-0 p-0">
          <legend className="mb-1.5 text-[13px] font-medium text-[var(--ink)]">{t('account.tokenScopes')}</legend>
          <div className="flex flex-wrap gap-x-4 gap-y-2">
            {availableScopes.map((scope) => (
              <label key={scope} className="flex items-center gap-1.5 text-[13px] text-[var(--ink-secondary)]">
                <input
                  type="checkbox"
                  checked={scopes.includes(scope)}
                  onChange={() => toggleScope(scope)}
                />
                {t(`account.scope.${scope}`)}
              </label>
            ))}
          </div>
        </fieldset>
        <label>
          {t('account.tokenExpiresDays')}
          <input
            type="number"
            min={1}
            max={365}
            value={expiresInDays}
            onChange={(event) => setExpiresInDays(event.target.value)}
            placeholder={t('account.tokenExpiresDaysPlaceholder')}
          />
        </label>
        <div className="form-actions full-row">
          <button
            className="primary-button"
            disabled={create.isPending || scopes.length === 0}
          >
            <KeyRound className="h-3.5 w-3.5" aria-hidden="true" />
            <span>{t('account.createToken')}</span>
          </button>
        </div>
      </form>

      {tokens.isSuccess && items.length === 0 ? (
        <p className="field-help">{t('account.noTokens')}</p>
      ) : null}

      {items.length > 0 ? (
        <ul className="m-0 divide-y divide-[var(--border)] list-none p-0">
          {items.map((token) => (
            <li
              key={token.id}
              className="flex flex-wrap items-center justify-between gap-3 py-3 first:pt-0 last:pb-0"
            >
              <div className="min-w-0 space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  <strong className="text-[13.5px] font-semibold text-[var(--ink)]">{token.name}</strong>
                  <code className="rounded-md bg-[var(--sidebar)] px-2 py-0.5 text-[12px] text-[var(--ink-secondary)]">
                    {token.token_prefix}…
                  </code>
                  <StatusBadge tone={STATUS_TONES[token.status]}>
                    {t(statusLabelKey(token.status))}
                  </StatusBadge>
                </div>
                <small className="block text-[12.5px] text-[var(--ink-muted)]">
                  {token.scopes.map((scope) => t(`account.scope.${scope}`)).join(' · ')}
                  {' · '}
                  {t('account.tokenLastUsed', {
                    when: formatDateTime(token.last_used_at, t('account.tokenNeverUsed')),
                  })}
                  {token.expires_at
                    ? ` · ${t('account.tokenExpires', { when: formatDateTime(token.expires_at, '') })}`
                    : ''}
                </small>
              </div>
              {token.status === 'active' ? (
                <button
                  className="secondary-button h-8 px-3 text-[12.5px]"
                  type="button"
                  disabled={revoke.isPending}
                  onClick={() => revoke.mutate(token.id)}
                >
                  {t('account.revokeToken')}
                </button>
              ) : null}
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  )
}

function IssuedTokenPanel({
  issued,
  onDismiss,
}: {
  issued: TokenCreateResponse
  onDismiss: () => void
}): ReactNode {
  const { t } = useTranslation()
  const [tokenCopyState, setTokenCopyState] = useState<'idle' | 'copied' | 'failed'>('idle')
  const [commandCopyState, setCommandCopyState] = useState<'idle' | 'copied' | 'failed'>('idle')

  const origin = typeof window !== 'undefined' && window.location?.origin ? window.location.origin : ''
  const loginCommand = `ovo auth login --url ${origin} --token ${issued.raw_token}`

  const copyToken = async (): Promise<void> => {
    try {
      await navigator.clipboard.writeText(issued.raw_token)
      setTokenCopyState('copied')
    } catch {
      setTokenCopyState('failed')
    }
  }

  const copyCommand = async (): Promise<void> => {
    try {
      await navigator.clipboard.writeText(loginCommand)
      setCommandCopyState('copied')
    } catch {
      setCommandCopyState('failed')
    }
  }

  return (
    <div className="secret-once rounded-xl border border-[var(--brand-border)] bg-[var(--brand-soft)]/50 p-3">
      <p className="m-0 mb-2 text-[12.5px] font-medium text-[var(--ink)]">
        {t('account.tokenCreatedOnce')}
      </p>
      <code className="border-0 bg-[var(--surface)]">{issued.raw_token}</code>
      <div className="secret-actions">
        <button type="button" className="secondary-button h-9" aria-live="polite" onClick={() => void copyToken()}>
          {tokenCopyState === 'copied' ? (
            <Check className="h-3.5 w-3.5 text-[var(--success)]" aria-hidden="true" />
          ) : (
            <Copy className="h-3.5 w-3.5" aria-hidden="true" />
          )}
          <span>
            {tokenCopyState === 'copied'
              ? t('account.copiedToken')
              : tokenCopyState === 'failed'
                ? t('account.copyFailed')
                : t('account.copyToken')}
          </span>
        </button>
        <button type="button" className="secondary-button h-9" aria-live="polite" onClick={() => void copyCommand()}>
          {commandCopyState === 'copied' ? (
            <Check className="h-3.5 w-3.5 text-[var(--success)]" aria-hidden="true" />
          ) : (
            <Copy className="h-3.5 w-3.5" aria-hidden="true" />
          )}
          <span>
            {commandCopyState === 'copied'
              ? t('account.copiedCommand')
              : commandCopyState === 'failed'
                ? t('account.copyFailed')
                : t('account.copyLoginCommand')}
          </span>
        </button>
        <button type="button" className="primary-button h-9" onClick={onDismiss}>
          {t('account.savedToken')}
        </button>
      </div>
      <p className="m-0 mt-2 break-all text-[12px] text-[var(--ink-secondary)]">
        <code>{loginCommand}</code>
      </p>
    </div>
  )
}