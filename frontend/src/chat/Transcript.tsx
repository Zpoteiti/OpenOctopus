import {
  AlertTriangle,
  Brain,
  CheckCircle2,
  ChevronRight,
  FileOutput,
  Paperclip,
  Wrench,
} from 'lucide-react'
import { memo, useMemo } from 'react'
import type { ReactNode } from 'react'
import ReactMarkdown from 'react-markdown'
import { useTranslation } from 'react-i18next'
import remarkGfm from 'remark-gfm'

import { StatusBadge } from '../components/Page'
import { BrandMark } from '../ui/BrandMark'
import { cn } from '../ui/cn'
import { attachmentFilename, attachmentKey } from './attachments'
import type {
  ChatMessage,
  ChannelContext,
  ChannelDelivery,
  ContentBlock,
  MessageAttachmentRef,
  MessageSender,
} from './model'

const MessageRow = memo(function MessageRow({
  message,
  compact = false,
  humanFallback,
  showChannelIdentity = false,
}: {
  message: ChatMessage
  compact?: boolean
  humanFallback?: string
  showChannelIdentity?: boolean
}): ReactNode {
  const { i18n, t } = useTranslation()
  const isHuman = message.message_kind === 'human'
  const isToolResult = message.message_kind === 'tool_result' || message.message_kind === 'synthetic_tool_result'
  const label = isToolResult
    ? t('chat.toolResult', { defaultValue: 'Tool result' })
    : isHuman
      ? (humanFallback || t('chat.you', { defaultValue: 'You' }))
      : 'OvO'

  if (isHuman) {
    return (
      <article className="chat-message chat-message-user ml-auto mb-6 max-w-[92%] rounded-[20px] bg-[var(--surface-subtle)] px-3.5 py-2.5 text-[var(--ink)] sm:max-w-[78%] sm:px-4.5 sm:py-3">
        <header className="mb-1.5 flex items-center justify-between gap-3 text-[12px] text-[var(--ink-muted)]">
          <MessageAuthor
            sender={message.sender}
            fallback={label}
            showChannelIdentity={showChannelIdentity}
          />
          <span className="shrink-0 tabular-nums">{formatTime(message.created_at, i18n.resolvedLanguage)}</span>
        </header>
        <div className="oo-prose text-[15px] leading-[1.65]">
          <ContentBlocks blocks={message.content} />
        </div>
        <AttachmentRefs refs={message.attachment_refs} />
        <ChannelContextDetails context={message.channel_context} />
        <ChannelDeliveries deliveries={message.deliveries} />
      </article>
    )
  }

  return (
    <article
      className={cn(
        'chat-message chat-message-assistant',
        compact ? 'mb-3.5 text-[13.5px]' : 'mb-7',
      )}
    >
      <header className="mb-2 flex items-center gap-2 text-[12.5px] text-[var(--ink-muted)]">
        {!compact && !isToolResult ? <BrandMark size={20} className="rounded-md" /> : null}
        <MessageAuthor sender={null} fallback={label} />
        <span className="tabular-nums">{formatTime(message.created_at, i18n.resolvedLanguage)}</span>
      </header>
      <div className={cn('oo-prose', compact && 'text-[13.5px] leading-[1.6]')}>
        <ContentBlocks blocks={message.content} />
      </div>
      <AttachmentRefs refs={message.attachment_refs} />
      <ChannelContextDetails context={message.channel_context} />
      {message.delivery_refs.length ? (
        <ul className="chat-deliveries mt-3 flex flex-wrap gap-2 list-none p-0">
          {message.delivery_refs.map((delivery, index) => (
            <li
              key={`${String(delivery.type ?? 'file')}-${index}`}
              className="inline-flex items-center gap-1.5 rounded-lg border border-[var(--brand-border)] bg-[var(--brand-soft)] px-2.5 py-1 text-[12.5px] font-medium text-[var(--brand-ink)]"
            >
              <FileOutput className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              <span>
                {t('chat.generatedFile', {
                  filename: String(delivery.filename ?? delivery.path ?? t('chat.file', { defaultValue: 'file' })),
                  defaultValue: 'Generated file: {{filename}}',
                })}
              </span>
            </li>
          ))}
        </ul>
      ) : null}
      <ChannelDeliveries deliveries={message.deliveries} />
    </article>
  )
})

