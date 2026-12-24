/**
 * Application shell: ONE sidebar across all pages.
 *
 * - Fixed-height brand header (`h-14`, `px-3`) doubles as the OvO main-thread
 *   entry point and keeps the brand mark anchored at (12px, 12px) in both the
 *   collapsed (`w-14`) and expanded (`w-60`) states.
 * - Zero-jump navigation geometry: group headers always occupy `h-7` (label
 *   when expanded, hairline when collapsed) and every nav link keeps the same
 *   `h-9 px-3` box so collapsing never shifts icons or vertical rhythm.
 * - The desktop collapse toggle lives in the topbar, right before the page
 *   title; below `md` the sidebar becomes a drawer opened by the hamburger.
 * - Collapsible Side quests and Channel messages sections (default collapsed,
 *   hidden when the sidebar is collapsed) surface conversation history with
 *   the same testids/delete behavior as the old ChatPage column.
 */

import { useCallback, useEffect, useMemo, useState, type ComponentType, type ReactNode } from "react";
import { NavLink, useLocation, useNavigate } from "react-router-dom";

import { api, AUTOMATIONS_UNREAD_EVENT } from "../lib/api";
import {
  COBROWSER_CONTEXT_EVENT,
  COBROWSER_PENDING_CONTEXT_KEY,
} from "../lib/cobrowserContext";
import { useDesktop } from "../lib/desktop";
import { useDesktopAutoPair } from "../lib/desktopAutoPair";
import { useI18n } from "../lib/i18n";
import { useAuth } from "../state/auth";
import { useChatCore } from "../state/chat";
import { useTeams } from "../state/teams";
import { CoBrowserControls } from "./CoBrowserControls";
import { CoBrowserDock } from "./CoBrowserDock";
import { DeviceStatus } from "./DeviceStatus";
import {
  IconAutomations,
  IconCheck,
  IconChevronRight,
  IconClose,
  IconDevices,
  IconMcp,
  IconMemory,
  IconMenu,
  IconOrganizations,
  IconTrash,
  IconUsage,
  IconWarning,
  IconWorkspace,
} from "./Icons";

const SIDEBAR_COLLAPSED_KEY = "ovo-sidebar-collapsed";

type NavIconComponent = ComponentType<{ size?: number; className?: string }>;

interface NavItem {
  to: string;
  labelKey: string;
  end?: boolean;
  icon: NavIconComponent;
  unreadDot?: boolean;
}

const NAV_PRIMARY: NavItem[] = [
  { to: "/devices", labelKey: "nav.devices", icon: IconDevices },
  { to: "/workspace", labelKey: "nav.workspace", icon: IconWorkspace },
  { to: "/memory", labelKey: "nav.memory", icon: IconMemory },
  { to: "/automations", labelKey: "nav.automations", icon: IconAutomations, unreadDot: true },
];

const NAV_PLATFORM: NavItem[] = [
  { to: "/mcp", labelKey: "nav.mcp", icon: IconMcp },
  { to: "/organizations", labelKey: "nav.organizations", icon: IconOrganizations },
  { to: "/observability", labelKey: "nav.observability", icon: IconUsage },
];

function navLinkClass(isActive: boolean): string {
  return [
    "flex h-9 items-center gap-2.5 rounded-lg px-3 text-[13px] font-medium no-underline transition-colors",
    isActive
      ? "text-[var(--ink-primary)]"
      : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]",
  ].join(" ");
}

function SidebarGroupHeader({ label, compact }: { label: string; compact: boolean }) {
  if (compact) {
    return (
      <div className="flex h-7 shrink-0 items-center" data-testid="sidebar-group-header">
        <hr
          className="mx-auto w-5 border-0 border-t"
          style={{ borderColor: "var(--border)" }}
          aria-hidden="true"
        />
      </div>
    );
  }
  return (
    <div
      className="flex h-7 shrink-0 items-center px-3 text-[10.5px] font-semibold"
      data-testid="sidebar-group-header"
      style={{ color: "var(--ink-muted)" }}
    >
      {label}
    </div>
  );
}

