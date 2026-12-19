import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  BarChart3,
  BookMarked,
  Clock,
  FolderKanban,
  Hash,
  Laptop,
  Menu,
  MessageSquare,
  MoreHorizontal,
  PanelLeftClose,
  PanelLeftOpen,
  Pencil,
  Plug,
  Radio,
  ShieldCheck,
  Sparkles,
  SquarePen,
  Trash2,
  X,
} from 'lucide-react'
import type { FormEvent, ReactNode } from 'react'
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Link, NavLink, Outlet, useLocation, useNavigate } from 'react-router-dom'
import { useTranslation } from 'react-i18next'

import type { Session } from '../api/types'
import { useAuthenticatedUser } from '../auth/context'
import { EmailVerificationBanner } from '../auth/EmailVerificationBanner'
import { deleteSession, loadSessions, renameSession } from '../chat/chatApi'
import { Brand } from '../ui/BrandMark'
import { cn } from '../ui/cn'

const WORKSPACE_NAV_ITEMS = [
  { to: '/chat', icon: MessageSquare, labelKey: 'nav.chat' },
  { to: '/workspace', icon: FolderKanban, labelKey: 'nav.workspace' },
  { to: '/memory', icon: BookMarked, labelKey: 'nav.memory' },
  { to: '/usage', icon: BarChart3, labelKey: 'nav.usage' },
  { to: '/automations', icon: Sparkles, labelKey: 'nav.automations' },
] as const

const CONNECT_NAV_ITEMS = [
  { to: '/devices', icon: Laptop, labelKey: 'nav.devices' },
  { to: '/connections', icon: Plug, labelKey: 'plugins.title' },
  { to: '/channels', icon: Radio, labelKey: 'nav.channels' },
] as const

