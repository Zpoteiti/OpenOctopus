import type { MessageAttachmentRef } from '../api/types'

export type { MessageAttachmentRef } from '../api/types'

export interface ContentBlock {
  type: string
  text?: string
  thinking?: string
  name?: string
  input?: unknown
  content?: unknown
  is_error?: boolean
  [key: string]: unknown
}

export interface ChatMessage {
  id: string
  session_id: string
  role: 'user' | 'assistant'
  message_kind: string
  content: ContentBlock[]
  attachment_refs: MessageAttachmentRef[]
  delivery_refs: Record<string, unknown>[]
  sender?: MessageSender | null
  source_message_id?: string | null
  channel_context?: ChannelContext | null
  deliveries?: ChannelDelivery[]
  created_at: string
}

export interface PendingMessage {
  id: string
  session_id: string
  content: ContentBlock[]
  attachment_refs: MessageAttachmentRef[]
  sender?: MessageSender | null
  source_message_id?: string | null
  channel_context?: ChannelContext | null
  effort: string | null
  received_at: string
  /** Local follow-up acceptance state; server rows omit it. */
  disposition?: 'started' | 'queued'
}

export interface MessageSender {
  id: string
  display_name: string | null
  openoctopus_username?: string | null
  classification: 'owner' | 'allowed_non_owner' | 'internal'
}

export interface ChannelContextEntry {
  source_message_id: string | null
  sender_id: string | null
  sender_display_name: string | null
  openoctopus_username?: string | null
  sent_at: string | null
  text: string
  attachment_summaries: string[]
}

export interface ChannelContext {
  entries: ChannelContextEntry[]
  included_count: number
  omitted_count: number
}

export interface ChannelDelivery {
  channel: 'discord' | 'telegram' | 'slack' | 'wecom' | 'wechat'
  chat_id: string
  origin: 'final' | 'message_tool' | 'policy_notice'
  status: 'prepared' | 'attempting' | 'sent' | 'partial' | 'failed' | 'unknown'
  total_actions: number
  visible_sent_actions: number
  error_code: string | null
  error_message: string | null
  created_at: string
}

export interface MessageHistory {
  messages: ChatMessage[]
  pending_messages: PendingMessage[]
  status: 'idle' | 'running' | 'failed' | 'abandoned'
  active_turn_id: string | null
  last_message_id: string | null
  pending_count: number
  delegate_count?: number
  active_delegate_count: number
  has_more_before: boolean
}

export const emptyHistory = (): MessageHistory => ({
  messages: [],
  pending_messages: [],
  status: 'idle',
  active_turn_id: null,
  last_message_id: null,
  pending_count: 0,
  delegate_count: 0,
  active_delegate_count: 0,
  has_more_before: false,
})

export function upsertMessage(messages: ChatMessage[], incoming: ChatMessage): ChatMessage[] {
  const byId = new Map(messages.map((message) => [message.id, message]))
  byId.set(incoming.id, incoming)
  return [...byId.values()].sort(compareMessages)
}

export function mergeHistory(current: MessageHistory, incoming: MessageHistory): MessageHistory {
  const messages = incoming.messages.reduce(upsertMessage, current.messages)
  const persistedIds = new Set(messages.map((message) => message.id))
  const firstCurrent = current.messages[0]
  const firstIncoming = incoming.messages[0]
  // Cursor pages have earlier rows on the server that are already visible here.
  // The oldest loaded page owns whether any history is actually missing.
  const hasMoreBefore = firstCurrent && (!firstIncoming || compareMessages(firstCurrent, firstIncoming) <= 0)
    ? current.has_more_before : incoming.has_more_before

  return {
    ...incoming,
    messages,
    pending_messages: incoming.pending_messages.filter((message) => !persistedIds.has(message.id)),
    has_more_before: hasMoreBefore,
  }
}

function compareMessages(left: ChatMessage, right: ChatMessage): number {
  return left.created_at.localeCompare(right.created_at) || left.id.localeCompare(right.id)
}