export const MessageAuthor = memo(function MessageAuthor({
  sender,
  fallback,
  showChannelIdentity = false,
}: {
  sender: MessageSender | null | undefined
  fallback: string
  showChannelIdentity?: boolean
}): ReactNode {
  const { t } = useTranslation()
  if (!sender) return <strong className="font-semibold text-[var(--ink)]">{fallback}</strong>
  if (sender.classification === 'internal') {
    return <strong className="font-semibold text-[var(--ink)]">{sender.display_name || fallback}</strong>
  }
  if (!showChannelIdentity) {
    return (
      <strong className="font-semibold text-[var(--ink)]">
        {sender.openoctopus_username || sender.display_name || fallback}
      </strong>
    )
  }
  const primary = sender.openoctopus_username || sender.display_name || sender.id
  const channelAlias = (
    sender.openoctopus_username
    && sender.display_name
    && sender.display_name !== sender.openoctopus_username
  ) ? sender.display_name : null
  return (
    <span
      className="chat-message-author inline-flex flex-wrap items-center gap-1.5 text-[var(--ink)]"
      title={t('chat.senderId', { id: sender.id })}
    >
      <strong className="font-semibold">{primary}</strong>
      {channelAlias ? (
        <span className="text-[12px] font-normal text-[var(--ink-muted)]">({channelAlias})</span>
      ) : null}
      <small
        className="chat-sender-badge rounded-full border border-[var(--brand-border)] bg-[var(--brand-soft)] px-2 py-0.5 text-[11px] font-medium text-[var(--brand-ink)]"
        title={sender.classification === 'owner' ? t('chat.senderOwnerHint') : undefined}
      >
        {sender.classification === 'owner' ? t('chat.senderOwner') : t('chat.senderAllowed')}
      </small>
      {sender.id !== primary ? (
        <code className="text-[11.5px] font-normal text-[var(--ink-muted)]">
          {sender.id}
        </code>
      ) : null}
    </span>
  )
})

export const ChannelContextDetails = memo(function ChannelContextDetails({
  context,
}: {
  context: ChannelContext | null | undefined
}): ReactNode {
  const { i18n, t } = useTranslation()
  if (!context || (context.included_count === 0 && context.omitted_count === 0)) return null
  if (context.included_count === 0) {
    return (
      <p className="chat-channel-context chat-channel-context-omitted mt-2.5 rounded-xl border border-[var(--border)] bg-[var(--surface)]/70 px-3 py-2 text-[12.5px] text-[var(--ink-muted)]">
        {t('chat.omittedContext', { count: context.omitted_count })}
      </p>
    )
  }
  return (
    <details
      className="chat-channel-context mt-2.5 overflow-hidden rounded-xl border border-[var(--border)] bg-[var(--surface)]/80 text-[12.5px] text-[var(--ink-secondary)]"
      aria-label={t('chat.channelContext', { count: context.included_count })}
    >
      <summary className="flex cursor-pointer items-center gap-1.5 px-3 py-2 font-medium text-[var(--ink)]">
        <ChevronRight className="oo-chevron h-3.5 w-3.5 shrink-0 text-[var(--ink-muted)] transition-transform" aria-hidden="true" />
        <span>{t('chat.channelContext', { count: context.included_count })}</span>
      </summary>
      <div className="chat-channel-context-body space-y-2.5 border-t border-[var(--border)] p-3">
        <strong className="block text-[11px] font-semibold uppercase tracking-[0.06em] text-[var(--warning)]">
          {t('chat.untrustedContext')}
        </strong>
        <ul className="m-0 space-y-2 list-none p-0">
          {context.entries.map((entry, index) => (
            <li
              key={`${entry.source_message_id ?? 'context'}:${index}`}
              className="rounded-lg border border-[var(--border)] bg-[var(--canvas)] p-2.5"
            >
              <header className="flex items-center justify-between gap-2 text-[12px]">
                <strong className="font-medium text-[var(--ink)]">
                  {entry.openoctopus_username || entry.sender_display_name || entry.sender_id || '—'}
                  {entry.openoctopus_username && entry.sender_display_name && entry.sender_display_name !== entry.openoctopus_username ? (
                    <span className="ml-1 font-normal text-[var(--ink-muted)]">({entry.sender_display_name})</span>
                  ) : null}
                </strong>
                {entry.sent_at ? (
                  <span className="text-[11.5px] text-[var(--ink-muted)] tabular-nums">
                    {formatTime(entry.sent_at, i18n.resolvedLanguage)}
                  </span>
                ) : null}
              </header>
              <p className="mb-0 mt-1 text-[13px] text-[var(--ink)]">{entry.text}</p>
              {entry.attachment_summaries.length ? (
                <small className="mt-1 block text-[11.5px] text-[var(--ink-muted)]">
                  {t('chat.contextAttachments', { attachments: entry.attachment_summaries.join(', ') })}
                </small>
              ) : null}
            </li>
          ))}
        </ul>
        {context.omitted_count ? (
          <p className="m-0 text-[12px] text-[var(--ink-muted)]">
            {t('chat.omittedContext', { count: context.omitted_count })}
          </p>
        ) : null}
      </div>
    </details>
  )
})