function NavIconBox({ children }: { children: ReactNode }) {
  return (
    <span className="relative inline-flex h-4 w-4 shrink-0 items-center justify-center">
      {children}
    </span>
  );
}

/** Clean page title derived from the current route (topbar left side). */
function pageTitle(pathname: string, t: (key: string) => string): string {
  const map: Record<string, string> = {
    "/chat": t("nav.chat"),
    "/devices": t("nav.devices"),
    "/workspace": t("nav.workspace"),
    "/memory": t("nav.memory"),
    "/mcp": t("nav.mcp"),
    "/organizations": t("nav.organizations"),
    "/automations": t("nav.automations"),
    "/observability": t("nav.observability"),
    "/settings": t("nav.personalSettings"),
  };
  return map[pathname] ?? t("app.name");
}

function channelTag(channelKind: string): string {
  const lower = channelKind.toLowerCase();
  if (lower.includes("wechat")) return "WX";
  if (lower.includes("discord")) return "DC";
  if (lower.includes("telegram")) return "TG";
  if (lower.includes("slack")) return "SL";
  return channelKind.slice(0, 2).toUpperCase();
}

function ConversationRow({
  id,
  testIdPrefix,
  title,
  subtitle,
  unread,
  channelKind,
  active,
  deletable,
  confirmingDelete,
  deleteLabel,
  confirmDeleteLabel,
  cancelLabel,
  onClick,
  onRequestDelete,
  onConfirmDelete,
  onCancelDelete,
}: {
  id: string;
  testIdPrefix: "conversation" | "session";
  title: string;
  subtitle?: string;
  unread: number;
  channelKind?: string | null;
  active: boolean;
  deletable: boolean;
  confirmingDelete: boolean;
  deleteLabel: string;
  confirmDeleteLabel: string;
  cancelLabel: string;
  onClick: () => void;
  onRequestDelete: () => void;
  onConfirmDelete: () => void;
  onCancelDelete: () => void;
}) {
  return (
    <div
      className="group/row flex w-full items-center gap-1 rounded-lg px-2 py-1.5"
      style={
        active
          ? { backgroundColor: "var(--bg-subtle)", color: "var(--ink-primary)" }
          : { color: "var(--ink-secondary)" }
      }
    >
      <button
        type="button"
        data-testid={`${testIdPrefix}-${id}`}
        onClick={onClick}
        className="flex min-w-0 flex-1 items-center justify-between gap-2 text-left"
        style={{ background: "transparent", border: "none", padding: 0, color: "inherit" }}
      >
        <span className="min-w-0">
          <span className="flex items-center gap-1.5 truncate text-[13px]">
            {channelKind ? (
              <span
                className="shrink-0 rounded px-1 py-px text-[9px] font-semibold tracking-wide"
                style={{ backgroundColor: "var(--bg-subtle)", color: "var(--ink-muted)" }}
              >
                {channelTag(channelKind)}
              </span>
            ) : null}
            <span className="truncate">{title}</span>
          </span>
          {subtitle && (
            <span className="block truncate text-[10.5px]" style={{ color: "var(--ink-muted)" }}>
              {subtitle}
            </span>
          )}
        </span>
        {unread > 0 && !confirmingDelete && (
          <span
            className="shrink-0 rounded-full px-1.5 text-[10px] font-semibold"
            style={{ backgroundColor: "var(--danger-soft)", color: "var(--danger)" }}
          >
            {unread}
          </span>
        )}
      </button>
      {deletable &&
        (confirmingDelete ? (
          <div className="flex shrink-0 items-center gap-0.5">
            <button
              type="button"
              data-testid={`confirm-delete-session-${id}`}
              title={confirmDeleteLabel}
              aria-label={confirmDeleteLabel}
              onClick={onConfirmDelete}
              className="rounded p-0.5"
              style={{ backgroundColor: "var(--danger-soft)", color: "var(--danger)" }}
            >
              <IconCheck size={12} />
            </button>
            <button
              type="button"
              title={cancelLabel}
              aria-label={cancelLabel}
              onClick={onCancelDelete}
              className="rounded p-0.5"
              style={{ color: "var(--ink-muted)" }}
            >
              <IconClose size={12} />
            </button>
          </div>
        ) : (
          <div className="flex shrink-0 items-center gap-0.5 opacity-0 transition-opacity group-hover/row:opacity-100 focus-within:opacity-100">
            <button
              type="button"
              data-testid={`delete-session-${id}`}
              title={deleteLabel}
              aria-label={deleteLabel}
              onClick={onRequestDelete}
              className="rounded p-0.5 hover:bg-black/10"
              style={{ color: "var(--ink-muted)" }}
            >
              <IconTrash size={12} />
            </button>
          </div>
        ))}
    </div>
  );
}