export function AppShell(): ReactNode {
  const { i18n, t } = useTranslation()
  const user = useAuthenticatedUser()
  const queryClient = useQueryClient()
  const location = useLocation()
  const navigate = useNavigate()
  const latestPath = useRef(location.pathname)
  const sessions = useQuery({
    queryKey: ['sessions'],
    queryFn: loadSessions,
    staleTime: 15_000,
    // Poll the inbox so unread dots (and the open chat's read-sync) notice
    // external-channel messages without a window-focus round trip.
    refetchInterval: 15_000,
  })
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false)
  const [mobileMenuOpenPath, setMobileMenuOpenPath] = useState<string | null>(null)
  const mobileMenuOpen = mobileMenuOpenPath === location.pathname
  const [openMenuId, setOpenMenuId] = useState<string | null>(null)
  const [editingSessionId, setEditingSessionId] = useState<string | null>(null)
  const [titleDraft, setTitleDraft] = useState('')
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null)
  const [managingSessions, setManagingSessions] = useState(false)
  const [selectedSessionIds, setSelectedSessionIds] = useState<Set<string>>(() => new Set())
  const [confirmBulkDelete, setConfirmBulkDelete] = useState(false)
  const [pendingSessionAction, setPendingSessionAction] = useState<string | null>(null)
  const [sessionActionError, setSessionActionError] = useState<string | null>(null)

  const newSessionLink = useRef<HTMLAnchorElement>(null)
  const manageSessionsButton = useRef<HTMLButtonElement>(null)
  const selectAllButton = useRef<HTMLButtonElement>(null)
  const deleteSelectedButton = useRef<HTMLButtonElement>(null)
  const confirmBulkDeleteButton = useRef<HTMLButtonElement>(null)
  const confirmSingleDeleteButton = useRef<HTMLButtonElement>(null)
  const sessionMenuButtons = useRef(new Map<string, HTMLButtonElement>())
  const focusTarget = useRef<
    | { kind: 'new-session' | 'manage' | 'select-all' | 'bulk-delete' | 'bulk-confirm' | 'single-confirm' }
    | { kind: 'session-menu'; sessionId: string }
    | null
  >(null)

  const activeSessionId = sessionIdFromPath(location.pathname)
  const topLevelSessions = (sessions.data ?? []).filter((session) => !session.parent_session_id)
  const manageableSessions = topLevelSessions.filter((session) => session.can_manage !== false)
  const visibleManageableSessionIds = new Set(manageableSessions.map((session) => session.id))
  const selectedVisibleSessionIds = new Set(
    [...selectedSessionIds].filter((id) => visibleManageableSessionIds.has(id)),
  )
  const initials = user.name.trim().slice(0, 2).toUpperCase() || user.email.slice(0, 2).toUpperCase()

  useLayoutEffect(() => {
    latestPath.current = location.pathname
  }, [location.pathname])

  useEffect(() => {
    if (!mobileMenuOpen) return
    const handleKeyDown = (event: KeyboardEvent): void => {
      if (event.key === 'Escape') setMobileMenuOpenPath(null)
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [mobileMenuOpen])

  useLayoutEffect(() => {
    const target = focusTarget.current
    if (!target) return
    let element: HTMLElement | undefined | null
    if (target.kind === 'new-session') element = newSessionLink.current
    else if (target.kind === 'manage') element = manageSessionsButton.current
    else if (target.kind === 'select-all') element = selectAllButton.current
    else if (target.kind === 'bulk-delete') element = deleteSelectedButton.current
    else if (target.kind === 'bulk-confirm') element = confirmBulkDeleteButton.current
    else if (target.kind === 'single-confirm') element = confirmSingleDeleteButton.current
    else if ('sessionId' in target) element = sessionMenuButtons.current.get(target.sessionId)
    element?.focus()
    focusTarget.current = null
  }, [confirmBulkDelete, confirmDeleteId, editingSessionId, managingSessions])

  const updateCachedSession = (updated: Session): void => {
    queryClient.setQueryData<Session[]>(['sessions'], (current) => (
      current?.map((session) => session.id === updated.id ? updated : session)
    ))
  }

  const removeCachedSession = (sessionId: string): void => {
    queryClient.setQueryData<Session[]>(['sessions'], (current) => (
      current?.filter((session) => session.id !== sessionId)
    ))
  }

  const startRename = (session: Session): void => {
    setOpenMenuId(null)
    setConfirmDeleteId(null)
    setEditingSessionId(session.id)
    setTitleDraft(session.title)
    setSessionActionError(null)
  }

  const submitRename = async (event: FormEvent<HTMLFormElement>): Promise<void> => {
    event.preventDefault()
    const targetSessionId = editingSessionId
    const nextTitle = titleDraft.trim()
    if (!targetSessionId || !nextTitle || pendingSessionAction) return
    setPendingSessionAction(targetSessionId)
    setSessionActionError(null)
    try {
      const updated = await renameSession(targetSessionId, nextTitle)
      updateCachedSession(updated)
      focusTarget.current = { kind: 'session-menu', sessionId: targetSessionId }
      setEditingSessionId((current) => current === targetSessionId ? null : current)
      void queryClient.invalidateQueries({ queryKey: ['sessions'] })
    } catch (error) {
      setSessionActionError(errorMessage(error, t('chat.renameFailed')))
    } finally {
      setPendingSessionAction((current) => current === targetSessionId ? null : current)
    }
  }

  const confirmSingleDelete = async (sessionId: string): Promise<void> => {
    if (pendingSessionAction) return
    setPendingSessionAction(sessionId)
    setSessionActionError(null)
    try {
      await deleteSession(sessionId)
      focusTarget.current = { kind: 'new-session' }
      removeCachedSession(sessionId)
      setConfirmDeleteId((current) => current === sessionId ? null : current)
      if (sessionIdFromPath(latestPath.current) === sessionId) navigate('/chat', { replace: true })
      void queryClient.invalidateQueries({ queryKey: ['sessions'] })
    } catch (error) {
      const refreshed = await sessions.refetch()
      if (!refreshed.data?.some((session) => session.id === sessionId)) {
        focusTarget.current = { kind: 'new-session' }
        setConfirmDeleteId((current) => current === sessionId ? null : current)
        setSessionActionError(null)
        if (sessionIdFromPath(latestPath.current) === sessionId) navigate('/chat', { replace: true })
      } else {
        setSessionActionError(errorMessage(error, t('chat.deleteFailed')))
      }
    } finally {
      setPendingSessionAction((current) => current === sessionId ? null : current)
    }
  }

  const toggleSelectedSession = (sessionId: string): void => {
    setSelectedSessionIds((current) => {
      const next = new Set(current)
      if (next.has(sessionId)) next.delete(sessionId)
      else next.add(sessionId)
      return next
    })
    setConfirmBulkDelete(false)
  }

  const leaveSessionManagement = (): void => {
    focusTarget.current = { kind: 'manage' }
    setManagingSessions(false)
    setSelectedSessionIds(new Set())
    setConfirmBulkDelete(false)
  }

  const deleteSelectedSessions = async (): Promise<void> => {
    const selectedIds = [...selectedVisibleSessionIds]
    if (!selectedIds.length || pendingSessionAction) return
    setPendingSessionAction('bulk')
    setSessionActionError(null)
    const requestFailures = new Map<string, string>()
    const confirmedDeleted = new Set<string>()
    try {
      for (const sessionId of selectedIds) {
        try {
          await deleteSession(sessionId)
          confirmedDeleted.add(sessionId)
          removeCachedSession(sessionId)
        } catch (error) {
          requestFailures.set(sessionId, errorMessage(error, t('chat.deleteFailed')))
        }
      }
      const refreshed = await sessions.refetch()
      const remainingIds = new Set((refreshed.data ?? sessions.data ?? []).map((session) => session.id))
      for (const sessionId of confirmedDeleted) remainingIds.delete(sessionId)
      const failed = new Set(selectedIds.filter((sessionId) => (
        !confirmedDeleted.has(sessionId) && remainingIds.has(sessionId)
      )))
      const currentActiveId = sessionIdFromPath(latestPath.current)
      if (currentActiveId && !remainingIds.has(currentActiveId)) navigate('/chat', { replace: true })
      focusTarget.current = { kind: failed.size ? 'bulk-delete' : 'new-session' }
      setConfirmBulkDelete(false)
      setSelectedSessionIds(failed)
      setManagingSessions(failed.size > 0)
      if (failed.size) {
        const firstFailure = requestFailures.get([...failed][0])
        const summary = t('nav.bulkDeleteFailed', { count: failed.size })
        setSessionActionError(firstFailure ? `${summary} ${firstFailure}` : summary)
      }
    } finally {
      setPendingSessionAction(null)
    }
  }

  const renderNavItem = (item: { to: string; icon: typeof MessageSquare; labelKey: string }) => {
    const Icon = item.icon
    return (
      <NavLink
        key={item.to}
        to={item.to}
        onClick={() => setMobileMenuOpenPath(null)}
        className={({ isActive }) => cn(
          'flex h-8 items-center gap-2.5 rounded-lg px-2.5 text-[13.5px] font-medium transition-colors',
          isActive
            ? 'bg-[var(--surface)] text-[var(--ink)] shadow-[var(--shadow-sm)] ring-1 ring-[var(--border)]'
            : 'text-[var(--ink-secondary)] hover:bg-[var(--surface-hover)] hover:text-[var(--ink)]',
        )}
      >
        {({ isActive }) => (
          <>
            <Icon
              className={cn(
                'h-4 w-4 shrink-0',
                isActive ? 'text-[var(--brand-ink)]' : 'text-[var(--ink-muted)]',
              )}
              strokeWidth={1.7}
              aria-hidden="true"
            />
            <span className="truncate">{t(item.labelKey)}</span>
          </>
        )}
      </NavLink>
    )
  }

  return (
    <main className="relative flex h-dvh w-full overflow-hidden bg-[var(--canvas)] text-[var(--ink)]">
      {sidebarCollapsed ? (
        <button
          type="button"
          onClick={() => setSidebarCollapsed(false)}
          aria-label="Expand sidebar"
          title="Expand sidebar"
          className="fixed left-3 top-3 z-30 hidden h-8 w-8 items-center justify-center rounded-lg border border-[var(--border-strong)] bg-[var(--surface)] text-[var(--ink-secondary)] shadow-[var(--shadow-sm)] transition-colors hover:bg-[var(--surface-subtle)] hover:text-[var(--ink)] lg:inline-flex"
        >
          <PanelLeftOpen className="h-4 w-4" strokeWidth={1.7} aria-hidden="true" />
        </button>
      ) : null}

      {mobileMenuOpen ? (
        <div
          className="fixed inset-0 z-40 bg-black/40 backdrop-blur-[1px] lg:hidden"
          aria-hidden="true"
          onClick={() => setMobileMenuOpenPath(null)}
        />
      ) : null}

      <aside
        id="oo-app-sidebar"
        className={cn(
          'fixed inset-y-0 left-0 z-50 flex h-full w-[min(296px,86vw)] shrink-0 flex-col border-r border-[var(--border)] bg-[var(--sidebar)] shadow-[var(--shadow-lg)] transition-[transform,visibility] duration-200 ease-out lg:static lg:z-auto lg:translate-x-0 lg:visible lg:pointer-events-auto lg:shadow-none lg:transition-[width,opacity]',
          mobileMenuOpen ? 'translate-x-0 visible' : '-translate-x-full invisible pointer-events-none',
          sidebarCollapsed ? 'lg:w-0 lg:overflow-hidden lg:border-r-0 lg:opacity-0' : 'lg:w-[264px]',
        )}
      >
        {/* Brand header & collapse */}
        <div className="flex items-center justify-between gap-2 px-3.5 pb-2.5 pt-[calc(0.875rem+env(safe-area-inset-top,0px))] lg:pt-3.5">
          <Link
            to="/chat"
            onClick={() => setMobileMenuOpenPath(null)}
            className="min-w-0 rounded-lg p-0.5 focus-visible:outline-none"
          >
            <Brand compact showCaption={false} />
          </Link>
          <div className="flex shrink-0 items-center gap-1">
            <button
              type="button"
              onClick={() => setMobileMenuOpenPath(null)}
              aria-label={t('nav.closeMenu')}
              title={t('nav.closeMenu')}
              className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-[var(--ink-muted)] transition-colors hover:bg-[var(--surface-hover)] hover:text-[var(--ink)] lg:hidden"
            >
              <X className="h-4 w-4" strokeWidth={1.8} aria-hidden="true" />
            </button>
            <button
              type="button"
              onClick={() => setSidebarCollapsed(true)}
              aria-label="Collapse sidebar"
              title="Collapse sidebar"
              className="hidden h-7 w-7 shrink-0 items-center justify-center rounded-lg text-[var(--ink-muted)] transition-colors hover:bg-[var(--surface-hover)] hover:text-[var(--ink)] lg:inline-flex"
            >
              <PanelLeftClose className="h-4 w-4" strokeWidth={1.7} aria-hidden="true" />
            </button>
          </div>
        </div>

        {/* New Chat primary affordance */}
        <div className="px-3 pb-2.5">
          <Link
            ref={newSessionLink}
            to="/chat"
            onClick={() => setMobileMenuOpenPath(null)}
            className="flex h-9 w-full items-center gap-2 rounded-xl border border-[var(--border-strong)] bg-[var(--surface)] px-3 text-[13.5px] font-medium text-[var(--ink)] shadow-[var(--shadow-sm)] transition-colors hover:bg-[var(--surface-subtle)]"
          >
            <SquarePen className="h-4 w-4 shrink-0 text-[var(--brand-ink)]" strokeWidth={1.8} aria-hidden="true" />
            <span className="truncate">{t('nav.newChat')}</span>
          </Link>
        </div>

        {/* Grouped compact primary navigation */}
        <nav className="space-y-2.5 px-2.5 pb-3" aria-label={t('nav.mainLabel')}>
          <div className="space-y-0.5">
            {WORKSPACE_NAV_ITEMS.map(renderNavItem)}
          </div>
          <div className="space-y-0.5 border-t border-[var(--border)] pt-2.5">
            {CONNECT_NAV_ITEMS.map(renderNavItem)}
            {user.is_admin ? (
              renderNavItem({ to: '/admin/settings', icon: ShieldCheck, labelKey: 'nav.admin' })
            ) : null}
          </div>
        </nav>

        {/* Conversations header */}
        <div className="flex items-center justify-between border-t border-[var(--border)] px-4 pb-1.5 pt-3">
          <span className="text-[11.5px] font-semibold tracking-[0.04em] text-[var(--ink-muted)] uppercase">
            {t('nav.recentChats')}
          </span>
          {Boolean(manageableSessions.length) && !managingSessions ? (
            <button
              ref={manageSessionsButton}
              type="button"
              className="rounded px-1.5 py-0.5 text-[12px] font-medium text-[var(--ink-muted)] transition-colors hover:bg-[var(--surface-hover)] hover:text-[var(--ink)]"
              onClick={() => {
                focusTarget.current = { kind: 'select-all' }
                setManagingSessions(true)
                setOpenMenuId(null)
                setEditingSessionId(null)
                setConfirmDeleteId(null)
                setSessionActionError(null)
              }}
            >
              {t('nav.manageChats')}
            </button>
          ) : null}
        </div>

        {/* Bulk delete toolbar */}
        {managingSessions ? (
          <div className="mx-3 mb-2 flex flex-wrap gap-1.5 rounded-xl border border-[var(--border)] bg-[var(--surface)] p-2 shadow-[var(--shadow-sm)]">
            {confirmBulkDelete ? (
              <>
                <button
                  ref={confirmBulkDeleteButton}
                  type="button"
                  className="rounded-lg bg-[var(--danger-soft)] px-2.5 py-1 text-[12px] font-medium text-[var(--danger)] transition-colors hover:opacity-90 disabled:opacity-45"
                  disabled={pendingSessionAction !== null}
                  onClick={() => void deleteSelectedSessions()}
                >
                  {t('nav.confirmBulkDelete', { count: selectedVisibleSessionIds.size })}
                </button>
                <button
                  type="button"
                  className="rounded-lg border border-[var(--border)] px-2.5 py-1 text-[12px] font-medium text-[var(--ink-secondary)] hover:bg-[var(--surface-subtle)] disabled:opacity-45"
                  disabled={pendingSessionAction !== null}
                  onClick={() => {
                    focusTarget.current = { kind: 'bulk-delete' }
                    setConfirmBulkDelete(false)
                  }}
                >
                  {t('common.cancel')}
                </button>
              </>
            ) : (
              <>
                <button
                  ref={selectAllButton}
                  type="button"
                  className="rounded-lg border border-[var(--border)] px-2 py-1 text-[12px] font-medium text-[var(--ink-secondary)] hover:bg-[var(--surface-subtle)] disabled:opacity-45"
                  disabled={pendingSessionAction !== null}
                  onClick={() => setSelectedSessionIds(selectedVisibleSessionIds.size === manageableSessions.length
                    ? new Set()
                    : new Set(manageableSessions.map((session) => session.id)))}
                >
                  {selectedVisibleSessionIds.size === manageableSessions.length ? t('nav.clearSelection') : t('nav.selectAll')}
                </button>
                <button
                  ref={deleteSelectedButton}
                  type="button"
                  className="rounded-lg bg-[var(--danger-soft)] px-2 py-1 text-[12px] font-medium text-[var(--danger)] hover:opacity-90 disabled:opacity-45"
                  disabled={!selectedVisibleSessionIds.size || pendingSessionAction !== null}
                  onClick={() => {
                    focusTarget.current = { kind: 'bulk-confirm' }
                    setConfirmBulkDelete(true)
                  }}
                >
                  {t('nav.deleteSelected', { count: selectedVisibleSessionIds.size })}
                </button>
                <button
                  type="button"
                  className="rounded-lg border border-[var(--border)] px-2 py-1 text-[12px] font-medium text-[var(--ink-secondary)] hover:bg-[var(--surface-subtle)] disabled:opacity-45"
                  disabled={pendingSessionAction !== null}
                  onClick={leaveSessionManagement}
                >
                  {t('common.cancel')}
                </button>
              </>
            )}
          </div>
        ) : null}

        {sessionActionError ? (
          <p className="mx-3 mb-2 rounded-lg bg-[var(--danger-soft)] px-2.5 py-1.5 text-[12px] text-[var(--danger)]" role="alert">
            {sessionActionError}
          </p>
        ) : null}

        {/* Conversations scroll list */}
        <div className="flex-1 space-y-0.5 overflow-y-auto px-2.5 pb-3">
          {topLevelSessions.length ? (
            topLevelSessions.map((session) => managingSessions ? (
              <label
                className="flex cursor-pointer items-center gap-2.5 rounded-lg px-2.5 py-2 transition-colors hover:bg-[var(--surface-hover)]"
                key={session.id}
              >
                <input
                  type="checkbox"
                  className="h-3.5 w-3.5 shrink-0 accent-[var(--brand)]"
                  aria-label={t('nav.selectChat', { title: session.title })}
                  checked={selectedSessionIds.has(session.id)}
                  disabled={pendingSessionAction !== null || session.can_manage === false}
                  onChange={() => toggleSelectedSession(session.id)}
                />
                <SessionCopy session={session} language={i18n.language} t={t} />
              </label>
            ) : editingSessionId === session.id ? (
              <form
                className="space-y-2 rounded-xl border border-[var(--border-strong)] bg-[var(--surface)] p-2.5 shadow-[var(--shadow-sm)]"
                key={session.id}
                onSubmit={(event) => void submitRename(event)}
              >
                <input
                  aria-label={t('chat.sessionTitle')}
                  className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--field)] px-2.5 py-1.5 text-[13px] text-[var(--ink)] outline-none focus:border-[var(--brand)]"
                  value={titleDraft}
                  maxLength={120}
                  disabled={pendingSessionAction !== null}
                  autoFocus
                  onChange={(event) => setTitleDraft(event.target.value)}
                />
                <div className="flex gap-1.5">
                  <button
                    type="submit"
                    className="rounded-lg bg-[var(--cta)] px-2.5 py-1 text-[12px] font-medium text-[var(--on-cta)] disabled:opacity-45"
                    disabled={!titleDraft.trim() || pendingSessionAction !== null}
                  >
                    {t('common.save')}
                  </button>
                  <button
                    type="button"
                    className="rounded-lg border border-[var(--border)] px-2.5 py-1 text-[12px] font-medium text-[var(--ink-secondary)] hover:bg-[var(--surface-subtle)]"
                    disabled={pendingSessionAction !== null}
                    onClick={() => {
                      focusTarget.current = { kind: 'session-menu', sessionId: session.id }
                      setEditingSessionId(null)
                    }}
                  >
                    {t('common.cancel')}
                  </button>
                </div>
              </form>
            ) : confirmDeleteId === session.id ? (
              <div
                className="space-y-2 rounded-xl border border-[color-mix(in_srgb,var(--danger),transparent_70%)] bg-[var(--danger-soft)] p-2.5"
                key={session.id}
              >
                <strong className="block truncate text-[12.5px] font-medium text-[var(--ink)]">
                  {session.title}
                </strong>
                <div className="flex gap-1.5">
                  <button
                    ref={confirmSingleDeleteButton}
                    type="button"
                    className="rounded-lg bg-[var(--danger)] px-2.5 py-1 text-[12px] font-medium text-white disabled:opacity-45"
                    disabled={pendingSessionAction !== null}
                    onClick={() => void confirmSingleDelete(session.id)}
                  >
                    {t('chat.confirmDelete')}
                  </button>
                  <button
                    type="button"
                    className="rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2.5 py-1 text-[12px] font-medium text-[var(--ink-secondary)]"
                    disabled={pendingSessionAction !== null}
                    onClick={() => {
                      focusTarget.current = { kind: 'session-menu', sessionId: session.id }
                      setConfirmDeleteId(null)
                    }}
                  >
                    {t('common.cancel')}
                  </button>
                </div>
              </div>
            ) : (
              <div
                className={cn(
                  'group relative flex items-center rounded-lg transition-colors',
                  activeSessionId === session.id
                    ? 'bg-[var(--surface)] shadow-[var(--shadow-sm)] ring-1 ring-[var(--border)]'
                    : 'hover:bg-[var(--surface-hover)]',
                )}
                key={session.id}
              >
                <Link
                  className="flex min-w-0 flex-1 items-center justify-between gap-2 px-2.5 py-2"
                  to={`/chat/${session.id}`}
                  onClick={() => {
                    setOpenMenuId(null)
                    setMobileMenuOpenPath(null)
                  }}
                >
                  <SessionCopy session={session} language={i18n.language} t={t} active={activeSessionId === session.id} />
                  {session.unread ? (
                    <span
                      className="h-2 w-2 shrink-0 rounded-full bg-[var(--brand)]"
                      aria-label={t('nav.unread')}
                    />
                  ) : null}
                </Link>
                {session.can_manage !== false ? (
                  <>
                    <button
                      ref={(element) => {
                        if (element) sessionMenuButtons.current.set(session.id, element)
                        else sessionMenuButtons.current.delete(session.id)
                      }}
                      type="button"
                      className={cn(
                        'mr-1 inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-[var(--ink-muted)] transition-opacity hover:bg-[var(--surface-subtle)] hover:text-[var(--ink)]',
                        openMenuId === session.id ? 'opacity-100' : 'opacity-70 sm:opacity-0 sm:group-hover:opacity-100 focus-visible:opacity-100',
                      )}
                      aria-label={t('nav.sessionActions', { title: session.title })}
                      aria-expanded={openMenuId === session.id}
                      onClick={() => setOpenMenuId((current) => current === session.id ? null : session.id)}
                    >
                      <MoreHorizontal className="h-4 w-4" aria-hidden="true" />
                    </button>
                    {openMenuId === session.id ? (
                      <div className="absolute right-1.5 top-9 z-20 min-w-[132px] rounded-xl border border-[var(--border-strong)] bg-[var(--surface)] p-1 shadow-[var(--shadow-md)]">
                        <button
                          type="button"
                          className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-[13px] font-medium text-[var(--ink)] hover:bg-[var(--surface-subtle)]"
                          onClick={() => startRename(session)}
                        >
                          <Pencil className="h-3.5 w-3.5 text-[var(--ink-muted)]" aria-hidden="true" />
                          {t('chat.rename')}
                        </button>
                        <button
                          type="button"
                          className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-[13px] font-medium text-[var(--danger)] hover:bg-[var(--danger-soft)]"
                          onClick={() => {
                            focusTarget.current = { kind: 'single-confirm' }
                            setOpenMenuId(null)
                            setEditingSessionId(null)
                            setConfirmDeleteId(session.id)
                            setSessionActionError(null)
                          }}
                        >
                          <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                          {t('common.delete')}
                        </button>
                      </div>
                    ) : null}
                  </>
                ) : null}
              </div>
            ))
          ) : (
            <p className="px-3 py-4 text-[12.5px] text-[var(--ink-muted)]">
              {sessions.isPending ? t('nav.loadingChats') : t('nav.noChats')}
            </p>
          )}
        </div>

        {/* Footer profile */}
        <footer className="border-t border-[var(--border)] px-3 pb-[calc(0.625rem+env(safe-area-inset-bottom,0px))] pt-2.5">
          <Link
            className="flex min-w-0 w-full items-center gap-2.5 rounded-xl px-2 py-1.5 transition-colors hover:bg-[var(--surface-hover)]"
            to="/account"
            onClick={() => setMobileMenuOpenPath(null)}
            aria-label={t('account.title')}
            title={t('account.title')}
          >
            <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-[var(--brand-soft)] text-[12px] font-semibold text-[var(--brand-ink)] ring-1 ring-[var(--brand-border)]">
              {initials}
            </span>
            <span className="min-w-0 leading-tight">
              <strong className="block truncate text-[13px] font-medium text-[var(--ink)]">
                {user.name}
              </strong>
              <small className="block truncate text-[11.5px] text-[var(--ink-muted)]">
                {user.is_admin ? t('nav.administrator') : t('nav.member')}
              </small>
            </span>
          </Link>
        </footer>
      </aside>

      <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
        <header className="flex min-h-13 shrink-0 items-center justify-between gap-2 border-b border-[var(--border)] bg-[var(--sidebar)]/95 px-3 pt-[env(safe-area-inset-top,0px)] backdrop-blur-sm lg:hidden">
          <button
            type="button"
            onClick={() => setMobileMenuOpenPath(location.pathname)}
            aria-label={t('nav.openMenu')}
            aria-expanded={mobileMenuOpen}
            aria-controls="oo-app-sidebar"
            className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-xl text-[var(--ink-secondary)] transition-colors hover:bg-[var(--surface-hover)] hover:text-[var(--ink)]"
          >
            <Menu className="h-5 w-5" strokeWidth={1.8} aria-hidden="true" />
          </button>
          <Link
            to="/chat"
            onClick={() => setMobileMenuOpenPath(null)}
            className="min-w-0 rounded-lg px-1 py-0.5 focus-visible:outline-none"
          >
            <Brand compact showCaption={false} />
          </Link>
          <button
            type="button"
            onClick={() => {
              setMobileMenuOpenPath(null)
              navigate('/chat')
            }}
            aria-label={t('nav.startNewChat')}
            title={t('nav.startNewChat')}
            className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-xl border border-[var(--border-strong)] bg-[var(--surface)] text-[var(--brand-ink)] shadow-[var(--shadow-sm)] transition-colors hover:bg-[var(--surface-subtle)]"
          >
            <SquarePen className="h-4 w-4" strokeWidth={1.8} aria-hidden="true" />
          </button>
        </header>

        <section className="workspace flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-[var(--canvas)]">
          <EmailVerificationBanner />
          <Outlet />
        </section>
      </div>
    </main>
  )
}