const ChannelDeliveries = memo(function ChannelDeliveries({
  deliveries,
}: {
  deliveries: ChannelDelivery[] | undefined
}): ReactNode {
  const { t } = useTranslation()
  if (!deliveries?.length) return null
  return (
    <ul className="chat-channel-deliveries mt-3 space-y-2 list-none p-0" aria-label={t('chat.deliveryTitle')}>
      {deliveries.map((delivery, index) => {
        const platform = t(`channels.platform.${delivery.channel}`)
        const needsNewMessage = delivery.status === 'partial'
          || delivery.status === 'failed'
          || delivery.status === 'unknown'
        return (
          <li
            key={`${delivery.channel}:${delivery.chat_id}:${delivery.created_at}:${index}`}
            className="rounded-xl border border-[var(--border)] bg-[var(--sidebar)] px-3.5 py-2.5 text-[12.5px]"
          >
            <div className="flex flex-wrap items-center gap-2">
              <strong className="font-semibold text-[var(--ink)]">{platform}</strong>
              <StatusBadge tone={deliveryTone(delivery.status)}>
                {t(`chat.delivery${capitalize(delivery.status)}`)}
              </StatusBadge>
              <small className="text-[12px] text-[var(--ink-muted)] tabular-nums">
                {t('chat.deliveryProgress', {
                  sent: delivery.visible_sent_actions,
                  total: delivery.total_actions,
                })}
              </small>
            </div>
            {needsNewMessage ? (
              <p className="mb-0 mt-1.5 text-[12.5px] text-[var(--warning)]">
                {t('chat.deliveryRetry', { channel: platform })}
              </p>
            ) : null}
          </li>
        )
      })}
    </ul>
  )
})

function deliveryTone(status: ChannelDelivery['status']): 'neutral' | 'success' | 'warning' | 'danger' {
  if (status === 'sent') return 'success'
  if (status === 'partial' || status === 'unknown' || status === 'attempting') return 'warning'
  if (status === 'failed') return 'danger'
  return 'neutral'
}

function capitalize(value: string): string {
  return `${value.slice(0, 1).toUpperCase()}${value.slice(1)}`
}

export const AttachmentRefs = memo(function AttachmentRefs({
  refs,
}: {
  refs: MessageAttachmentRef[]
}): ReactNode {
  const { t } = useTranslation()
  if (!refs.length) return null
  return (
    <ul className="chat-attachment-refs mt-2.5 flex flex-wrap gap-2 list-none p-0">
      {refs.map((ref, index) => (
        <li
          key={`${attachmentKey(ref)}:${index}`}
          className="inline-flex max-w-full items-center gap-2 rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-1.5 text-[12.5px] shadow-[var(--shadow-sm)]"
        >
          <Paperclip className="h-3.5 w-3.5 shrink-0 text-[var(--brand-ink)]" aria-hidden="true" />
          <span className="min-w-0 leading-tight">
            <strong className="block truncate font-medium text-[var(--ink)]">
              {attachmentFilename(ref.path)}
            </strong>
            <small className="block text-[11.5px] text-[var(--ink-muted)]">
              {ref.openoctopus_device === 'server'
                ? t('chat.serverWorkspace', { defaultValue: 'Server Workspace' })
                : ref.openoctopus_device}
            </small>
          </span>
        </li>
      ))}
    </ul>
  )
})

