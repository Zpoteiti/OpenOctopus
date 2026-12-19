import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  ArrowLeft,
  ArrowUp,
  Brain,
  ChevronRight,
  Laptop,
  Loader2,
  Paperclip,
  Pencil,
  RefreshCw,
  Server,
  Shield,
  Sparkles,
  Square,
  Trash2,
  Upload,
  Workflow,
  X,
  Zap,
} from 'lucide-react'
import type { ClipboardEvent, FormEvent, ReactNode } from 'react'
import { useCallback, useContext, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'

import { ApiError, apiJson } from '../api/client'
import type { CapabilityItem, Device, Effort, Session } from '../api/types'
import { AuthenticatedUserContext } from '../auth/context'
import { StatusBadge } from '../components/Page'
import { BrandMark } from '../ui/BrandMark'
import { cn } from '../ui/cn'
import {
  MessageStreamError,
  cancelSession,
  deleteSession,
  chatErrorMessage,
  loadPendingInteractions,
  loadSession,
  loadSessions,
  renameSession,
  sendChatMessage,
  updateSessionSettings,
  uploadBrowserAttachment,
  validateBrowserAttachmentFiles,
  type MessageAttachmentRef,
  type StreamEvent,
} from './chatApi'
import { AttachmentPicker, type AttachmentPickerSource } from './AttachmentPicker'
import { DelegateTasksDrawer } from './DelegateTasksDrawer'
import {
  InteractionCard,
  type PendingInteraction,
} from './InteractionCards'

type PermissionMode = 'read_only' | 'request_review' | 'turbo'

const CAPABILITY_KIND_LABEL_KEYS = {
  mcp: 'chat.capabilityKindMcp',
  skill: 'chat.capabilityKindSkill',
  skill_group: 'chat.capabilityKindGroup',
  browser: 'chat.capabilityKindBrowser',
  plugin: 'chat.capabilityKindPlugin',
  self: 'chat.capabilityKindSelf',
} as const satisfies Record<CapabilityItem['kind'], string>

function capabilityKindLabelKey(kind: CapabilityItem['kind']): string {
  return CAPABILITY_KIND_LABEL_KEYS[kind] ?? CAPABILITY_KIND_LABEL_KEYS.skill
}

/** Read-marker retry backoff and history catch-up tuning. */
const READ_MARKER_RETRY_BASE_MS = 1_500
const READ_MARKER_RETRY_MAX_MS = 15_000
const READ_MARKER_MAX_ATTEMPTS = 6
const HISTORY_CATCH_UP_DEBOUNCE_MS = 1_500
/** Scroll distance (px) that still counts as "pinned to the bottom". */
const SCROLL_BOTTOM_THRESHOLD_PX = 32
import {
  upsertMessage,
  type ContentBlock,
} from './model'
import {
  attachmentFilename, canSubmitDraftAttachment, clipboardImageFiles,
  type DraftAttachment,
} from './attachments'
import { AttachmentRefs, ChannelContextDetails, ContentBlocks, MessageAuthor, Transcript } from './Transcript'
import { useRecoveredHistory } from './useRecoveredHistory'
import './ChatPage.css'

export interface ChatPageProps {
  pollIntervalMs?: number
  idFactory?: () => string
}

interface NoticeState {
  sessionId: string | null
  message: string
}

interface LivePreview {
  text: string
  thinking: string
  toolProgress: string | null
}

function emptyLivePreview(): LivePreview {
  return { text: '', thinking: '', toolProgress: null }
}

export function ChatPage({
  pollIntervalMs = 1_000,
  idFactory = randomUuid,
}: ChatPageProps): ReactNode {
  const { t } = useTranslation()
  const { sessionId } = useParams<{ sessionId: string }>()
  const [searchParams] = useSearchParams()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const currentUser = useContext(AuthenticatedUserContext)
  const sessions = useQuery({
    queryKey: ['sessions'],
    queryFn: loadSessions,
    staleTime: 15_000,
  })
  const devices = useQuery({
    queryKey: ['devices'],
    queryFn: () => apiJson<Device[]>('/api/devices'),
    staleTime: 15_000,
  })
  const [locallyCreatedSessionId, setLocallyCreatedSessionId] = useState<string | null>(null)
  const isLocalWebSession = sessionId !== undefined && sessionId === locallyCreatedSessionId
  const sessionFromList = sessions.data?.find((candidate) => candidate.id === sessionId)
  const sessionDetail = useQuery({
    queryKey: ['session', sessionId],
    queryFn: () => loadSession(sessionId!),
    enabled: Boolean(sessionId && sessions.isSuccess && !sessionFromList && !isLocalWebSession),
    retry: false,
  })
  const session = sessionFromList ?? sessionDetail.data
  const requestedAutomation = automationChannel(searchParams.get('automation'))
  const source = automationChannel(session?.channel) ?? (!session ? requestedAutomation : null)
  const externalSource = externalChannel(session?.channel)
  const [tasksOpen, setTasksOpen] = useState(false)
  const [historyReload, setHistoryReload] = useState({ version: 0, fromStart: true })
  const requestHistoryReload = useCallback((fromStart: boolean) => {
    setHistoryReload((current) => ({ version: current.version + 1, fromStart }))
  }, [])
  const { history, historyError, updateHistory } = useRecoveredHistory(
    sessionId,
    pollIntervalMs,
    historyReload.version,
    historyReload.fromStart,
  )
  const [text, setText] = useState('')
  const [attachments, setAttachments] = useState<DraftAttachment[]>([])
  const attachmentsRef = useRef<DraftAttachment[]>(attachments)
  const attachmentTasks = useRef(new Map<string, Promise<void>>())
  const draftGeneration = useRef(0)
  const draftTransfer = useRef<{
    sessionId: string
    text: string
    attachments: DraftAttachment[]
  } | null>(null)
  const [attachmentMenuOpen, setAttachmentMenuOpen] = useState(false)
  const [pickerSource, setPickerSource] = useState<AttachmentPickerSource | null>(null)
  const [effort, setEffort] = useState<Effort | ''>('')
  const [interactions, setInteractions] = useState<PendingInteraction[]>([])
  const [permissionModeDraft, setPermissionModeDraft] = useState<{
    sessionId: string
    mode: PermissionMode
  } | null>(null)
  const [newSessionPermissionMode, setNewSessionPermissionMode] = useState<PermissionMode | null>(
    null,
  )
  const [submittingSessions, setSubmittingSessions] = useState<ReadonlySet<string>>(() => new Set())
  const [streamingSessions, setStreamingSessions] = useState<ReadonlySet<string>>(() => new Set())
  const [liveBySession, setLiveBySession] = useState<Record<string, LivePreview>>({})
  const [cancelling, setCancelling] = useState(false)
  const [notice, setNotice] = useState<NoticeState | null>(null)
  const [visibleLatestKey, setVisibleLatestKey] = useState<string | null>(null)
  const [readRetryTick, setReadRetryTick] = useState(0)
  const [renaming, setRenaming] = useState(false)
  const [titleDraft, setTitleDraft] = useState('')
  const [deletingSessionId, setDeletingSessionId] = useState<string | null>(null)
  const [savingPersonalResources, setSavingPersonalResources] = useState(false)
  const [mentionState, setMentionState] = useState<{ start: number; end: number; query: string } | null>(null)
  const [mentionIndex, setMentionIndex] = useState(0)
  const composerRef = useRef<HTMLTextAreaElement>(null)
  const fileInput = useRef<HTMLInputElement>(null)
  const chatScroll = useRef<HTMLDivElement>(null)
  const latestMessageMarker = useRef<HTMLSpanElement>(null)
  const lastReadRequest = useRef<string | null>(null)
  const inFlightReadMarker = useRef<string | null>(null)
  const lastFailedReadMarker = useRef<string | null>(null)
  const readMarkerAttempts = useRef(0)
  const readMarkerRetryTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const historyCatchUpTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const historyCatchUpNotBefore = useRef(0)
  const userScrolledFromBottom = useRef(false)
  const activeViewSession = useRef<string | null>(sessionId ?? locallyCreatedSessionId)

  useEffect(() => {
    if (!sessionId) return
    let cancelled = false
    const load = async (): Promise<void> => {
      try {
        const pending = await loadPendingInteractions(sessionId)
        if (!cancelled) setInteractions(pending)
      } catch {
        if (!cancelled) setInteractions([])
      }
    }
    void load()
    return () => {
      cancelled = true
    }
  }, [sessionId])

  const effectivePermissionMode: PermissionMode =
    (permissionModeDraft && permissionModeDraft.sessionId === sessionId
      ? permissionModeDraft.mode
      : sessionId === undefined && newSessionPermissionMode
        ? newSessionPermissionMode
        : session?.permission_mode) ?? 'request_review'

  const visibleInteractions = interactions.filter(
    (interaction) => sessionId !== undefined && interaction.session_id === sessionId,
  )

  useEffect(() => {
    if (
      session &&
      permissionModeDraft &&
      permissionModeDraft.sessionId === session.id &&
      session.permission_mode !== permissionModeDraft.mode
    ) {
      void apiJson<Session>(`/api/sessions/${session.id}`, {
        method: 'PATCH',
        body: JSON.stringify({ permission_mode: permissionModeDraft.mode }),
      })
        .then(() => {
          void queryClient.invalidateQueries({ queryKey: ['sessions'] })
        })
        .catch(() => undefined)
    }
  }, [session, permissionModeDraft, queryClient])

  const submittingRef = useRef(new Set<string>())
  const streamCountsRef = useRef(new Map<string, number>())

  const markSubmitting = useCallback((targetSessionId: string, active: boolean): void => {
    if (active) submittingRef.current.add(targetSessionId)
    else submittingRef.current.delete(targetSessionId)
    setSubmittingSessions((current) => {
      if (current.has(targetSessionId) === active) return current
      const next = new Set(current)
      if (active) next.add(targetSessionId)
      else next.delete(targetSessionId)
      return next
    })
  }, [])
  // Several streams may be open for one session (a queued follow-up keeps its
  // own stream). The session counts as streaming while any stream is open.
  const markStreaming = useCallback((targetSessionId: string, active: boolean): void => {
    const counts = streamCountsRef.current
    const next = Math.max(0, (counts.get(targetSessionId) ?? 0) + (active ? 1 : -1))
    counts.set(targetSessionId, next)
    setStreamingSessions((current) => {
      const has = current.has(targetSessionId)
      if (next > 0 && !has) return new Set(current).add(targetSessionId)
      if (next === 0 && has) {
        const copy = new Set(current)
        copy.delete(targetSessionId)
        return copy
      }
      return current
    })
  }, [])
  const updateLive = useCallback((targetSessionId: string, updater: (current: LivePreview) => LivePreview): void => {
    setLiveBySession((current) => ({
      ...current,
      [targetSessionId]: updater(current[targetSessionId] ?? emptyLivePreview()),
    }))
  }, [])
  const clearLive = useCallback((targetSessionId: string): void => {
    setLiveBySession((current) => {
      if (!(targetSessionId in current)) return current
      const next = { ...current }
      delete next[targetSessionId]
      return next
    })
  }, [])

  const isChannelSession = session?.scope === 'channel'
  const showChannelIdentity = Boolean(session && (isChannelSession || session.channel !== 'web'))
  const humanSenderFallback = (!showChannelIdentity && currentUser?.name)
    ? currentUser.name
    : t('chat.you', { defaultValue: 'You' })
  const canManage = session ? session.can_manage !== false : true
  const writable = sessionId === undefined || (session?.channel === 'web' && !session.parent_session_id && !isChannelSession) || isLocalWebSession
  const isAgentWorking = Boolean(
    history?.status === 'running'
    || (history && history.active_delegate_count > 0)
    || session?.cancel_requested,
  )
  const capabilitiesQuery = useQuery({
    queryKey: ['capabilities', currentUser?.id, sessionId ?? null],
    queryFn: ({ signal }) => apiJson<CapabilityItem[]>(
      sessionId ? `/api/capabilities?session_id=${encodeURIComponent(sessionId)}` : '/api/capabilities',
      { signal },
    ),
    enabled: writable && mentionState !== null,
    staleTime: 30_000,
    retry: false,
  })
  const filteredCapabilities = mentionState
    ? (capabilitiesQuery.data ?? [])
        .filter((item) => {
          const query = mentionState.query.toLowerCase()
          return !query || item.handle.toLowerCase().includes(query) || item.title.toLowerCase().includes(query)
        })
        .slice(0, 10)
    : []
  const safeMentionIndex = filteredCapabilities.length
    ? Math.min(mentionIndex, filteredCapabilities.length - 1)
    : 0
  const title = session?.title && session.title !== 'New chat' ? session.title : t('nav.newChat')
  const viewSessionId = sessionId ?? locallyCreatedSessionId
  const renderedLastMessageId = history?.messages.at(-1)?.id ?? null
  const live = viewSessionId ? liveBySession[viewSessionId] : undefined
  const showingStream = Boolean(
    live && (live.text || live.thinking || live.toolProgress)
  )
  const composerTargetSessionId = sessionId ?? locallyCreatedSessionId
  const submittingHere = composerTargetSessionId !== null && submittingSessions.has(composerTargetSessionId)
  const visibleNotice = notice?.sessionId === viewSessionId ? notice.message : null
  const attachmentsSendable = attachments.every(canSubmitDraftAttachment)
  const activeDelegateCount = history?.active_delegate_count ?? 0
  const delegateCount = Math.max(history?.delegate_count ?? 0, activeDelegateCount)
  const initiallyScrolledSession = useRef<string | null>(null)
  const followLatestSession = useRef<string | null>(null)

  function replaceAttachments(next: DraftAttachment[]): void {
    attachmentsRef.current = next
    setAttachments(next)
  }

  function updateAttachments(updater: (current: DraftAttachment[]) => DraftAttachment[]): void {
    replaceAttachments(updater(attachmentsRef.current))
  }

  function applyCapabilityMention(item: CapabilityItem): void {
    if (!mentionState) return
    const before = text.slice(0, mentionState.start)
    const after = text.slice(mentionState.end)
    const insertion = `@${item.handle}${after.startsWith(' ') ? '' : ' '}`
    const nextText = `${before}${insertion}${after}`
    const nextCursor = before.length + insertion.length
    setText(nextText)
    setMentionState(null)
    setMentionIndex(0)
    window.requestAnimationFrame(() => {
      composerRef.current?.focus()
      composerRef.current?.setSelectionRange(nextCursor, nextCursor)
    })
  }

  function handleComposerPaste(event: ClipboardEvent<HTMLTextAreaElement>): void {
    const images = clipboardImageFiles(event)
    if (images.length) void addBrowserFiles(images)
  }

  useLayoutEffect(() => {
    activeViewSession.current = viewSessionId
  }, [viewSessionId])

  useLayoutEffect(() => {
    const transferred = sessionId && draftTransfer.current?.sessionId === sessionId
      ? draftTransfer.current
      : null
    const nextAttachments = transferred?.attachments ?? []
    draftGeneration.current += 1
    attachmentsRef.current = nextAttachments
    if (transferred) draftTransfer.current = null
    setText(transferred?.text ?? '')
    setAttachments(nextAttachments)
    setAttachmentMenuOpen(false)
    setPickerSource(null)
    setMentionState(null)
    setMentionIndex(0)
    setRenaming(false)
    setTitleDraft('')
    setTasksOpen(false)
    // A freshly opened conversation starts pinned to its latest message.
    userScrolledFromBottom.current = false
  }, [sessionId])

  useLayoutEffect(() => {
    const root = chatScroll.current
    if (!root || !history || !viewSessionId) return
    const isInitialScroll = initiallyScrolledSession.current !== viewSessionId
    const isFollowingSend = followLatestSession.current === viewSessionId
    // A reader who scrolled away from the bottom is never yanked back by
    // polling, sidebar refreshes, or streaming updates; bottom-following
    // (initial open, send-follow, pinned updates) resumes once they return
    // (tracked by the scroll listener below). The scroll-away intent wins over
    // every follow mode.
    const isPinnedToBottom = !userScrolledFromBottom.current
    if (!isInitialScroll && !isPinnedToBottom) return

    root.scrollTop = root.scrollHeight
    if (isInitialScroll) {
      initiallyScrolledSession.current = viewSessionId
    }
    const isSendingThisSessionNow =
      composerTargetSessionId !== null && streamingSessions.has(composerTargetSessionId)
    const workingHere = isAgentWorking || isSendingThisSessionNow
    if (isFollowingSend && !workingHere && history.status !== 'running') {
      followLatestSession.current = null
    }
  }, [
    composerTargetSessionId,
    history,
    isAgentWorking,
    live,
    streamingSessions,
    viewSessionId,
  ])

  useEffect(() => {
    const root = chatScroll.current
    if (!root) return
    const handleScroll = (): void => {
      const distanceFromBottom = root.scrollHeight - root.scrollTop - root.clientHeight
      userScrolledFromBottom.current = distanceFromBottom > SCROLL_BOTTOM_THRESHOLD_PX
    }
    const handleWheelUp = (event: WheelEvent): void => {
      // Capture the intent synchronously: scroll events dispatch asynchronously,
      // so without this the auto-scroll effect could yank the reader back within
      // the same frame as the gesture.
      if (event.deltaY < 0) userScrolledFromBottom.current = true
    }
    root.addEventListener('scroll', handleScroll, { passive: true })
    root.addEventListener('wheel', handleWheelUp, { passive: true })
    return () => {
      root.removeEventListener('scroll', handleScroll)
      root.removeEventListener('wheel', handleWheelUp)
    }
  }, [])

  const refreshSessions = useCallback(async () => {
    await queryClient.invalidateQueries({ queryKey: ['sessions'] })
  }, [queryClient])

  // Pull the newest saved messages for the viewed session so the bottom marker
  // can advance the read cursor. One pending timer at a time plus a debounce
  // window keep it from looping; the caller only schedules it while the
  // viewed session is idle, unread, and visible.
  const scheduleHistoryCatchUp = useCallback((): void => {
    if (historyCatchUpTimer.current !== null) return
    const now = Date.now()
    if (now < historyCatchUpNotBefore.current) return
    historyCatchUpNotBefore.current = now + HISTORY_CATCH_UP_DEBOUNCE_MS
    historyCatchUpTimer.current = setTimeout(() => {
      historyCatchUpTimer.current = null
      requestHistoryReload(false)
    }, HISTORY_CATCH_UP_DEBOUNCE_MS)
  }, [requestHistoryReload])

  const sendReadMarker = useCallback((targetSessionId: string, messageId: string): void => {
    const requestKey = `${targetSessionId}:${messageId}`
    if (readMarkerRetryTimer.current !== null) {
      clearTimeout(readMarkerRetryTimer.current)
      readMarkerRetryTimer.current = null
    }
    // A different marker is a fresh opportunity: restart the retry budget.
    if (lastFailedReadMarker.current !== requestKey) readMarkerAttempts.current = 0
    inFlightReadMarker.current = requestKey
    lastReadRequest.current = requestKey
    void apiJson<Session>(`/api/sessions/${encodeURIComponent(targetSessionId)}`, {
      method: 'PATCH',
      body: JSON.stringify({ read_through_message_id: messageId }),
    })
      .then(async () => {
        await refreshSessions()
        // The marker only covers messages loaded before this request. If the
        // server still reports unread, newer messages landed in the meantime:
        // catch up once so the cursor can advance to them instead of sticking.
        const stillUnread = queryClient.getQueryData<Session[]>(['sessions'])
          ?.some((candidate) => candidate.id === targetSessionId && candidate.unread)
        if (stillUnread && activeViewSession.current === targetSessionId) {
          scheduleHistoryCatchUp()
        }
      })
      .catch(() => {
        if (lastReadRequest.current === requestKey) lastReadRequest.current = null
        lastFailedReadMarker.current = requestKey
        readMarkerAttempts.current += 1
        if (readMarkerAttempts.current > READ_MARKER_MAX_ATTEMPTS) return
        const delay = Math.min(
          READ_MARKER_RETRY_BASE_MS * 2 ** (readMarkerAttempts.current - 1),
          READ_MARKER_RETRY_MAX_MS,
        )
        // Backoff retry: a failed PATCH must not leave the unread dot stuck.
        // Re-run the read effect so current visibility/unread conditions
        // decide whether the marker is still worth sending.
        readMarkerRetryTimer.current = setTimeout(() => {
          readMarkerRetryTimer.current = null
          setReadRetryTick((current) => current + 1)
        }, delay)
      })
      .finally(() => {
        if (inFlightReadMarker.current === requestKey) inFlightReadMarker.current = null
      })
  }, [queryClient, refreshSessions, scheduleHistoryCatchUp])

  useEffect(() => () => {
    if (readMarkerRetryTimer.current !== null) clearTimeout(readMarkerRetryTimer.current)
    if (historyCatchUpTimer.current !== null) clearTimeout(historyCatchUpTimer.current)
  }, [])

  useEffect(() => {
    if (
      !sessionId
      || session?.channel !== 'web'
      || session.title !== 'New chat'
      || !history
      || history.status === 'running'
      || history.messages.length < 2
    ) {
      return
    }
    const timers = [
      window.setTimeout(() => {
        void refreshSessions()
      }, 2500),
      window.setTimeout(() => {
        void refreshSessions()
      }, 7000),
    ]
    return () => {
      for (const timer of timers) window.clearTimeout(timer)
    }
  }, [history, refreshSessions, session?.channel, session?.title, sessionId])

  useEffect(() => {
    const recoverWhenVisible = (): void => {
      if (document.visibilityState === 'visible' && sessionId) {
        requestHistoryReload(true)
      }
    }
    document.addEventListener('visibilitychange', recoverWhenVisible)
    return () => document.removeEventListener('visibilitychange', recoverWhenVisible)
  }, [requestHistoryReload, sessionId])

  useEffect(() => {
    const marker = latestMessageMarker.current
    const root = chatScroll.current
    const messageId = renderedLastMessageId
    if (!marker || !root || !sessionId || !messageId || typeof IntersectionObserver === 'undefined') return
    const requestKey = `${sessionId}:${messageId}`
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) {
        setVisibleLatestKey(requestKey)
      } else {
        // Scrolled away from the bottom: the newest message is not being read.
        // Clear the marker so the read cursor only advances while the reader
        // is actually looking at the latest message (and resumes when they
        // return to the bottom).
        setVisibleLatestKey(null)
      }
    }, { root })
    observer.observe(marker)
    return () => observer.disconnect()
  }, [renderedLastMessageId, sessionId])

  useEffect(() => {
    const messageId = renderedLastMessageId
    if (!sessionId || !session?.unread || !messageId || document.visibilityState === 'hidden') return
    const requestKey = `${sessionId}:${messageId}`
    if (visibleLatestKey !== requestKey) return
    if (lastReadRequest.current === requestKey) {
      // The cursor already covers the newest rendered message, yet the server
      // still reports unread: newer messages exist beyond the loaded list.
      // Pull them so the marker can advance instead of the dot sticking.
      scheduleHistoryCatchUp()
      return
    }
    if (inFlightReadMarker.current !== null) return
    sendReadMarker(sessionId, messageId)
  }, [
    historyReload.version,
    isAgentWorking,
    readRetryTick,
    renderedLastMessageId,
    scheduleHistoryCatchUp,
    sendReadMarker,
    session?.unread,
    sessionId,
    visibleLatestKey,
  ])

  function applyStarter(prompt: string): void {
    setText(prompt)
    composerRef.current?.focus()
  }

  const processEvent = useCallback((
    event: StreamEvent,
    targetSessionId: string,
    sentText: string,
    sentEffort: Effort | undefined,
    sentAttachments: MessageAttachmentRef[],
    applyHistory: boolean,
  ) => {
    if (event.type === 'message_accepted') {
      if (!applyHistory) return
      const pendingContent: ContentBlock[] = sentText.trim()
        ? [{ type: 'text', text: sentText }]
        : []
      updateHistory(targetSessionId, (current) => ({
        ...current,
        status: 'running',
        pending_messages: [
          ...current.pending_messages.filter((message) => message.id !== event.message_id),
          {
            id: event.message_id,
            session_id: targetSessionId,
            content: pendingContent,
            attachment_refs: sentAttachments,
            ...(currentUser ? {
              sender: {
                id: currentUser.id,
                display_name: currentUser.name,
                openoctopus_username: currentUser.name,
                classification: 'owner' as const,
              },
            } : {}),
            effort: sentEffort ?? null,
            received_at: new Date().toISOString(),
            disposition: event.disposition,
          },
        ],
        pending_count: current.pending_messages.some((message) => message.id === event.message_id)
          ? current.pending_count
          : current.pending_count + 1,
      }))
      return
    }

    if (event.type === 'turn_started') {
      updateLive(targetSessionId, (current) => ({ ...current, toolProgress: null }))
      if (!applyHistory) return
      const startedIds = new Set(event.message_ids)
      updateHistory(targetSessionId, (current) => {
        const startedMessages = current.pending_messages.filter((message) => startedIds.has(message.id))
        const messages = startedMessages.reduce((saved, message) => (
          saved.some((existing) => existing.id === message.id) ? saved : upsertMessage(saved, {
            ...message,
            role: 'user',
            message_kind: 'human',
            delivery_refs: [],
            created_at: message.received_at,
          })
        ), current.messages)
        return {
          ...current,
          status: 'running',
          active_turn_id: event.turn_id,
          messages,
          pending_messages: current.pending_messages.filter((message) => !startedIds.has(message.id)),
          pending_count: Math.max(0, current.pending_count - startedMessages.length),
          last_message_id: messages.at(-1)?.id ?? current.last_message_id,
        }
      })
      return
    }

    if (event.type === 'token_delta') {
      updateLive(targetSessionId, (current) => ({
        ...current,
        ...(event.channel === 'text'
          ? { text: current.text + event.text }
          : { thinking: current.thinking + event.text }),
      }))
      return
    }

    if (event.type === 'tool_progress') {
      const progress = event.kind === 'tool_started'
        ? t('chat.progressStarted', { defaultValue: 'running' })
        : event.kind === 'tool_finished'
          ? t('chat.progressFinished', { defaultValue: 'completed' })
          : event.kind
      updateLive(targetSessionId, (current) => ({
        ...current,
        toolProgress: t('chat.toolRunning', {
          tool: event.tool_name,
          progress: ` · ${progress}`,
          defaultValue: 'Running: {{tool}}{{progress}}',
        }),
      }))
      return
    }

    if (event.type === 'message_persisted') {
      if (applyHistory) {
        updateHistory(targetSessionId, (current) => ({
          ...current,
          messages: upsertMessage(current.messages, event.message),
          pending_messages: current.pending_messages.filter((message) => message.id !== event.message.id),
          pending_count: Math.max(0, current.pending_count - (
            current.pending_messages.some((message) => message.id === event.message.id) ? 1 : 0
          )),
          last_message_id: event.message.id,
        }))
      }
      if (event.message.role === 'assistant') {
        updateLive(targetSessionId, (current) => ({ ...current, text: '', thinking: '' }))
      }
      return
    }

    if (event.type === 'turn_finished') {
      updateLive(targetSessionId, (current) => ({ ...current, toolProgress: null }))
      return
    }

    if (event.type === 'interaction_requested') {
      setInteractions((current) => [
        ...current.filter((item) => item.id !== event.interaction_id),
        {
          id: event.interaction_id,
          session_id: targetSessionId,
          turn_id: event.turn_id,
          kind: event.kind,
          status: 'pending',
          payload: event.payload,
          response: null,
          expires_at: event.expires_at,
          created_at: new Date().toISOString(),
          resolved_at: null,
        },
      ])
      return
    }

    if (event.type === 'interaction_resolved') {
      setInteractions((current) =>
        current.filter((item) => item.id !== event.interaction_id),
      )
      return
    }

    if (event.type === 'stream_replaced') {
      // A newer message took over the live preview (same-tab follow-up or
      // another tab). This is a silent handoff: drop the stale preview and
      // let saved history plus the winning stream converge the view.
      clearLive(targetSessionId)
      return
    }

    if (event.type === 'session_deleted' && applyHistory) navigate('/chat', { replace: true })
  }, [clearLive, currentUser, navigate, t, updateHistory, updateLive])

  async function addBrowserFiles(selectedFiles: File[]): Promise<void> {
    if (!selectedFiles.length) return
    const generation = draftGeneration.current
    const currentAttachments = attachmentsRef.current
    if (currentAttachments.length + selectedFiles.length > 10) {
      setNotice({
        sessionId: viewSessionId,
        message: t('chat.tooManyAttachments', { defaultValue: 'A message can include at most 10 attachments.' }),
      })
      return
    }
    const drafts = selectedFiles.map((file) => ({
      id: idFactory(),
      name: file.name,
      source: t('chat.thisComputer', { defaultValue: 'This computer' }),
      status: 'uploading' as const,
      file,
    }))
    const existingBrowserFiles = currentAttachments.flatMap((attachment) => attachment.file ? [attachment.file] : [])
    updateAttachments((current) => [...current, ...drafts])
    setNotice(null)

    startBrowserAttachmentTask(drafts, [...existingBrowserFiles, ...selectedFiles], generation)
  }

  function startBrowserAttachmentTask(
    drafts: DraftAttachment[],
    filesToValidate: File[],
    generation: number,
  ): void {
    const draftIds = new Set(drafts.map((draft) => draft.id))
    updateAttachments((current) => current.map((attachment) => draftIds.has(attachment.id)
      ? { ...attachment, status: 'uploading' }
      : attachment))
    const task = (async () => {
      let failure: unknown
      try {
        await validateBrowserAttachmentFiles(filesToValidate)
        if (generation !== draftGeneration.current) return
        const results = await Promise.allSettled(drafts.map(async (draft) => {
          if (!attachmentsRef.current.some((attachment) => attachment.id === draft.id)) return
          try {
            const ref = await uploadBrowserAttachment(draft.file, draft.id)
            if (generation !== draftGeneration.current) return
            updateAttachments((current) => current.map((attachment) => attachment.id === draft.id
              ? { ...attachment, status: 'ready', ref }
              : attachment))
          } catch (caught) {
            if (generation === draftGeneration.current) {
              updateAttachments((current) => current.map((attachment) => attachment.id === draft.id
                ? { ...attachment, status: 'failed' }
                : attachment))
            }
            throw caught
          }
        }))
        failure = results.find((result) => result.status === 'rejected')?.reason ?? null
      } catch (caught) {
        failure = caught
        if (generation === draftGeneration.current) {
          updateAttachments((current) => current.map((attachment) => draftIds.has(attachment.id)
            ? { ...attachment, status: 'failed' }
            : attachment))
        }
      }
      if (failure && generation === draftGeneration.current) {
        setNotice({
          sessionId: activeViewSession.current,
          message: chatErrorMessage(failure, t('chat.attachmentUploadFailed', {
            defaultValue: 'The attachment could not be uploaded.',
          })),
        })
      }
    })()
    for (const draft of drafts) attachmentTasks.current.set(draft.id, task)
    void task.finally(() => {
      for (const draft of drafts) {
        if (attachmentTasks.current.get(draft.id) === task) attachmentTasks.current.delete(draft.id)
      }
    })
  }

  async function waitForAttachmentTasks(draftIds: Set<string>): Promise<void> {
    const tasks = [...new Set([...draftIds].flatMap((draftId) => {
      const task = attachmentTasks.current.get(draftId)
      return task ? [task] : []
    }))]
    await Promise.allSettled(tasks)
  }

  function addExistingAttachment(ref: MessageAttachmentRef): void {
    if (attachmentsRef.current.length >= 10) {
      setNotice({
        sessionId: viewSessionId,
        message: t('chat.tooManyAttachments', { defaultValue: 'A message can include at most 10 attachments.' }),
      })
      return
    }
    updateAttachments((current) => [...current, {
      id: idFactory(),
      name: attachmentFilename(ref.path),
      source: ref.openoctopus_device === 'server'
        ? t('chat.serverWorkspace', { defaultValue: 'Server Workspace' })
        : ref.openoctopus_device,
      status: 'ready',
      ref,
    }])
    setPickerSource(null)
    setNotice(null)
  }

  async function submitDraft(
    event?: FormEvent<HTMLFormElement>,
    options: { interruptAfterAccept?: boolean } = {},
  ): Promise<void> {
    event?.preventDefault()
    const currentAttachments = attachmentsRef.current
    const targetSessionId = sessionId ?? idFactory()
    if (
      submittingRef.current.has(targetSessionId)
      || !currentAttachments.every(canSubmitDraftAttachment)
      || (!text.trim() && currentAttachments.length === 0)
    ) return

    const sentText = text
    let sentDraftAttachments = currentAttachments
    let sentAttachments: MessageAttachmentRef[] = []
    const sentEffort: Effort | undefined = effort === '' ? undefined : effort
    const isNewSession = sessionId === undefined
    const attachmentGeneration = draftGeneration.current
    const attachmentIds = new Set(currentAttachments.map((attachment) => attachment.id))
    const failedAtStart = currentAttachments.filter((attachment) => attachment.status === 'failed' && attachment.file)
    let shouldRecover = false
    let accepted = false
    // A follow-up sent while another stream is still open must not wipe the
    // running turn's live preview; a fresh send may reset stale preview state.
    const hadOpenStream = (streamCountsRef.current.get(targetSessionId) ?? 0) > 0

    // The submit lock only covers the brief window until the Server confirms
    // receipt (message_accepted); the long-lived stream never blocks typing.
    markSubmitting(targetSessionId, true)
    markStreaming(targetSessionId, true)
    if (isNewSession) {
      setLocallyCreatedSessionId(targetSessionId)
      if (newSessionPermissionMode) {
        setPermissionModeDraft({ sessionId: targetSessionId, mode: newSessionPermissionMode })
        setNewSessionPermissionMode(null)
      }
    }
    setNotice(null)
    setMentionState(null)

    try {
      if (failedAtStart.length) {
        startBrowserAttachmentTask(
          failedAtStart,
          currentAttachments.flatMap((attachment) => attachment.file ? [attachment.file] : []),
          attachmentGeneration,
        )
      }
      await waitForAttachmentTasks(attachmentIds)
      if (attachmentGeneration !== draftGeneration.current) return

      const settledAttachments = [...attachmentIds].flatMap((attachmentId) => {
        const attachment = attachmentsRef.current.find((candidate) => candidate.id === attachmentId)
        return attachment ? [attachment] : []
      })
      if (
        settledAttachments.length !== attachmentIds.size
        || !settledAttachments.every((attachment) => attachment.status === 'ready' && attachment.ref)
      ) {
        setNotice({
          sessionId: targetSessionId,
          message: t('chat.attachmentUploadFailed', { defaultValue: 'The attachment could not be uploaded.' }),
        })
        return
      }

      sentDraftAttachments = settledAttachments
      sentAttachments = settledAttachments.flatMap((attachment) => attachment.ref ? [attachment.ref] : [])
      activeViewSession.current = targetSessionId
      followLatestSession.current = targetSessionId
      setText('')
      replaceAttachments([])
      if (!hadOpenStream) clearLive(targetSessionId)

      await sendChatMessage({
        sessionId: targetSessionId,
        text: sentText,
        attachments: sentAttachments,
        effort: sentEffort,
        onEvent: (streamEvent) => {
          if (streamEvent.type === 'message_accepted') {
            accepted = true
            shouldRecover = true
            // Release the submit lock immediately: the composer is usable again
            // while this session's stream keeps rendering in the background.
            markSubmitting(targetSessionId, false)
            if (isNewSession) navigate(`/chat/${targetSessionId}`, { replace: true })
            if (options.interruptAfterAccept) {
              void cancelSession(targetSessionId).catch(() => undefined)
            }
          }
          // History updates apply to the viewed session; background sessions
          // keep their live preview fresh and reload from saved history when
          // their view becomes active again.
          processEvent(
            streamEvent,
            targetSessionId,
            sentText,
            sentEffort,
            sentAttachments,
            activeViewSession.current === targetSessionId,
          )
        },
      })
    } catch (error) {
      if (activeViewSession.current !== targetSessionId && !accepted) {
        // A background send failed; its session will surface errors on reload.
        return
      }
      if (error instanceof MessageStreamError) {
        shouldRecover = true
        setNotice({ sessionId: targetSessionId, message: error.message })
        if (error.accepted) {
          setText('')
        } else {
          setText(sentText)
          replaceAttachments(sentDraftAttachments)
          if (isNewSession) {
            draftTransfer.current = {
              sessionId: targetSessionId,
              text: sentText,
              attachments: sentDraftAttachments,
            }
          }
        }
        if (isNewSession) navigate(`/chat/${targetSessionId}`, { replace: true })
      } else {
        setText(sentText)
        replaceAttachments(sentDraftAttachments)
        setNotice({
          sessionId: targetSessionId,
          message: chatErrorMessage(error, t('chat.sendFailed', {
            defaultValue: 'The message could not be sent. Try again.',
          })),
        })
      }
    } finally {
      markSubmitting(targetSessionId, false)
      markStreaming(targetSessionId, false)
      if (shouldRecover && activeViewSession.current === targetSessionId) {
        requestHistoryReload(false)
      }
      await refreshSessions()
    }
  }

  function handleSubmit(event: FormEvent<HTMLFormElement>): Promise<void> {
    return submitDraft(event)
  }

  function handleInterruptSend(event?: FormEvent<HTMLFormElement>): Promise<void> {
    // Safe-order interrupt: queue the follow-up first (POST /messages waits for
    // message_accepted), then stop the current turn so the backend's pending
    // loop runs the queued message next with no race.
    return submitDraft(event, { interruptAfterAccept: true })
  }

  async function handleRename(event: FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault()
    const targetSessionId = sessionId
    const nextTitle = titleDraft.trim()
    if (!targetSessionId || !nextTitle) return
    try {
      await renameSession(targetSessionId, nextTitle)
      await refreshSessions()
      if (activeViewSession.current !== targetSessionId) return
      setRenaming(false)
      setNotice(null)
    } catch (error) {
      if (activeViewSession.current !== targetSessionId) return
      setNotice({
        sessionId: targetSessionId,
        message: chatErrorMessage(error, t('chat.renameFailed', {
          defaultValue: 'The conversation could not be renamed.',
        })),
      })
    }
  }

  const cancelTargetSessionId = composerTargetSessionId
  const isSendingThisSession = Boolean(
    cancelTargetSessionId !== null && streamingSessions.has(cancelTargetSessionId),
  )
  const hasComposerPayload = Boolean(text.trim() || attachments.length > 0)
  const showComposerStop = Boolean(
    canManage
    && cancelTargetSessionId
    && (isSendingThisSession || isAgentWorking),
  )
  const showInterruptSend = Boolean(
    canManage
    && cancelTargetSessionId
    && isAgentWorking
    && hasComposerPayload
    && !submittingHere,
  )

  async function handleCancel(): Promise<void> {
    if (!cancelTargetSessionId || cancelling) return
    setCancelling(true)
    try {
      const result = await cancelSession(cancelTargetSessionId)
      setNotice({
        sessionId: cancelTargetSessionId,
        message: result.cancel_requested
          ? t('chat.cancelRequested', { defaultValue: 'A stop was requested at the next supported stop point.' })
          : t('chat.nothingRunning', { defaultValue: 'No task is currently running.' }),
      })
      requestHistoryReload(false)
      await refreshSessions()
    } catch (error) {
      setNotice({
        sessionId: cancelTargetSessionId,
        message: chatErrorMessage(error, t('chat.cancelFailed', {
          defaultValue: 'The stop request failed.',
        })),
      })
    } finally {
      setCancelling(false)
    }
  }

  async function handleDelete(targetSessionId: string): Promise<void> {
    if (deletingSessionId) return
    setDeletingSessionId(targetSessionId)
    try {
      await deleteSession(targetSessionId)
      await refreshSessions()
      if (activeViewSession.current === targetSessionId) navigate(source ? '/automations' : '/chat', { replace: true })
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) {
        await refreshSessions()
        if (activeViewSession.current === targetSessionId) navigate(source ? '/automations' : '/chat', { replace: true })
        return
      }
      setNotice({
        sessionId: targetSessionId,
        message: chatErrorMessage(error, t('chat.deleteFailed', {
          defaultValue: 'The conversation could not be deleted.',
        })),
      })
    } finally {
      setDeletingSessionId((current) => current === targetSessionId ? null : current)
    }
  }

  async function handleTogglePersonalResources(allow: boolean): Promise<void> {
    if (!session || session.scope !== 'channel' || savingPersonalResources) return
    const targetSessionId = session.id
    setSavingPersonalResources(true)
    setNotice(null)
    try {
      const updated = await updateSessionSettings(targetSessionId, allow)
      queryClient.setQueryData<Session[]>(['sessions'], (current) => (
        current?.map((item) => (
          item.id === targetSessionId
            ? { ...item, allow_personal_resources: updated.allow_personal_resources }
            : item
        ))
      ))
      await refreshSessions()
    } catch (error) {
      setNotice({
        sessionId: targetSessionId,
        message: chatErrorMessage(error, t('chat.personalResourcesSaveFailed', {
          defaultValue: 'Could not update your personal resource setting for this session.',
        })),
      })
    } finally {
      setSavingPersonalResources(false)
    }
  }

  const readOnlyMessage = session?.parent_session_id
    ? t('chat.delegateReadOnly', { defaultValue: 'This delegate runs independently. Continue the task in its parent conversation.' })
    : isChannelSession && session
      ? t('chat.sharedChannelReadOnly', {
          channel: session.channel,
          defaultValue: 'This shared {{channel}} channel conversation is read-only in the browser.',
        })
      : session && session.channel !== 'web'
        ? t('chat.readOnly', {
            channel: session.channel,
            defaultValue: 'This {{channel}} conversation is read-only in the browser.',
          })
        : sessionId && sessions.isSuccess && !session && !sessionDetail.isPending && !isLocalWebSession
          ? t('chat.notFound', {
              defaultValue: 'This conversation was not found or is not available to this account.',
            })
          : null

  return (
    <div className="flex h-full min-h-0 flex-col bg-[var(--canvas)]">
      {/* Slim editorial top bar */}
      <header className="flex h-12 shrink-0 items-center justify-between gap-2 border-b border-[var(--border)] bg-[var(--canvas)]/90 px-3.5 backdrop-blur-sm sm:h-13 sm:gap-4 sm:px-5">
        <div className="flex min-w-0 items-center gap-2 text-[13.5px]">
          {source ? (
            <Link to="/automations" className="shrink-0 text-[var(--ink-muted)] transition-colors hover:text-[var(--ink)]">
              {t('nav.automations')}
            </Link>
          ) : externalSource ? (
            <Link to="/channels" className="shrink-0 text-[var(--ink-muted)] transition-colors hover:text-[var(--ink)]">
              {t('nav.channels')}
            </Link>
          ) : (
            <span className="hidden text-[var(--ink-muted)] sm:inline">{t('nav.chat')}</span>
          )}
          <span
            className={cn(
              'text-[var(--ink-muted)]/60',
              !source && !externalSource && 'hidden sm:inline',
            )}
            aria-hidden="true"
          >
            /
          </span>
          {source ? <StatusBadge tone="neutral">{t(`automations.${source}`)}</StatusBadge> : null}
          {externalSource ? <StatusBadge tone="brand">{t(`channels.platform.${externalSource}`)}</StatusBadge> : null}
          <strong className="truncate font-semibold text-[var(--ink)]">{title}</strong>
          {source ? (
            <Link
              className="ml-1 inline-flex items-center gap-1 rounded-lg px-2 py-1 text-[12.5px] font-medium text-[var(--brand-ink)] hover:bg-[var(--brand-soft)]"
              to="/automations"
            >
              <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
              {t('automations.back')}
            </Link>
          ) : session?.parent_session_id ? (
            <Link
              className="ml-1 inline-flex shrink-0 items-center gap-1 rounded-lg px-2 py-1 text-[12.5px] font-medium text-[var(--brand-ink)] hover:bg-[var(--brand-soft)]"
              to={`/chat/${session.parent_session_id}`}
            >
              <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
              {t('chat.backToParent', { defaultValue: 'Back to parent chat' })}
            </Link>
          ) : null}
        </div>

        <div className="flex shrink-0 items-center gap-2">
          <DeviceMenu devices={devices.data ?? []} />
          {sessionId ? (
            <div className="chat-session-controls flex items-center gap-1.5">
              {!session?.parent_session_id && delegateCount > 0 ? (
                <button
                  type="button"
                  className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2.5 text-[12.5px] font-medium text-[var(--ink-secondary)] transition-colors hover:bg-[var(--surface-subtle)] hover:text-[var(--ink)]"
                  onClick={() => setTasksOpen(true)}
                >
                  {activeDelegateCount > 0 ? (
                    <span className="h-2 w-2 rounded-full bg-[var(--brand)] animate-pulse" aria-hidden="true" />
                  ) : (
                    <Workflow className="h-3.5 w-3.5" aria-hidden="true" />
                  )}
                  <span>{t('chat.tasks', { defaultValue: 'Tasks' })}</span>
                  <span className="rounded-full bg-[var(--surface-subtle)] px-1.5 py-0.2 text-[11px] font-semibold tabular-nums text-[var(--ink)]">
                    {delegateCount}
                  </span>
                </button>
              ) : null}
              <button
                type="button"
                className="chat-session-control-optional inline-flex h-8 items-center gap-1.5 rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2.5 text-[12.5px] font-medium text-[var(--ink-secondary)] transition-colors hover:bg-[var(--surface-subtle)] hover:text-[var(--ink)]"
                onClick={() => requestHistoryReload(true)}
              >
                <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{t('common.refresh')}</span>
              </button>
              {!writable && canManage && isAgentWorking ? (
                <button
                  type="button"
                  disabled={cancelling}
                  className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-[color-mix(in_srgb,var(--warning),transparent_65%)] bg-[var(--warning-soft)] px-2.5 text-[12.5px] font-medium text-[var(--warning)] transition-colors hover:opacity-90 disabled:opacity-45"
                  onClick={() => void handleCancel()}
                >
                  <Square className="h-3 w-3 fill-current" aria-hidden="true" />
                  <span>{t('chat.stop', { defaultValue: 'Stop' })}</span>
                </button>
              ) : null}
              {canManage ? (
                <>
                  <button
                    type="button"
                    className="chat-session-control-optional inline-flex h-8 items-center gap-1.5 rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2.5 text-[12.5px] font-medium text-[var(--ink-secondary)] transition-colors hover:bg-[var(--surface-subtle)] hover:text-[var(--ink)]"
                    onClick={() => {
                      setTitleDraft(title)
                      setRenaming(true)
                    }}
                  >
                    <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>{t('chat.rename', { defaultValue: 'Rename' })}</span>
                  </button>
                  <DeleteSessionButton
                    key={sessionId}
                    sessionId={sessionId}
                    disabled={deletingSessionId !== null}
                    onDelete={handleDelete}
                  />
                </>
              ) : null}
            </div>
          ) : null}
        </div>
      </header>

      <div className="chat-page flex min-h-0 flex-1 flex-col overflow-hidden">
        <div ref={chatScroll} className="chat-scroll flex-1 min-h-0 overflow-y-auto" aria-live="polite">
          <div className="mx-auto w-full max-w-[740px] px-3.5 pb-6 pt-5 sm:px-5 sm:pb-8 sm:pt-7">
            {sessionId ? <h1 className="sr-only">{t('nav.chat')}: {title}</h1> : null}

            {renaming ? (
              <form
                className="mb-5 grid grid-cols-1 gap-2.5 rounded-2xl border border-[var(--border-strong)] bg-[var(--surface)] p-4 shadow-[var(--shadow-sm)] sm:grid-cols-[1fr_auto_auto] sm:items-end"
                onSubmit={(event) => void handleRename(event)}
              >
                <label htmlFor="chat-title" className="text-[12.5px] font-medium text-[var(--ink-secondary)] sm:col-span-3">
                  {t('chat.sessionTitle', { defaultValue: 'Conversation title' })}
                </label>
                <input
                  id="chat-title"
                  className="h-9 rounded-xl border border-[var(--border-strong)] bg-[var(--field)] px-3 text-[14px] text-[var(--ink)] outline-none focus:border-[var(--brand)] focus:ring-3 focus:ring-[var(--brand-soft)]"
                  value={titleDraft}
                  onChange={(event) => setTitleDraft(event.target.value)}
                  maxLength={120}
                  autoFocus
                />
                <button type="submit" className="primary-button h-9">{t('common.save')}</button>
                <button type="button" className="secondary-button h-9" onClick={() => setRenaming(false)}>
                  {t('common.cancel')}
                </button>
              </form>
            ) : null}

            {readOnlyMessage ? (
              <p className="mb-4 rounded-xl border border-[var(--border)] bg-[var(--sidebar)] px-4 py-2.5 text-[13px] leading-relaxed text-[var(--ink-secondary)]">
                {readOnlyMessage}
              </p>
            ) : null}

            {isChannelSession && session ? (
              <div className="mb-5 rounded-2xl border border-[var(--brand-border)] bg-[var(--brand-soft)]/55 px-4 py-3.5">
                <label className="flex cursor-pointer items-center gap-2.5 text-[13.5px] font-medium text-[var(--ink)]">
                  <input
                    type="checkbox"
                    className="h-4 w-4 accent-[var(--brand)]"
                    checked={Boolean(session.allow_personal_resources)}
                    disabled={savingPersonalResources}
                    onChange={(event) => void handleTogglePersonalResources(event.target.checked)}
                  />
                  <Shield className="h-4 w-4 shrink-0 text-[var(--brand-ink)]" aria-hidden="true" />
                  <span>
                    {t('chat.personalResourcesToggle', {
                      defaultValue: 'Allow @OvO to access my personal resources in this group',
                    })}
                  </span>
                </label>
                <p className="mb-0 mt-1.5 pl-6.5 text-[12.5px] leading-relaxed text-[var(--ink-secondary)]">
                  {t('chat.personalResourcesHint', {
                    defaultValue: 'When off (default), @OvO only uses devices, workspaces, and MCP tools shared with this channel when you invoke it.',
                  })}
                </p>
              </div>
            ) : null}

            {historyError ? (
              <p className="form-error mb-4" role="alert">{historyError}</p>
            ) : null}
            {visibleNotice ? (
              <p className="form-error mb-4" role="alert">{visibleNotice}</p>
            ) : null}

            {!sessionId && !history?.messages.length ? (
              <div className="mx-auto my-8 max-w-[520px] text-center sm:my-[min(14vh,120px)]">
                <div className="mb-4 flex justify-center">
                  <BrandMark size={44} className="rounded-2xl" />
                </div>
                <span className="inline-block text-[11.5px] font-semibold uppercase tracking-[0.09em] text-[var(--brand-ink)]">
                  {t('draftChat.eyebrow')}
                </span>
                <h1 className="mt-2.5 text-balance text-[24px] font-semibold leading-tight tracking-[-0.03em] text-[var(--ink)] sm:text-[32px]">
                  {t('draftChat.heading')}
                </h1>
                <p className="mx-auto mt-3 max-w-[440px] text-[14.5px] leading-relaxed text-[var(--ink-secondary)]">
                  {t('draftChat.description')}
                </p>
                <div className="mx-auto mt-6 grid max-w-[620px] grid-cols-1 gap-2.5 sm:grid-cols-3">
                  <button
                    type="button"
                    className="secondary-button h-auto rounded-2xl px-3 py-2.5 text-left"
                    data-testid="starter-browser"
                    onClick={() => applyStarter(t('chat.starterBrowserPrompt'))}
                  >
                    <span className="block text-[12.5px] font-semibold text-[var(--ink)]">
                      {t('chat.starterBrowserTitle')}
                    </span>
                    <span className="mt-0.5 block text-[11.5px] leading-snug text-[var(--ink-muted)]">
                      {t('chat.starterBrowserDescription')}
                    </span>
                  </button>
                  <button
                    type="button"
                    className="secondary-button h-auto rounded-2xl px-3 py-2.5 text-left"
                    data-testid="starter-skill"
                    onClick={() => applyStarter(t('chat.starterSkillPrompt'))}
                  >
                    <span className="block text-[12.5px] font-semibold text-[var(--ink)]">
                      {t('chat.starterSkillTitle')}
                    </span>
                    <span className="mt-0.5 block text-[11.5px] leading-snug text-[var(--ink-muted)]">
                      {t('chat.starterSkillDescription')}
                    </span>
                  </button>
                  <button
                    type="button"
                    className="secondary-button h-auto rounded-2xl px-3 py-2.5 text-left"
                    data-testid="starter-device"
                    onClick={() => applyStarter(t('chat.starterDevicePrompt'))}
                  >
                    <span className="block text-[12.5px] font-semibold text-[var(--ink)]">
                      {t('chat.starterDeviceTitle')}
                    </span>
                    <span className="mt-0.5 block text-[11.5px] leading-snug text-[var(--ink-muted)]">
                      {t('chat.starterDeviceDescription')}
                    </span>
                  </button>
                </div>
              </div>
            ) : null}

            {history?.has_more_before ? (
              <p className="mb-5 text-center text-[12.5px] text-[var(--ink-muted)]">
                {t('chat.historyLimit', { defaultValue: 'Showing the 200 most recent saved messages.' })}
              </p>
            ) : null}

            {history ? (
              <Transcript
                messages={history.messages}
                running={history.status === 'running'}
                toolProgress={showingStream ? live?.toolProgress ?? null : null}
                streamingChannel={showingStream ? (live?.text ? 'text' : live?.thinking ? 'thinking' : null) : null}
                humanFallback={humanSenderFallback}
                showChannelIdentity={showChannelIdentity}
              />
            ) : null}

            {renderedLastMessageId ? <span ref={latestMessageMarker} className="block h-px w-full" aria-hidden="true" /> : null}

            {history?.pending_messages.map((message) => (
              <article
                key={message.id}
                className="chat-message chat-message-user chat-message-pending ml-auto mb-6 max-w-[92%] rounded-[20px] bg-[var(--surface-subtle)] px-3.5 py-2.5 text-[var(--ink)] opacity-75 sm:max-w-[78%] sm:px-4.5 sm:py-3"
              >
                <header className="mb-1.5 flex items-center justify-between gap-3 text-[12px] text-[var(--ink-muted)]">
                  <MessageAuthor
                    sender={message.sender}
                    fallback={humanSenderFallback}
                    showChannelIdentity={showChannelIdentity}
                  />
                  <span>
                    {message.disposition === 'queued'
                      ? t('chat.queued', { defaultValue: 'Queued' })
                      : t('chat.pending', { defaultValue: 'Pending' })}
                  </span>
                </header>
                <div className="oo-prose text-[15px] leading-[1.65]">
                  <ContentBlocks blocks={message.content} />
                </div>
                <AttachmentRefs refs={message.attachment_refs} />
                <ChannelContextDetails context={message.channel_context} />
              </article>
            ))}

            {showingStream && (live?.thinking || live?.text) ? (
              <article className="chat-message chat-message-assistant chat-message-live mb-7">
                <header className="mb-2 flex items-center gap-2 text-[12.5px] text-[var(--ink-muted)]">
                  <BrandMark size={20} className="rounded-md" />
                  <strong className="font-semibold text-[var(--ink)]">OvO</strong>
                  <span className="inline-flex items-center gap-1 text-[var(--brand-ink)]">
                    <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />
                    {t(live?.text ? 'chat.generating' : 'chat.thinkingInProgress')}
                  </span>
                </header>
                {live?.thinking ? (
                  <details
                    className="chat-thinking my-2.5 overflow-hidden rounded-xl border border-[var(--brand-border)] bg-[var(--sidebar)]/70 text-[13px] text-[var(--ink-secondary)]"
                    open
                  >
                    <summary className="flex cursor-pointer items-center gap-2 px-3 py-2 font-medium text-[var(--ink-secondary)] select-none">
                      <Brain className="h-3.5 w-3.5 shrink-0 text-[var(--brand-ink)]" aria-hidden="true" />
                      <span>{t('chat.thinking', { defaultValue: 'Thinking' })}</span>
                      <ChevronRight className="oo-chevron ml-auto h-3.5 w-3.5 shrink-0 text-[var(--ink-muted)] transition-transform" aria-hidden="true" />
                    </summary>
                    <p className="m-0 whitespace-pre-wrap border-t border-[var(--border)] px-3.5 py-2.5 text-[13px] leading-relaxed">
                      {live.thinking}
                    </p>
                  </details>
                ) : null}
                {live?.text ? (
                  <div className="oo-prose">
                    <ContentBlocks blocks={[{ type: 'text', text: live.text }]} />
                  </div>
                ) : null}
              </article>
            ) : null}

            {showingStream && live?.toolProgress ? (
              <p className="mb-4 flex items-center gap-2 text-[12.5px] text-[var(--ink-muted)]">
                <Loader2 className="h-3.5 w-3.5 animate-spin text-[var(--brand-ink)]" aria-hidden="true" />
                <span>{live.toolProgress}</span>
              </p>
            ) : null}

            {visibleInteractions.length > 0 ? (
              <div className="mb-5 space-y-3" data-testid="interaction-cards">
                {visibleInteractions.map((interaction) => (
                  <InteractionCard
                    key={interaction.id}
                    sessionId={interaction.session_id}
                    interaction={interaction}
                    onResolved={(interactionId) =>
                      setInteractions((current) =>
                        current.filter((item) => item.id !== interactionId),
                      )
                    }
                  />
                ))}
              </div>
            ) : null}
          </div>
        </div>

        {/* Studio two-tier composer */}
        {writable ? (
          <div className="shrink-0 px-3 pb-[calc(1rem+env(safe-area-inset-bottom,0px))] pt-1 sm:px-5 sm:pb-5">
            <form
              className="relative mx-auto w-full max-w-[740px] rounded-2xl border border-[var(--border-strong)] bg-[var(--surface)] shadow-[var(--shadow-md)] transition-shadow focus-within:border-[var(--brand)] focus-within:shadow-[var(--shadow-lg)]"
              onSubmit={(event) => void handleSubmit(event)}
            >
              {mentionState && (capabilitiesQuery.isPending || filteredCapabilities.length > 0) ? (
                <div
                  role="listbox"
                  aria-label={t('chat.capabilityPickerLabel')}
                  className="absolute bottom-[calc(100%+8px)] left-0 right-0 z-30 max-h-[260px] overflow-y-auto rounded-2xl border border-[var(--border-strong)] bg-[var(--surface)] p-1.5 shadow-[var(--shadow-lg)]"
                >
                  {capabilitiesQuery.isPending && filteredCapabilities.length === 0 ? (
                    <div className="px-3 py-2 text-[12.5px] text-[var(--ink-muted)]">
                      {t('chat.capabilityPickerLoading')}
                    </div>
                  ) : (
                    filteredCapabilities.map((item, idx) => {
                      const active = idx === safeMentionIndex
                      return (
                        <button
                          key={`${item.kind}:${item.handle}`}
                          type="button"
                          role="option"
                          aria-selected={active}
                          onMouseDown={(event) => {
                            event.preventDefault()
                            applyCapabilityMention(item)
                          }}
                          className={cn(
                            'flex w-full items-start gap-2.5 rounded-xl px-3 py-2 text-left transition-colors',
                            active ? 'bg-[var(--brand-soft)] text-[var(--ink)]' : 'hover:bg-[var(--surface-hover)] text-[var(--ink)]',
                          )}
                        >
                          <span className="shrink-0 rounded-md border border-[var(--border)] bg-[var(--sidebar)] px-1.5 py-0.5 font-mono text-[11px] font-medium text-[var(--ink-secondary)]">
                            {t(capabilityKindLabelKey(item.kind))}
                          </span>
                          <span className="min-w-0 flex-1">
                            <span className="flex items-center gap-2">
                              <strong className="truncate font-mono text-[13px] font-semibold">@{item.handle}</strong>
                              {item.tool_count != null ? (
                                <span className="shrink-0 text-[11px] text-[var(--ink-muted)]">
                                  {t('chat.capabilityToolCount', { count: item.tool_count })}
                                </span>
                              ) : null}
                            </span>
                            <span className="block truncate text-[12px] text-[var(--ink-muted)]">{item.description}</span>
                          </span>
                        </button>
                      )
                    })
                  )}
                </div>
              ) : null}
              {attachments.length ? (
                <ul
                  className="m-0 flex flex-wrap gap-2 border-b border-[var(--border)] px-3.5 py-2.5 list-none"
                  aria-label={t('chat.pendingAttachments', { defaultValue: 'Attachments to send' })}
                >
                  {attachments.map((attachment) => (
                    <li
                      key={attachment.id}
                      data-status={attachment.status}
                      className={cn(
                        'inline-flex items-center gap-2 rounded-xl border px-2.5 py-1.5 text-[12.5px]',
                        attachment.status === 'failed'
                          ? 'border-[color-mix(in_srgb,var(--danger),transparent_65%)] bg-[var(--danger-soft)]'
                          : 'border-[var(--border)] bg-[var(--sidebar)]',
                      )}
                    >
                      <span className="min-w-0 leading-tight">
                        <strong className="block max-w-[180px] truncate font-medium text-[var(--ink)]">
                          {attachment.name}
                        </strong>
                        <small className="block text-[11px] text-[var(--ink-muted)]">{attachment.source}</small>
                      </span>
                      <em
                        className={cn(
                          'text-[11.5px] not-italic font-medium',
                          attachment.status === 'failed' ? 'text-[var(--danger)]' : 'text-[var(--ink-muted)]',
                        )}
                      >
                        {attachment.status === 'uploading'
                          ? t('chat.attachmentUploading', { defaultValue: 'Uploading' })
                          : attachment.status === 'ready'
                            ? t('chat.attachmentReady', { defaultValue: 'Ready' })
                            : t('chat.attachmentFailed', { defaultValue: 'Failed' })}
                      </em>
                      <button
                        type="button"
                        className="inline-flex h-5 w-5 items-center justify-center rounded-md text-[var(--ink-muted)] hover:bg-[var(--surface-hover)] hover:text-[var(--danger)] disabled:opacity-45"
                        aria-label={t('chat.remove', { defaultValue: 'Remove' })}
                        onClick={() => updateAttachments((current) => current.filter((item) => item.id !== attachment.id))}
                      >
                        <X className="h-3.5 w-3.5" aria-hidden="true" />
                      </button>
                    </li>
                  ))}
                </ul>
              ) : null}

              <div className="px-4 pt-3 pb-2">
                <textarea
                  ref={composerRef}
                  aria-label={t('draftChat.message')}
                  placeholder={t('draftChat.placeholder')}
                  rows={2}
                  className="block max-h-[220px] min-h-[52px] w-full resize-none rounded-[8px] border-0 bg-transparent text-[16px] leading-relaxed text-[var(--ink)] outline-none placeholder:text-[var(--ink-muted)] disabled:opacity-60 sm:text-[15px]"
                  value={text}
                  onChange={(event) => {
                    const nextValue = event.target.value
                    setText(nextValue)
                    setMentionState(extractActiveMention(nextValue, event.target.selectionStart))
                    setMentionIndex(0)
                  }}
                  onClick={(event) => {
                    setMentionState(extractActiveMention(event.currentTarget.value, event.currentTarget.selectionStart))
                  }}
                  onKeyUp={(event) => {
                    if (['ArrowUp', 'ArrowDown', 'Enter', 'Tab', 'Escape'].includes(event.key)) return
                    setMentionState(extractActiveMention(event.currentTarget.value, event.currentTarget.selectionStart))
                  }}
                  onPaste={handleComposerPaste}
                  onKeyDown={(event) => {
                    if (mentionState && event.key === 'Escape') {
                      event.preventDefault()
                      setMentionState(null)
                      return
                    }
                    if (mentionState && filteredCapabilities.length > 0) {
                      if (event.key === 'ArrowDown') {
                        event.preventDefault()
                        setMentionIndex((safeMentionIndex + 1) % filteredCapabilities.length)
                        return
                      }
                      if (event.key === 'ArrowUp') {
                        event.preventDefault()
                        setMentionIndex((safeMentionIndex - 1 + filteredCapabilities.length) % filteredCapabilities.length)
                        return
                      }
                      if (
                        ((event.key === 'Enter' && !event.shiftKey) || event.key === 'Tab')
                        && !event.nativeEvent.isComposing
                        && event.nativeEvent.keyCode !== 229
                      ) {
                        event.preventDefault()
                        applyCapabilityMention(filteredCapabilities[safeMentionIndex])
                        return
                      }
                    }
                    if (
                      event.key !== 'Enter'
                      || event.shiftKey
                      || event.nativeEvent.isComposing
                      || event.nativeEvent.keyCode === 229
                    ) return
                    event.preventDefault()
                    event.currentTarget.form?.requestSubmit()
                  }}
                />
              </div>

              <div className="composer-actions flex items-center justify-between gap-2 rounded-b-2xl border-t border-[var(--border)]/70 bg-[var(--sidebar)]/45 px-3 py-2">
                <div className="flex flex-wrap items-center gap-1.5">
                  <input
                    ref={fileInput}
                    className="chat-file-input hidden"
                    type="file"
                    multiple
                    aria-label={t('chat.selectAttachments', { defaultValue: 'Choose attachments' })}
                    onChange={(event) => {
                      const selectedFiles = Array.from(event.target.files ?? [])
                      event.target.value = ''
                      void addBrowserFiles(selectedFiles)
                    }}
                  />

                  <div className="relative">
                    <button
                      type="button"
                      className="text-button inline-flex h-8 items-center gap-1.5 rounded-lg px-2.5 text-[13px] font-medium text-[var(--ink-secondary)] hover:bg-[var(--surface-hover)] hover:text-[var(--ink)]"
                      aria-label={t('draftChat.attachment')}
                      aria-expanded={attachmentMenuOpen}
                      disabled={attachments.length >= 10}
                      onClick={() => setAttachmentMenuOpen((current) => !current)}
                    >
                      <Paperclip className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>{t('draftChat.attachment')}</span>
                    </button>

                    {attachmentMenuOpen ? (
                      <div
                        className="absolute bottom-[calc(100%+8px)] left-0 z-20 w-[min(240px,calc(100vw-32px))] rounded-xl border border-[var(--border-strong)] bg-[var(--surface)] p-1.5 shadow-[var(--shadow-lg)]"
                        role="menu"
                      >
                        <button
                          type="button"
                          role="menuitem"
                          className="flex w-full items-center gap-2.5 rounded-lg px-2.5 py-2 text-left text-[13px] font-medium text-[var(--ink)] hover:bg-[var(--surface-subtle)]"
                          onClick={() => {
                            setAttachmentMenuOpen(false)
                            fileInput.current?.click()
                          }}
                        >
                          <Upload className="h-3.5 w-3.5 text-[var(--ink-muted)]" aria-hidden="true" />
                          <span>{t('chat.thisComputer', { defaultValue: 'This computer' })}</span>
                        </button>
                        <button
                          type="button"
                          role="menuitem"
                          className="flex w-full items-center gap-2.5 rounded-lg px-2.5 py-2 text-left text-[13px] font-medium text-[var(--ink)] hover:bg-[var(--surface-subtle)]"
                          onClick={() => {
                            setAttachmentMenuOpen(false)
                            setPickerSource({ kind: 'server' })
                          }}
                        >
                          <Server className="h-3.5 w-3.5 text-[var(--brand-ink)]" aria-hidden="true" />
                          <span>{t('chat.serverWorkspaces', { defaultValue: 'Server Workspaces' })}</span>
                        </button>
                        {(devices.data ?? []).filter((device) => device.online).map((device) => (
                          <button
                            key={device.id}
                            type="button"
                            role="menuitem"
                            className="flex w-full items-center gap-2.5 rounded-lg px-2.5 py-2 text-left text-[13px] font-medium text-[var(--ink)] hover:bg-[var(--surface-subtle)]"
                            onClick={() => {
                              setAttachmentMenuOpen(false)
                              setPickerSource({ kind: 'device', device })
                            }}
                          >
                            <Laptop className="h-3.5 w-3.5 text-[var(--brand-ink)]" aria-hidden="true" />
                            <span className="truncate">{device.name}</span>
                          </button>
                        ))}
                      </div>
                    ) : null}
                  </div>

                  <label className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2.5 text-[12.5px] font-medium text-[var(--ink-secondary)]">
                    <Sparkles className="h-3.5 w-3.5 text-[var(--brand-ink)]" aria-hidden="true" />
                    <span className="hidden sm:inline">{t('chat.reasoningEffort')}</span>
                    <select
                      aria-label={t('chat.reasoningEffort')}
                      className="cursor-pointer bg-transparent text-[12.5px] font-medium text-[var(--ink)] outline-none"
                      value={effort}
                      onChange={(event) => setEffort(event.target.value as Effort | '')}
                    >
                      <option value="" className="bg-[var(--surface)] text-[var(--ink)]">{t('chat.effortDefault')}</option>
                      <option value="off" className="bg-[var(--surface)] text-[var(--ink)]">{t('chat.effortOff')}</option>
                      <option value="low" className="bg-[var(--surface)] text-[var(--ink)]">{t('chat.effortLow')}</option>
                      <option value="medium" className="bg-[var(--surface)] text-[var(--ink)]">{t('chat.effortMedium')}</option>
                      <option value="high" className="bg-[var(--surface)] text-[var(--ink)]">{t('chat.effortHigh')}</option>
                      <option value="xhigh" className="bg-[var(--surface)] text-[var(--ink)]">{t('chat.effortXHigh')}</option>
                      <option value="max" className="bg-[var(--surface)] text-[var(--ink)]">{t('chat.effortMax')}</option>
                    </select>
                  </label>

                  <label
                    className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2.5 text-[12.5px] font-medium text-[var(--ink-secondary)]"
                    title={t('chat.permissionModeHelp')}
                  >
                    <Shield className="h-3.5 w-3.5 text-[var(--brand-ink)]" aria-hidden="true" />
                    <span className="hidden sm:inline">{t('chat.permissionMode')}</span>
                    <select
                      aria-label={t('chat.permissionMode')}
                      className="cursor-pointer bg-transparent text-[12.5px] font-medium text-[var(--ink)] outline-none"
                      value={effectivePermissionMode}
                      data-testid="permission-mode-select"
                      onChange={(event) => {
                        const mode = event.target.value as PermissionMode
                        if (sessionId === undefined) {
                          setNewSessionPermissionMode(mode)
                        } else {
                          setPermissionModeDraft({ sessionId, mode })
                        }
                      }}
                    >
                      <option value="read_only" className="bg-[var(--surface)] text-[var(--ink)]">
                        {t('chat.permissionReadOnly')}
                      </option>
                      <option value="request_review" className="bg-[var(--surface)] text-[var(--ink)]">
                        {t('chat.permissionRequestReview')}
                      </option>
                      <option value="turbo" className="bg-[var(--surface)] text-[var(--ink)]">
                        {t('chat.permissionTurbo')}
                      </option>
                    </select>
                  </label>
                </div>

                <div className="flex shrink-0 items-center gap-1.5">
                  {showInterruptSend ? (
                    <button
                      type="button"
                      className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full border border-[color-mix(in_srgb,var(--warning),transparent_60%)] bg-[var(--warning-soft)] text-[var(--warning)] shadow-[var(--shadow-sm)] transition hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-45"
                      aria-label={t('chat.interruptAndSend', { defaultValue: 'Stop the current turn and send this now' })}
                      title={t('chat.interruptAndSend', { defaultValue: 'Stop the current turn and send this now' })}
                      disabled={cancelling}
                      onClick={() => void handleInterruptSend()}
                    >
                      <Zap className="h-3.5 w-3.5" aria-hidden="true" />
                    </button>
                  ) : null}
                  {showComposerStop ? (
                    <button
                      type="button"
                      className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-[var(--cta)] text-[var(--on-cta)] shadow-[var(--shadow-sm)] transition hover:bg-[var(--cta-hover)] disabled:cursor-not-allowed disabled:opacity-45"
                      aria-label={t('chat.stop', { defaultValue: 'Stop' })}
                      title={t('chat.stop', { defaultValue: 'Stop' })}
                      disabled={cancelling}
                      onClick={() => void handleCancel()}
                    >
                      <Square className="h-3 w-3 fill-current" aria-hidden="true" />
                    </button>
                  ) : null}
                  <button
                    type="submit"
                    className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-[var(--cta)] text-[var(--on-cta)] shadow-[var(--shadow-sm)] transition hover:bg-[var(--cta-hover)] disabled:cursor-not-allowed disabled:opacity-35"
                    aria-label={isAgentWorking
                      ? t('chat.queueFollowup', { defaultValue: 'Queue follow-up' })
                      : t('draftChat.send')}
                    title={isAgentWorking
                      ? t('chat.queueFollowup', { defaultValue: 'Queue follow-up' })
                      : undefined}
                    disabled={submittingHere || !attachmentsSendable || !hasComposerPayload}
                  >
                    <ArrowUp className="h-4 w-4" strokeWidth={2.2} aria-hidden="true" />
                  </button>
                </div>
              </div>
            </form>
          </div>
        ) : null}

        {pickerSource ? (
          <AttachmentPicker
            source={pickerSource}
            onSelect={addExistingAttachment}
            onClose={() => setPickerSource(null)}
          />
        ) : null}

        {sessionId && !session?.parent_session_id ? (
          <DelegateTasksDrawer
            key={sessionId}
            sessionId={sessionId}
            open={tasksOpen}
            activeDelegateCount={activeDelegateCount}
            onClose={() => setTasksOpen(false)}
          />
        ) : null}
      </div>
    </div>
  )
}

