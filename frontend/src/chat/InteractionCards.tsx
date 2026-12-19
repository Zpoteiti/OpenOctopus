import { useState, type ReactNode } from 'react'
import { useTranslation } from 'react-i18next'

import { respondToInteraction } from './chatApi'

export interface ToolApprovalPayload {
  tool_use_id?: string
  tool_name?: string
  device?: string
  command?: string
  cwd?: string
  path?: string
  prefix?: { kind: 'safe' | 'opaque'; prefix: string | null; tokens: string[] }
}

export interface AskUserQuestionPayload {
  header: string
  question: string
  multi_select: boolean
  options: Array<{ label: string; description: string | null }>
}

export interface AskUserPayload {
  tool_use_id?: string
  questions?: AskUserQuestionPayload[]
}

export interface PendingInteraction {
  id: string
  session_id: string
  turn_id: string
  kind: 'tool_approval' | 'ask_user'
  status: 'pending' | 'resolved' | 'expired' | 'cancelled'
  payload: Record<string, unknown>
  response: Record<string, unknown> | null
  expires_at: string
  created_at: string
  resolved_at: string | null
}

interface InteractionCardProps {
  sessionId: string
  interaction: PendingInteraction
  onResolved: (interactionId: string) => void
}

export function InteractionCard({ sessionId, interaction, onResolved }: InteractionCardProps): ReactNode {
  if (interaction.kind === 'tool_approval') {
    return (
      <ToolApprovalCard
        sessionId={sessionId}
        interaction={interaction}
        onResolved={onResolved}
      />
    )
  }
  return <AskUserCard sessionId={sessionId} interaction={interaction} onResolved={onResolved} />
}

function ToolApprovalCard({
  sessionId,
  interaction,
  onResolved,
}: {
  sessionId: string
  interaction: PendingInteraction
  onResolved: (interactionId: string) => void
}): ReactNode {
  const { t } = useTranslation()
  const [submitting, setSubmitting] = useState<string | null>(null)
  const payload = (interaction.payload ?? {}) as ToolApprovalPayload
  const prefix = payload.prefix
  const canAllowPrefix = prefix?.kind === 'safe' && Boolean(prefix.prefix)

  const respond = async (decision: 'approve' | 'approve_prefix' | 'deny'): Promise<void> => {
    setSubmitting(decision)
    try {
      await respondToInteraction(sessionId, interaction.id, { decision })
      onResolved(interaction.id)
    } finally {
      setSubmitting(null)
    }
  }

  return (
    <div
      className="rounded-2xl border border-[var(--warning-soft)] bg-[var(--warning-soft)]/40 p-4"
      data-testid="tool-approval-card"
    >
      <p className="m-0 text-[13px] font-semibold text-[var(--ink)]">
        {t('chat.approvalTitle', { defaultValue: 'Approval required' })}
      </p>
      <dl className="m-0 mt-2 space-y-1 text-[12.5px]">
        {payload.device ? (
          <div className="flex gap-2">
            <dt className="font-medium text-[var(--ink-secondary)]">{t('chat.approvalDevice', { defaultValue: 'Device' })}</dt>
            <dd className="m-0 font-mono text-[var(--ink)]">{payload.device}</dd>
          </div>
        ) : null}
        {payload.command ? (
          <div className="flex gap-2">
            <dt className="font-medium text-[var(--ink-secondary)]">{t('chat.approvalCommand', { defaultValue: 'Command' })}</dt>
            <dd className="m-0 font-mono whitespace-pre-wrap break-words text-[var(--ink)]">{payload.command}</dd>
          </div>
        ) : null}
        {payload.path ? (
          <div className="flex gap-2">
            <dt className="font-medium text-[var(--ink-secondary)]">{t('chat.approvalPath', { defaultValue: 'Path' })}</dt>
            <dd className="m-0 font-mono break-words text-[var(--ink)]">{payload.path}</dd>
          </div>
        ) : null}
        {payload.cwd ? (
          <div className="flex gap-2">
            <dt className="font-medium text-[var(--ink-secondary)]">{t('chat.approvalCwd', { defaultValue: 'Working directory' })}</dt>
            <dd className="m-0 font-mono break-words text-[var(--ink)]">{payload.cwd}</dd>
          </div>
        ) : null}
      </dl>
      <div className="mt-3 flex flex-wrap gap-2">
        <button
          type="button"
          className="primary-button h-8"
          disabled={submitting !== null}
          data-testid="approval-approve-once"
          onClick={() => void respond('approve')}
        >
          {t('chat.approvalAllowOnce', { defaultValue: 'Allow this time' })}
        </button>
        {canAllowPrefix ? (
          <button
            type="button"
            className="secondary-button h-8"
            disabled={submitting !== null}
            data-testid="approval-approve-prefix"
            onClick={() => void respond('approve_prefix')}
          >
            {t('chat.approvalAllowPrefix', {
              prefix: prefix?.prefix ?? '',
              defaultValue: 'Allow {{prefix}}* for this session',
            })}
          </button>
        ) : null}
        <button
          type="button"
          className="secondary-button h-8"
          disabled={submitting !== null}
          data-testid="approval-deny"
          onClick={() => void respond('deny')}
        >
          {t('chat.approvalDeny', { defaultValue: 'Deny' })}
        </button>
      </div>
    </div>
  )
}