export function Layout({ children }: { children: React.ReactNode }) {
  const { t } = useI18n();
  const { user, logout } = useAuth();
  useDesktopAutoPair(user);
  const { teams, activeTeam, selectTeam } = useTeams();
  const chat = useChatCore();
  const { devices } = chat;
  const navigate = useNavigate();
  const location = useLocation();
  const desktop = useDesktop();
  const [navOpen, setNavOpen] = useState(false);
  const [collapsed, setCollapsed] = useState<boolean>(() => {
    try {
      return localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === "1";
    } catch {
      return false;
    }
  });
  const [bannerDismissed, setBannerDismissed] = useState(false);
  const [emailEnabled, setEmailEnabled] = useState(false);
  const [resendState, setResendState] = useState<"idle" | "busy" | "sent">("idle");
  const [resendError, setResendError] = useState<string | null>(null);
  const [automationsUnread, setAutomationsUnread] = useState(0);
  const [confirmDeleteKey, setConfirmDeleteKey] = useState<string | null>(null);

  const compact = collapsed && !navOpen;

  const personalTeam = useMemo(
    () => teams.find((team) => team.is_personal) ?? null,
    [teams],
  );

  const refreshAutomationsUnread = useCallback(async () => {
    if (!personalTeam) {
      setAutomationsUnread(0);
      return;
    }
    try {
      const result = await api.getAutomationUnreadCount(personalTeam.id);
      const next = Number(result?.count ?? 0);
      setAutomationsUnread(Number.isFinite(next) && next > 0 ? next : 0);
    } catch {
      // Non-fatal: the dot simply stays at its last known state.
    }
  }, [personalTeam]);

  useEffect(() => {
    void refreshAutomationsUnread();
  }, [refreshAutomationsUnread]);

  useEffect(() => {
    const handler = () => void refreshAutomationsUnread();
    window.addEventListener(AUTOMATIONS_UNREAD_EVENT, handler);
    return () => window.removeEventListener(AUTOMATIONS_UNREAD_EVENT, handler);
  }, [refreshAutomationsUnread]);

  // Co-Browser → chat hand-off: stash the pending context, broadcast the
  // event for a mounted ChatView, and jump to /chat from any other route.
  useEffect(() => {
    if (!desktop.api) return;
    return desktop.api.onCoBrowserContext((payload) => {
      try {
        sessionStorage.setItem(COBROWSER_PENDING_CONTEXT_KEY, JSON.stringify(payload));
      } catch {
        // Non-fatal: the in-page event still delivers the context.
      }
      window.dispatchEvent(new CustomEvent(COBROWSER_CONTEXT_EVENT, { detail: payload }));
      if (location.pathname !== "/chat") {
        navigate("/chat");
      }
    });
  }, [desktop.api, location.pathname, navigate]);

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      try {
        const result = await api.getAuthCapabilities();
        if (!cancelled) setEmailEnabled(Boolean(result?.email_enabled));
      } catch {
        if (!cancelled) setEmailEnabled(false);
      }
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, []);

  // Persist the desktop collapse choice.
  useEffect(() => {
    try {
      localStorage.setItem(SIDEBAR_COLLAPSED_KEY, collapsed ? "1" : "0");
    } catch {
      // Non-fatal: the choice simply won't survive a reload.
    }
  }, [collapsed]);

  const showUnverifiedBanner =
    emailEnabled && Boolean(user) && user?.email_verified === false && !bannerDismissed;

  const resendVerification = async () => {
    setResendState("busy");
    setResendError(null);
    try {
      await api.resendVerification();
      setResendState("sent");
    } catch (err) {
      setResendState("idle");
      setResendError(err instanceof Error ? err.message : String(err));
    }
  };

  const initials = (user?.display_name ?? user?.email ?? "?")
    .trim()
    .slice(0, 1)
    .toUpperCase();

  // -- conversation index (unified sidebar) ------------------------------------
  const conversations = chat.allConversations;
  const useConversations = conversations.length > 0;
  const mainConversation = useConversations
    ? (conversations.find((item) => item.kind === "main") ?? null)
    : null;
  const mainSession = !useConversations
    ? (chat.sessions.find((session) => session.kind === "main") ?? null)
    : null;

  const channelConversations = useConversations
    ? conversations.filter(
        (item) =>
          item.id !== mainConversation?.id &&
          item.kind !== "side_quest" &&
          (item.channel_kind != null || item.kind === "channel" || !item.is_personal),
      )
    : [];
  const otherPersonalConversations = useConversations
    ? conversations.filter(
        (item) =>
          item.id !== mainConversation?.id &&
          item.kind !== "side_quest" &&
          item.channel_kind == null &&
          item.kind !== "channel" &&
          item.is_personal,
      )
    : [];
  const listedChannels = useConversations
    ? [...channelConversations, ...otherPersonalConversations]
    : [];
  const fallbackChannels = !useConversations
    ? chat.sessions.filter(
        (session) => session.id !== mainSession?.id && session.kind !== "side_quest",
      )
    : [];
  const sideQuestConversations: Array<{
    id: string;
    team_id: string;
    title: string;
    unread_count: number;
    updated_at: string;
  }> = useConversations
    ? [...conversations]
        .filter((item) => item.kind === "side_quest")
        .sort((a, b) => (b.updated_at || "").localeCompare(a.updated_at || ""))
    : [...chat.sessions]
        .filter((session) => session.kind === "side_quest")
        .sort((a, b) => (b.updated_at || "").localeCompare(a.updated_at || ""));

  const activeConversation =
    conversations.find((item) => item.id === chat.activeSessionId) ?? null;
  const activeSession =
    chat.sessions.find((session) => session.id === chat.activeSessionId) ?? null;
  const isViewingMain =
    location.pathname === "/chat" &&
    (activeConversation?.kind === "main" || activeSession?.kind === "main");

  const sideQuestsUnread = sideQuestConversations.reduce(
    (total, item) => total + (item.unread_count ?? 0),
    0,
  );
  const channelsUnread = useConversations
    ? listedChannels.reduce((total, item) => total + (item.unread_count ?? 0), 0)
    : fallbackChannels.reduce((total, item) => total + (item.unread_count ?? 0), 0);

  const rowKey = (teamId: string, sessionId: string) => `${teamId}:${sessionId}`;

  const openConversation = (teamId: string, sessionId: string) => {
    const switchingTeam = Boolean(activeTeam && teamId !== activeTeam.id);
    if (switchingTeam) selectTeam(teamId);
    if (switchingTeam || sessionId !== chat.activeSessionId) {
      chat.selectSession(sessionId);
    }
    void chat.markActiveRead(teamId, sessionId);
    navigate("/chat");
    setNavOpen(false);
  };

  const openMainConversation = () => {
    if (mainConversation) {
      openConversation(mainConversation.team_id, mainConversation.id);
      return;
    }
    if (mainSession && activeTeam) {
      openConversation(activeTeam.id, mainSession.id);
      return;
    }
    navigate("/chat");
    setNavOpen(false);
  };

  const confirmDelete = async (teamId: string, sessionId: string) => {
    setConfirmDeleteKey(null);
    if (!teamId) return;
    try {
      await chat.deleteSession(teamId, sessionId);
    } catch {
      // Non-fatal: the row stays until the next conversation index refresh.
    }
  };

  const channelDisplayTitle = (item: {
    title: string;
    channel_name?: string | null;
  }): string =>
    item.channel_name &&
    !item.title.toLowerCase().includes(item.channel_name.toLowerCase())
      ? `${item.channel_name} · ${item.title}`
      : item.title;

  const renderNavLink = (item: NavItem) => (
    <NavLink
      key={item.to}
      to={item.to}
      end={item.end}
      onClick={() => setNavOpen(false)}
      title={t(item.labelKey)}
      className={({ isActive }) => navLinkClass(isActive)}
      style={({ isActive }) =>
        isActive
          ? { backgroundColor: "var(--bg-subtle)", boxShadow: "inset 2px 0 0 var(--accent)" }
          : undefined
      }
    >
      <NavIconBox>
        <item.icon size={16} />
        {item.unreadDot && automationsUnread > 0 && (
          <span
            data-testid="automations-unread-dot"
            className="absolute -right-1 -top-1 h-2 w-2 rounded-full"
            style={{ backgroundColor: "var(--ok)" }}
            aria-label={t("automations.unreadCount")}
          />
        )}
      </NavIconBox>
      {!compact && <span className="truncate">{t(item.labelKey)}</span>}
    </NavLink>
  );

  return (
    <div className="flex h-full min-w-0" data-testid="app-layout">
      {/* Mobile drawer backdrop (QA P1-6) */}
      {navOpen && (
        <div
          className="fixed inset-0 z-30 bg-black/45 md:hidden"
          data-testid="nav-backdrop"
          onClick={() => setNavOpen(false)}
        />
      )}
      <aside
        data-testid="sidebar"
        className={
          "flex shrink-0 flex-col overflow-x-hidden md:static " +
          (navOpen
            ? "fixed inset-y-0 left-0 z-40 w-60 shadow-2xl"
            : collapsed
              ? "hidden w-14 md:flex"
              : "hidden w-60 md:flex")
        }
        style={{
          backgroundColor: "var(--bg-sidebar)",
          borderRight: "1px solid var(--border)",
        }}
      >
        {/* Fixed-height Brand Header — h-16 / px-2 py-2 in BOTH states, mark centered at x=28px. */}
        <div
          data-testid="conversation-main"
          className="flex h-16 shrink-0 items-center px-2 py-2"
        >
          <button
            type="button"
            data-testid="brand-home"
            onClick={openMainConversation}
            title={t("chat.mainTitle")}
            aria-label={t("chat.mainTitle")}
            aria-current={isViewingMain ? "page" : undefined}
            className="flex h-12 min-w-0 flex-1 items-center gap-2.5 rounded-lg px-1.5 text-left transition-colors"
            style={{
              background: isViewingMain ? "var(--bg-subtle)" : "transparent",
              border: "none",
              color: "var(--ink-primary)",
              cursor: "pointer",
            }}
          >
            <img src="./ovo-mark.png" alt="OpenOctopus" className="h-7 w-7 shrink-0 rounded-lg" />
            {!compact && (
              <span className="min-w-0">
                <span
                  className="block truncate text-sm font-semibold"
                  style={{ color: "var(--ink-primary)" }}
                >
                  {t("app.name")}
                </span>
                <span className="block truncate text-[10.5px]" style={{ color: "var(--ink-muted)" }}>
                  {t("app.tagline")}
                </span>
              </span>
            )}
          </button>
        </div>

        <nav
          aria-label={t("nav.primary")}
          className="flex-1 overflow-y-auto px-2 pb-2"
        >
          <div className="space-y-0.5">
            <SidebarGroupHeader label={t("nav.group.daily")} compact={compact} />
            {NAV_PRIMARY.map(renderNavLink)}
          </div>
          <div className="space-y-0.5">
            <SidebarGroupHeader label={t("nav.group.platform")} compact={compact} />
            {NAV_PLATFORM.map(renderNavLink)}
          </div>

          {!compact && (
            <>
              <details data-testid="side-quests-drawer" className="group mt-2">
                <summary
                  data-testid="side-quests-summary"
                  className="flex h-7 cursor-pointer list-none items-center gap-1.5 px-3 text-[10.5px] font-semibold [&::-webkit-details-marker]:hidden"
                  style={{ color: "var(--ink-muted)" }}
                >
                  <IconChevronRight
                    size={12}
                    className="transition-transform group-open:rotate-90"
                  />
                  <span className="truncate">
                    {t("chat.group.sideQuests")} ({sideQuestConversations.length})
                  </span>
                  {sideQuestsUnread > 0 && (
                    <span
                      className="ml-auto shrink-0 rounded-full px-1.5 text-[10px] font-semibold"
                      style={{ backgroundColor: "var(--danger-soft)", color: "var(--danger)" }}
                    >
                      {sideQuestsUnread}
                    </span>
                  )}
                </summary>
                <div className="mt-1 space-y-0.5">
                  {sideQuestConversations.length === 0 ? (
                    <div
                      className="px-2 py-1 text-[11px]"
                      style={{ color: "var(--ink-muted)" }}
                    >
                      {t("chat.sideQuestEmpty")}
                    </div>
                  ) : (
                    sideQuestConversations.map((item) => {
                      const key = rowKey(item.team_id, item.id);
                      return (
                        <ConversationRow
                          key={item.id}
                          id={item.id}
                          testIdPrefix={useConversations ? "conversation" : "session"}
                          title={item.title}
                          unread={item.unread_count}
                          active={item.id === chat.activeSessionId}
                          deletable
                          confirmingDelete={confirmDeleteKey === key}
                          deleteLabel={t("chat.deleteSession")}
                          confirmDeleteLabel={t("chat.confirmDeleteSession")}
                          cancelLabel={t("common.cancel")}
                          onClick={() => openConversation(item.team_id, item.id)}
                          onRequestDelete={() => setConfirmDeleteKey(key)}
                          onConfirmDelete={() => void confirmDelete(item.team_id, item.id)}
                          onCancelDelete={() => setConfirmDeleteKey(null)}
                        />
                      );
                    })
                  )}
                </div>
              </details>

              <details data-testid="channel-messages-drawer" className="group mt-1">
                <summary
                  data-testid="channel-messages-summary"
                  className="flex h-7 cursor-pointer list-none items-center gap-1.5 px-3 text-[10.5px] font-semibold [&::-webkit-details-marker]:hidden"
                  style={{ color: "var(--ink-muted)" }}
                >
                  <IconChevronRight
                    size={12}
                    className="transition-transform group-open:rotate-90"
                  />
                  <span className="truncate">
                    {t("nav.channelMessages")} (
                    {useConversations ? listedChannels.length : fallbackChannels.length})
                  </span>
                  {channelsUnread > 0 && (
                    <span
                      className="ml-auto shrink-0 rounded-full px-1.5 text-[10px] font-semibold"
                      style={{ backgroundColor: "var(--danger-soft)", color: "var(--danger)" }}
                    >
                      {channelsUnread}
                    </span>
                  )}
                </summary>
                <div className="mt-1 space-y-0.5">
                  {useConversations
                    ? listedChannels.map((item) => {
                        const roleLabel = item.is_group
                          ? t("chat.channelGroup")
                          : t("chat.channelDm");
                        const subtitle =
                          item.channel_kind != null
                            ? item.is_personal
                              ? roleLabel
                              : `${item.team_name} · ${roleLabel}`
                            : item.is_personal
                              ? undefined
                              : item.team_name;
                        const key = rowKey(item.team_id, item.id);
                        const isChannelRow = item.channel_kind != null || !item.is_personal;
                        return (
                          <ConversationRow
                            key={item.id}
                            id={item.id}
                            testIdPrefix="conversation"
                            title={
                              isChannelRow
                                ? channelDisplayTitle(item)
                                : item.title
                            }
                            subtitle={subtitle}
                            unread={item.unread_count}
                            channelKind={item.channel_kind}
                            active={item.id === chat.activeSessionId}
                            deletable={!isChannelRow}
                            confirmingDelete={confirmDeleteKey === key}
                            deleteLabel={t("chat.deleteSession")}
                            confirmDeleteLabel={t("chat.confirmDeleteSession")}
                            cancelLabel={t("common.cancel")}
                            onClick={() => openConversation(item.team_id, item.id)}
                            onRequestDelete={() => setConfirmDeleteKey(key)}
                            onConfirmDelete={() => void confirmDelete(item.team_id, item.id)}
                            onCancelDelete={() => setConfirmDeleteKey(null)}
                          />
                        );
                      })
                    : fallbackChannels.map((session) => {
                        const tid = activeTeam?.id ?? "";
                        const key = rowKey(tid, session.id);
                        return (
                          <ConversationRow
                            key={session.id}
                            id={session.id}
                            testIdPrefix="session"
                            title={session.title}
                            unread={session.unread_count}
                            active={session.id === chat.activeSessionId}
                            deletable
                            confirmingDelete={confirmDeleteKey === key}
                            deleteLabel={t("chat.deleteSession")}
                            confirmDeleteLabel={t("chat.confirmDeleteSession")}
                            cancelLabel={t("common.cancel")}
                            onClick={() => openConversation(tid, session.id)}
                            onRequestDelete={() => setConfirmDeleteKey(key)}
                            onConfirmDelete={() => void confirmDelete(tid, session.id)}
                            onCancelDelete={() => setConfirmDeleteKey(null)}
                          />
                        );
                      })}
                  {(useConversations ? listedChannels.length : fallbackChannels.length) === 0 && (
                    <div className="px-2 py-1 text-[11px]" style={{ color: "var(--ink-muted)" }}>
                      {t("chat.empty")}
                    </div>
                  )}
                </div>
              </details>
            </>
          )}
        </nav>

        {/* Bottom pinned: user card -> Personal Settings, plus Sign out */}
        <div className="p-3" style={{ borderTop: "1px solid var(--border)" }}>
          <NavLink
            to="/settings"
            onClick={() => setNavOpen(false)}
            title={t("nav.personalSettings")}
            className={
              "flex items-center gap-2.5 rounded-lg p-1.5 no-underline transition-colors hover:bg-[var(--bg-subtle)] " +
              (compact ? "justify-center" : "")
            }
          >
            <span
              aria-hidden
              className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-xs font-semibold"
              style={{ backgroundColor: "var(--accent-soft)", color: "var(--accent-ink)" }}
            >
              {initials}
            </span>
            {!compact && (
              <span className="min-w-0">
                <span
                  className="block truncate text-xs font-medium"
                  data-testid="current-user"
                  style={{ color: "var(--ink-primary)" }}
                >
                  {user?.display_name ?? user?.email}
                </span>
                <span className="block truncate text-[10.5px]" style={{ color: "var(--ink-muted)" }}>
                  {t("nav.personalSettings")}
                </span>
              </span>
            )}
          </NavLink>
          <button
            type="button"
            data-testid="logout-button"
            onClick={() => {
              logout();
              navigate("/login");
            }}
            title={t("auth.logout")}
            className="ovo-btn-ghost mt-2 w-full text-xs"
            style={{ border: "1px solid var(--border)" }}
          >
            {compact ? "⏻" : t("auth.logout")}
          </button>
        </div>
      </aside>

      <div className="flex min-w-0 flex-1 flex-col">
        <header
          className="flex h-14 items-center gap-2 px-3 sm:gap-3 sm:px-4"
          style={{
            backgroundColor: "var(--bg-canvas)",
            borderBottom: "1px solid var(--border)",
          }}
        >
          {/* Hamburger (QA P1-6): opens the navigation drawer below md. */}
          <button
            type="button"
            data-testid="mobile-nav-toggle"
            aria-label={t("nav.menu")}
            onClick={() => setNavOpen((current) => !current)}
            className="ovo-btn-ghost md:hidden"
            style={{ border: "1px solid var(--border)" }}
          >
            <IconMenu />
          </button>
          {/* Desktop collapse/expand toggle — right before the page title. */}
          <button
            type="button"
            data-testid="sidebar-collapse-toggle"
            aria-label={collapsed ? t("nav.expand") : t("nav.collapse")}
            title={collapsed ? t("nav.expand") : t("nav.collapse")}
            aria-expanded={!collapsed}
            onClick={() => setCollapsed((current) => !current)}
            className="ovo-btn-ghost hidden md:inline-flex"
            style={{ padding: "0.25rem 0.4rem" }}
          >
            <svg
              width="15"
              height="15"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth={1.75}
              strokeLinecap="round"
              strokeLinejoin="round"
              aria-hidden="true"
              className="shrink-0"
            >
              <rect x="3" y="4" width="18" height="16" rx="2" />
              <path d="M9 4v16" />
              {collapsed ? <path d="m14 10 3 2-3 2" /> : <path d="m15 10-3 2 3 2" />}
            </svg>
          </button>
          <h1
            className="min-w-0 truncate text-sm font-semibold"
            data-testid="page-title"
            style={{ color: "var(--ink-primary)" }}
          >
            {pageTitle(location.pathname, t)}
          </h1>
          <div className="ml-auto flex min-w-0 items-center gap-2">
            <CoBrowserControls />
            <DeviceStatus devices={devices} />
          </div>
        </header>

        {showUnverifiedBanner && (
          <div
            role="status"
            data-testid="email-unverified-banner"
            className="flex flex-wrap items-center gap-2 px-4 py-2 text-xs"
            style={{
              backgroundColor: "var(--warn-soft)",
              borderBottom: "1px solid var(--border)",
              color: "var(--ink-secondary)",
            }}
          >
            <IconWarning size={15} style={{ color: "var(--warn)" }} />
            <span className="min-w-0 flex-1">{t("email.unverifiedBanner")}</span>
            {resendState !== "sent" && (
              <button
                type="button"
                data-testid="email-resend-button"
                disabled={resendState === "busy"}
                onClick={() => void resendVerification()}
                className="ovo-btn text-xs"
                style={{ padding: "0.2rem 0.6rem" }}
              >
                {t("email.resend")}
              </button>
            )}
            {resendState === "sent" && (
              <span data-testid="email-resend-status" style={{ color: "var(--ok)" }}>
                {t("email.resendSent")}
              </span>
            )}
            {resendError && (
              <span data-testid="email-resend-status" style={{ color: "var(--danger)" }}>
                {resendError}
              </span>
            )}
            <button
              type="button"
              data-testid="email-banner-dismiss"
              aria-label={t("common.close")}
              onClick={() => setBannerDismissed(true)}
              className="ovo-btn-ghost"
              style={{ padding: "0.2rem 0.4rem" }}
            >
              <IconClose size={14} />
            </button>
          </div>
        )}

        <div className="flex min-h-0 min-w-0 flex-1 overflow-hidden">
          <main className="min-h-0 min-w-0 flex-1 overflow-hidden" style={{ backgroundColor: "var(--bg-canvas)" }}>
            {children}
          </main>
          <CoBrowserDock />
        </div>
      </div>
    </div>
  );
}