function DeviceMenu({ devices }: { devices: Device[] }): ReactNode {
  const { t } = useTranslation()
  const onlineCount = devices.filter((device) => device.online).length
  return (
    <details className="chat-device-menu relative">
      <summary className="inline-flex h-8 cursor-pointer list-none items-center gap-2 rounded-full border border-[var(--border-strong)] bg-[var(--surface)] px-2.5 text-[12.5px] font-medium text-[var(--ink-secondary)] shadow-[var(--shadow-sm)] transition-colors hover:bg-[var(--surface-subtle)] hover:text-[var(--ink)] sm:px-3">
        <span
          aria-hidden="true"
          className={cn(
            'h-2 w-2 rounded-full',
            onlineCount > 0 ? 'bg-[var(--brand)]' : 'bg-[var(--ink-muted)]/50',
          )}
        />
        <span>
          {t('chat.devicesOnline', {
            count: onlineCount,
            defaultValue: '{{count}} devices online',
          })}
        </span>
      </summary>
      <div className="absolute right-0 top-[calc(100%+6px)] z-20 w-[min(240px,calc(100vw-24px))] rounded-xl border border-[var(--border-strong)] bg-[var(--surface)] p-1.5 shadow-[var(--shadow-lg)]">
        {devices.length ? devices.map((device) => (
          <Link
            key={device.id}
            to={`/devices/${encodeURIComponent(device.name)}`}
            className="flex items-center justify-between gap-3 rounded-lg px-2.5 py-2 text-[13px] transition-colors hover:bg-[var(--surface-subtle)]"
          >
            <span className="flex min-w-0 items-center gap-2">
              <span
                aria-hidden="true"
                className={cn(
                  'h-1.5 w-1.5 shrink-0 rounded-full',
                  device.online ? 'bg-[var(--brand)]' : 'bg-[var(--ink-muted)]/45',
                )}
              />
              <span className="truncate font-medium text-[var(--ink)]">{device.name}</span>
            </span>
            <small className="shrink-0 text-[12px] text-[var(--ink-muted)]">
              {device.online ? t('common.online') : t('common.offline')}
            </small>
          </Link>
        )) : (
          <p className="m-0 px-2.5 py-2 text-[12.5px] text-[var(--ink-muted)]">
            {t('chat.noDevices', { defaultValue: 'No devices' })}
          </p>
        )}
      </div>
    </details>
  )
}