function SessionCopy({
  session,
  language,
  t,
  active = false,
}: {
  session: Session
  language: string
  t: (key: string, options?: Record<string, unknown>) => string
  active?: boolean
}): ReactNode {
  const SourceIcon = session.scope === 'channel'
    ? Hash
    : session.channel === 'cron' || session.channel === 'heartbeat'
      ? Clock
      : null

  return (
    <span className="min-w-0 flex-1">
      <span className="flex min-w-0 items-center gap-1.5">
        {SourceIcon ? (
          <SourceIcon className="h-3.5 w-3.5 shrink-0 text-[var(--brand-ink)]" aria-hidden="true" />
        ) : null}
        <strong
          className={cn(
            'min-w-0 flex-1 truncate text-[13px] leading-snug',
            active ? 'font-semibold text-[var(--ink)]' : 'font-medium text-[var(--ink)]',
          )}
        >
          {session.title}
        </strong>
      </span>
      <span className="mt-1 flex flex-wrap items-center gap-1.5">
        {session.scope === 'channel' ? (
          <small className="session-source-badge shrink-0 rounded-md bg-[var(--brand-soft)] px-1.5 py-0.5 text-[10.5px] font-medium leading-none text-[var(--brand-ink)]">
            {t('nav.sharedChannelBadge')}
          </small>
        ) : null}
        {sessionChannelLabel(session.channel, t)}
        <small className="truncate text-[11.5px] text-[var(--ink-muted)]">
          {formatSessionTime(session.last_inbound_at, language, t)}
        </small>
      </span>
    </span>
  )
}