type TurnSegment =
  | { kind: 'reply'; key: string; message: ChatMessage }
  | { kind: 'work'; key: string; messages: ChatMessage[] }

interface TurnView {
  key: string
  human: ChatMessage | null
  segments: TurnSegment[]
}

// Grouping and segmentation derive only from saved messages, so they are
// memoized: unrelated parent updates (composer typing, sidebar polling) must
// not rebuild or remount the message list. Work-segment keys are anchored to
// the turn and to segment position — never to pending-vs-persisted state — so
// streaming updates mutate disclosures in place instead of remounting them
// (no lost <details> open state, no sudden height jumps while scrolling).
function buildTurnViews(messages: ChatMessage[]): TurnView[] {
  const groups: ChatMessage[][] = []

  for (const message of messages) {
    if (message.message_kind === 'human' || groups.length === 0) {
      groups.push([message])
      continue
    }
    const current = groups.at(-1)
    if (!current) {
      groups.push([message])
    } else {
      current.push(message)
    }
  }

  return groups.map((group, groupIndex) => {
    const human = group[0]?.message_kind === 'human' ? group[0] : null
    const turnKey = human?.id ?? group[0]?.id ?? `group:${groupIndex}`
    const responses = human ? group.slice(1) : group
    const segments: TurnSegment[] = []

    const pushWorkMessage = (workMessage: ChatMessage): void => {
      const prev = segments.at(-1)
      if (prev && prev.kind === 'work') {
        prev.messages.push(workMessage)
      } else {
        segments.push({
          kind: 'work',
          key: `work:${turnKey}:${segments.length}`,
          messages: [workMessage],
        })
      }
    }

    for (const response of responses) {
      const visibleReply = hasVisibleAssistantText(response)
      const hasToolUse = response.content.some((block) => block.type === 'tool_use')
      if (visibleReply && hasToolUse) {
        const replyBlocks = response.content.filter((block) => block.type !== 'tool_use')
        const toolBlocks = response.content.filter((block) => block.type === 'tool_use')
        segments.push({
          kind: 'reply',
          key: `reply:${response.id}`,
          message: { ...response, content: replyBlocks },
        })
        pushWorkMessage({
          ...response,
          id: `${response.id}:tools`,
          content: toolBlocks,
          delivery_refs: [],
          deliveries: undefined,
        })
      } else if (visibleReply && !hasToolUse) {
        segments.push({ kind: 'reply', key: `reply:${response.id}`, message: response })
      } else {
        pushWorkMessage(response)
      }
    }

    return { key: turnKey, human, segments }
  })
}