function DeleteSessionButton({
  sessionId,
  disabled,
  onDelete,
}: {
  sessionId: string
  disabled: boolean
  onDelete: (sessionId: string) => Promise<void>
}): ReactNode {
  const { t } = useTranslation()
  const [confirm, setConfirm] = useState(false)
  return (
    <button
      type="button"
      className={cn(
        'inline-flex h-8 items-center gap-1.5 rounded-lg border px-2.5 text-[12.5px] font-medium transition-colors disabled:opacity-45',
        confirm
          ? 'border-[color-mix(in_srgb,var(--danger),transparent_60%)] bg-[var(--danger)] text-white'
          : 'border-[var(--border)] bg-[var(--surface)] text-[var(--danger)] hover:bg-[var(--danger-soft)]',
      )}
      disabled={disabled}
      onClick={() => {
        if (!confirm) {
          setConfirm(true)
          return
        }
        setConfirm(false)
        void onDelete(sessionId)
      }}
    >
      <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
      <span className={confirm ? undefined : 'sr-only sm:not-sr-only'}>
        {confirm
          ? t('chat.confirmDelete', { defaultValue: 'Confirm deletion' })
          : t('common.delete')}
      </span>
    </button>
  )
}

function randomUuid(): string {
  return crypto.randomUUID()
}

function automationChannel(value: string | null | undefined): 'cron' | 'heartbeat' | null {
  return value === 'cron' || value === 'heartbeat' ? value : null
}

function externalChannel(
  value: string | null | undefined,
): 'discord' | 'telegram' | 'slack' | 'wecom' | 'wechat' | null {
  return value === 'discord' || value === 'telegram' || value === 'slack' || value === 'wecom' || value === 'wechat'
    ? value
    : null
}

function extractActiveMention(
  value: string,
  caret: number | null,
): { start: number; end: number; query: string } | null {
  const pos = caret ?? value.length
  const prefix = value.slice(0, pos)
  const match = /(?:^|\s)@([a-zA-Z0-9._-]*)$/.exec(prefix)
  if (!match) return null
  const query = match[1] ?? ''
  return { start: pos - query.length - 1, end: pos, query }
}