function AskUserCard({
  sessionId,
  interaction,
  onResolved,
}: {
  sessionId: string
  interaction: PendingInteraction
  onResolved: (interactionId: string) => void
}): ReactNode {
  const { t } = useTranslation()
  const [submitting, setSubmitting] = useState(false)
  const payload = (interaction.payload ?? {}) as AskUserPayload
  const questions = payload.questions ?? []
  const [selected, setSelected] = useState<Record<string, string[]>>(() =>
    Object.fromEntries(questions.map((question) => [question.header, []])),
  )
  const [custom, setCustom] = useState<Record<string, string>>(() =>
    Object.fromEntries(questions.map((question) => [question.header, ''])),
  )

  const toggle = (header: string, label: string, multiSelect: boolean): void => {
    setSelected((current) => {
      const existing = current[header] ?? []
      if (multiSelect) {
        const next = existing.includes(label)
          ? existing.filter((item) => item !== label)
          : [...existing, label]
        return { ...current, [header]: next }
      }
      return { ...current, [header]: [label] }
    })
  }

  const respond = async (body: Record<string, unknown>): Promise<void> => {
    setSubmitting(true)
    try {
      await respondToInteraction(sessionId, interaction.id, body)
      onResolved(interaction.id)
    } finally {
      setSubmitting(false)
    }
  }

  const submitAnswers = (): void => {
    const answers = questions.map((question) => ({
      header: question.header,
      selected: selected[question.header] ?? [],
      custom_answer: custom[question.header]?.trim() || null,
    }))
    void respond({ answers })
  }

  const skip = (): void => {
    void respond({ decision: 'skip' })
  }

  return (
    <div
      className="rounded-2xl border border-[var(--brand-border)] bg-[var(--brand-soft)]/40 p-4"
      data-testid="ask-user-card"
    >
      <p className="m-0 text-[13px] font-semibold text-[var(--ink)]">
        {t('chat.askUserTitle', { defaultValue: 'OvO has questions' })}
      </p>
      <div className="m-0 mt-2 space-y-3">
        {questions.map((question) => (
          <div key={question.header}>
            <p className="m-0 text-[12.5px] font-medium text-[var(--ink)]">{question.question}</p>
            <div className="m-0 mt-1.5 flex flex-wrap gap-1.5">
              {question.options.map((option) => {
                const picked = (selected[question.header] ?? []).includes(option.label)
                return (
                  <button
                    key={option.label}
                    type="button"
                    aria-pressed={picked}
                    className={picked ? 'primary-button h-8' : 'secondary-button h-8'}
                    title={option.description ?? undefined}
                    onClick={() => toggle(question.header, option.label, question.multi_select)}
                  >
                    {option.label}
                  </button>
                )
              })}
            </div>
            <input
              className="mt-1.5 w-full rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2.5 py-1.5 text-[12.5px] text-[var(--ink)]"
              placeholder={t('chat.askUserCustomPlaceholder', { defaultValue: 'Other (custom answer)…' })}
              value={custom[question.header] ?? ''}
              onChange={(event) => setCustom((current) => ({ ...current, [question.header]: event.target.value }))}
            />
          </div>
        ))}
      </div>
      <div className="mt-3 flex flex-wrap gap-2">
        <button
          type="button"
          className="primary-button h-8"
          disabled={submitting}
          data-testid="ask-user-submit"
          onClick={submitAnswers}
        >
          {t('chat.askUserSubmit', { defaultValue: 'Submit' })}
        </button>
        <button
          type="button"
          className="secondary-button h-8"
          disabled={submitting}
          data-testid="ask-user-skip"
          onClick={skip}
        >
          {t('chat.askUserSkip', { defaultValue: 'Skip' })}
        </button>
      </div>
    </div>
  )
}