export const Transcript = memo(function Transcript({
  messages,
  running,
  toolProgress,
  streamingChannel,
  humanFallback,
  showChannelIdentity = false,
}: {
  messages: ChatMessage[]
  running: boolean
  toolProgress: string | null
  streamingChannel: 'thinking' | 'text' | null
  humanFallback?: string
  showChannelIdentity?: boolean
}): ReactNode {
  const { t } = useTranslation()
  const turnViews = useMemo(() => buildTurnViews(messages), [messages])
  const activeGroupIndex = turnViews.length - 1

  return turnViews.map((turn, groupIndex) => {
    const { human } = turn
    const segments = turn.segments
    const active = running && groupIndex === activeGroupIndex
      && (segments.length === 0 || segments.at(-1)?.kind === 'work')

    // The pending placeholder intentionally shares the key the first real work
    // segment will receive, so the working→saved transition reuses the same
    // <details> node instead of remounting it.
    const renderedSegments = active && segments.at(-1)?.kind !== 'work'
      ? [
          ...segments,
          { kind: 'work' as const, key: `work:${turn.key}:${segments.length}`, messages: [] },
        ]
      : segments

    const activeWorkIndex = active
      ? renderedSegments.findLastIndex((segment) => segment.kind === 'work')
      : -1

    return (
      <div className="chat-turn" key={turn.key}>
        {human ? (
          <MessageRow
            message={human}
            humanFallback={humanFallback}
            showChannelIdentity={showChannelIdentity}
          />
        ) : null}
        {renderedSegments.map((segment, segmentIndex) => {
          if (segment.kind === 'reply') {
            return <MessageRow key={segment.key} message={segment.message} />
          }
          const isActiveSegment = segmentIndex === activeWorkIndex
          const latestTool = findLatestTool(segment.messages)
          const summary = isActiveSegment
            ? streamingChannel === 'text' ? t('chat.generating')
              : streamingChannel === 'thinking' ? t('chat.thinkingInProgress')
              : toolProgress ?? (latestTool
                ? t('chat.currentWork', { tool: latestTool, defaultValue: 'Working · {{tool}}' })
                : t('chat.waitingForModel'))
            : t('chat.workDetails', {
                count: segment.messages.length,
                defaultValue: 'Work details · {{count}} steps',
              })
          return (
            <details
              key={segment.key}
              className={cn(
                'chat-work-log mb-5 overflow-hidden rounded-xl border border-[var(--border)] bg-[var(--sidebar)]/70 text-[var(--ink-secondary)]',
                isActiveSegment && 'chat-work-log-active border-[var(--brand-border)]',
              )}
            >
              <summary className="flex cursor-pointer items-center gap-2.5 px-3.5 py-2.5 text-[13px] font-medium text-[var(--ink-secondary)] select-none hover:text-[var(--ink)]">
                <span
                  aria-hidden="true"
                  className="chat-work-status h-2 w-2 shrink-0 rounded-full bg-[var(--ink-muted)]"
                />
                <span className="min-w-0 flex-1 truncate">{summary}</span>
                <ChevronRight className="oo-chevron h-3.5 w-3.5 shrink-0 text-[var(--ink-muted)] transition-transform" aria-hidden="true" />
              </summary>
              <div className="chat-work-log-messages border-t border-[var(--border)] bg-[var(--canvas)]/60 px-4 pt-3.5 pb-1">
                {segment.messages.map((message) => <MessageRow key={message.id} message={message} compact />)}
              </div>
            </details>
          )
        })}
      </div>
    )
  })
})

function hasVisibleAssistantText(message: ChatMessage): boolean {
  if (!['assistant', 'synthetic_assistant_error'].includes(message.message_kind)) return false
  return message.delivery_refs.length > 0 || message.content.some((block) => (
    block.type === 'text' && typeof block.text === 'string' && block.text.trim().length > 0
  ))
}

function findLatestTool(messages: ChatMessage[]): string | null {
  for (let messageIndex = messages.length - 1; messageIndex >= 0; messageIndex -= 1) {
    const message = messages[messageIndex]
    for (let blockIndex = message.content.length - 1; blockIndex >= 0; blockIndex -= 1) {
      const block = message.content[blockIndex]
      if (block.type === 'tool_use' && typeof block.name === 'string') return block.name
    }
  }
  return null
}