function sessionChannelLabel(
  channel: string,
  t: (key: string, options?: Record<string, unknown>) => string,
): ReactNode {
  if (channel === 'cron' || channel === 'heartbeat') {
    return (
      <small className="session-source-badge shrink-0 rounded-md bg-[var(--surface-subtle)] px-1.5 py-0.5 text-[10.5px] font-medium text-[var(--ink-secondary)]">
        {t(`automations.${channel}`)}
      </small>
    )
  }
  if (channel === 'discord' || channel === 'telegram' || channel === 'slack' || channel === 'wecom' || channel === 'wechat') {
    return (
      <small className="session-source-badge shrink-0 rounded-md bg-[var(--brand-soft)] px-1.5 py-0.5 text-[10.5px] font-medium text-[var(--brand-ink)]">
        {t(`channels.platform.${channel}`)}
      </small>
    )
  }
  return null
}

function sessionIdFromPath(pathname: string): string | null {
  const match = /^\/chat\/([^/]+)$/.exec(pathname)
  return match ? decodeURIComponent(match[1]) : null
}

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback
}

function formatSessionTime(value: string | null, language: string, t: (key: string, options?: Record<string, unknown>) => string): string {
  if (!value) return t('nav.neverAsked')
  const elapsed = Date.now() - new Date(value).getTime()
  if (elapsed < 60_000) return t('nav.askedRecently')
  if (elapsed < 3_600_000) return t('nav.askedMinutes', { count: Math.max(1, Math.floor(elapsed / 60_000)) })
  if (elapsed < 86_400_000) return t('nav.askedHours', { count: Math.floor(elapsed / 3_600_000) })
  const date = new Intl.DateTimeFormat(language, { month: 'short', day: 'numeric' }).format(new Date(value))
  return t('nav.askedDate', { date })
}