export const ContentBlocks = memo(function ContentBlocks({
  blocks,
}: {
  blocks: ContentBlock[]
}): ReactNode {
  const { t } = useTranslation()
  return blocks.map((block, index) => {
    if (block.type === 'text' && typeof block.text === 'string') {
      return <ReactMarkdown key={index} remarkPlugins={[remarkGfm]}>{block.text}</ReactMarkdown>
    }
    if (block.type === 'thinking' && typeof block.thinking === 'string') {
      return (
        <details
          key={index}
          className="chat-thinking my-2.5 overflow-hidden rounded-xl border border-[var(--border)] bg-[var(--sidebar)]/60 text-[13px] text-[var(--ink-secondary)]"
        >
          <summary className="flex cursor-pointer items-center gap-2 px-3 py-2 font-medium text-[var(--ink-secondary)] select-none hover:text-[var(--ink)]">
            <Brain className="h-3.5 w-3.5 shrink-0 text-[var(--brand-ink)]" aria-hidden="true" />
            <span>{t('chat.thinking', { defaultValue: 'Thinking' })}</span>
            <ChevronRight className="oo-chevron ml-auto h-3.5 w-3.5 shrink-0 text-[var(--ink-muted)] transition-transform" aria-hidden="true" />
          </summary>
          <p className="m-0 whitespace-pre-wrap border-t border-[var(--border)] px-3.5 py-2.5 text-[13px] leading-relaxed text-[var(--ink-secondary)]">
            {block.thinking}
          </p>
        </details>
      )
    }
    if (block.type === 'tool_use') {
      return (
        <details
          key={index}
          className="chat-tool-block my-2 overflow-hidden rounded-xl border border-[var(--border)] bg-[var(--surface)] text-[13px]"
        >
          <summary className="flex cursor-pointer items-center gap-2 px-3 py-2 font-medium text-[var(--ink-secondary)] select-none hover:text-[var(--ink)]">
            <Wrench className="h-3.5 w-3.5 shrink-0 text-[var(--ink-muted)]" aria-hidden="true" />
            <span className="truncate font-mono text-[12.5px]">
              {t('chat.callTool', {
                tool: String(block.name ?? t('chat.unknownTool', { defaultValue: 'unknown tool' })),
                defaultValue: 'Tool call: {{tool}}',
              })}
            </span>
            <ChevronRight className="oo-chevron ml-auto h-3.5 w-3.5 shrink-0 text-[var(--ink-muted)] transition-transform" aria-hidden="true" />
          </summary>
          <pre className="m-0 max-h-[280px] overflow-auto border-t border-[var(--border)] bg-[var(--sidebar)] p-3 text-[12px] leading-relaxed text-[var(--ink)]">
            {formatUnknown(block.input)}
          </pre>
        </details>
      )
    }
    if (block.type === 'tool_result') {
      return (
        <details
          key={index}
          className={cn(
            'chat-tool-block my-2 overflow-hidden rounded-xl border text-[13px]',
            block.is_error
              ? 'border-[color-mix(in_srgb,var(--danger),transparent_72%)] bg-[var(--danger-soft)]/50'
              : 'border-[var(--border)] bg-[var(--surface)]',
          )}
        >
          <summary className="flex cursor-pointer items-center gap-2 px-3 py-2 font-medium text-[var(--ink-secondary)] select-none hover:text-[var(--ink)]">
            {block.is_error ? (
              <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-[var(--danger)]" aria-hidden="true" />
            ) : (
              <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-[var(--success)]" aria-hidden="true" />
            )}
            <span>
              {block.is_error
                ? t('chat.toolFailed', { defaultValue: 'Tool failed' })
                : t('chat.toolResult', { defaultValue: 'Tool result' })}
            </span>
            <ChevronRight className="oo-chevron ml-auto h-3.5 w-3.5 shrink-0 text-[var(--ink-muted)] transition-transform" aria-hidden="true" />
          </summary>
          <pre className="m-0 max-h-[280px] overflow-auto border-t border-[var(--border)] bg-[var(--sidebar)] p-3 text-[12px] leading-relaxed text-[var(--ink)]">
            {formatUnknown(block.content)}
          </pre>
        </details>
      )
    }
    if (block.type === 'image') {
      return <p key={index} className="chat-muted text-[13px] text-[var(--ink-muted)]">{t('chat.image', { defaultValue: '[Image]' })}</p>
    }
    return null
  })
})

function formatUnknown(value: unknown): string {
  if (typeof value === 'string') return value
  return JSON.stringify(value, null, 2)
}

function formatTime(value: string, language: string | undefined): string {
  return new Intl.DateTimeFormat(language === 'zh-CN' ? 'zh-CN' : 'en', {
    hour: '2-digit',
    minute: '2-digit',
  }).format(new Date(value))
}
