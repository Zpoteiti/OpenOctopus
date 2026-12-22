/**
 * Chat page (v2.2): Single personal Web main thread (`OvO`), separated IM
 * channels (each org/bot/DM/group distinct), and collapsible `/btw` Side quests.
 *
 * - Clicking a conversation from another org switches `activeTeam` smoothly
 *   before selecting the session.
 * - 3rd-party IM channels render a read-only mirror banner (composer hidden).
 * - `?prompt=...` on /chat pre-fills the composer draft (Automations CTA).
 *
 * QA P1-6 (mobile): below the `md` breakpoint the session list collapses into
 * a drawer (toggle button in a mobile-only bar) and the artifact panel becomes
 * a full-screen overlay, so a 390px viewport never scrolls horizontally.
 */

import { useEffect, useState } from "react";

import {
  IconCheck,
  IconChevronRight,
  IconClose,
  IconPlus,
  IconSpark,
  IconTrash,
} from "../components/Icons";
import { ArtifactPanel } from "../components/ArtifactPanel";
import { ChatView } from "../components/ChatView";
import { useI18n } from "../lib/i18n";
import { useChat } from "../state/chat";
import { useTeams } from "../state/teams";

/** Reads `?prompt=` from the hash query so the page works under HashRouter. */
function readPromptParam(): string {
  try {
    const hash = window.location.hash ?? "";
    const queryIndex = hash.indexOf("?");
    if (queryIndex === -1) return "";
    const params = new URLSearchParams(hash.slice(queryIndex + 1));
    return params.get("prompt") ?? "";
  } catch {
    return "";
  }
}

export function ChatPage() {
  const { t } = useI18n();
  const { activeTeam, selectTeam } = useTeams();
  const chat = useChat();
  const [artifactContent, setArtifactContent] = useState<string | null>(null);
  const [sessionsOpen, setSessionsOpen] = useState(false);
  const [promptParam] = useState<string>(readPromptParam);
  const [confirmDeleteKey, setConfirmDeleteKey] = useState<string | null>(null);

  const rowKey = (teamId: string, sessionId: string) => `${teamId}:${sessionId}`;

  const confirmDelete = async (teamId: string, sessionId: string) => {
    setConfirmDeleteKey(null);
    if (!teamId) return;
    await chat.deleteSession(teamId, sessionId);
  };

  // Unified 3-part conversation layout:
  //   1. `OvO` main thread (pinned, non-deletable)
  //   2. Channels (IM mirrors & org group chats — never merged)
  //   3. Collapsible `Side quests` (/btw archive, newest first)
  const conversations = chat.allConversations;
  const useConversations = conversations.length > 0;
  const mainConversation = useConversations
    ? (conversations.find((item) => item.kind === "main") ?? null)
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
  const sideQuestConversations = useConversations
    ? [...conversations]
        .filter((item) => item.kind === "side_quest")
        .sort((a, b) => (b.updated_at || "").localeCompare(a.updated_at || ""))
    : [];

  // Fallback for isolated tests that mock only `/teams/:id/sessions`.
  const mainSession = !useConversations
    ? (chat.sessions.find((s) => s.kind === "main") ?? null)
    : null;
  const fallbackOtherSessions = !useConversations
    ? chat.sessions.filter((s) => s.id !== mainSession?.id && s.kind !== "side_quest")
    : [];
  const fallbackSideQuests = !useConversations
    ? [...chat.sessions]
        .filter((s) => s.kind === "side_quest")
        .sort((a, b) => (b.updated_at || "").localeCompare(a.updated_at || ""))
    : [];

  const activeSession = chat.sessions.find((session) => session.id === chat.activeSessionId) ?? null;
  const activeConversation =
    conversations.find((item) => item.id === chat.activeSessionId) ?? null;
  const channelKind = activeConversation?.channel_kind ?? null;
  const isViewingSideQuest =
    activeConversation?.kind === "side_quest" || activeSession?.kind === "side_quest";
  const isViewingMain =
    activeConversation?.kind === "main" || activeSession?.kind === "main";

  const openConversation = (teamId: string, sessionId: string) => {
    if (activeTeam && teamId !== activeTeam.id) selectTeam(teamId);
    chat.selectSession(sessionId);
    void chat.markActiveRead(teamId, sessionId);
    setSessionsOpen(false);
  };

  const backToMain = () => {
    if (mainConversation) {
      openConversation(mainConversation.team_id, mainConversation.id);
    } else if (mainSession && activeTeam) {
      openConversation(activeTeam.id, mainSession.id);
    }
  };

  // Mark the active conversation read when it changes (compaction now lives
  // behind the composer's context-usage ring — no header button).
  const activeSessionId = chat.activeSessionId;
  const markActiveRead = chat.markActiveRead;
  useEffect(() => {
    if (!activeSessionId) return;
    void markActiveRead();
  }, [activeSessionId, markActiveRead]);

  const headerTitle = isViewingMain
    ? t("chat.mainTitle")
    : (activeSession?.title ?? activeConversation?.title ?? t("chat.sessions"));

  return (
    <div className="flex h-full min-w-0" data-testid="chat-page">
      {/* Conversation sidebar — drawer below md, static column at md+ */}
      <aside
        className={
          "flex w-64 shrink-0 flex-col md:static " +
          (sessionsOpen ? "fixed inset-y-0 left-0 z-30 w-64 shadow-2xl" : "hidden md:flex")
        }
        style={{
          backgroundColor: "var(--bg-sidebar)",
          borderRight: "1px solid var(--border)",
        }}
      >
        <div className="flex items-center justify-between gap-1.5 px-3 py-2.5">
          <span className="truncate text-xs font-semibold" style={{ color: "var(--ink-muted)" }}>
            {t("chat.conversations")}
          </span>
        </div>
        <div className="flex-1 overflow-auto px-2 pb-2" data-testid="session-list">
          {useConversations ? (
            <>
              {mainConversation && (
                <div data-testid="conversation-main" className="mb-2">
                  <button
                    type="button"
                    data-testid={`conversation-${mainConversation.id}`}
                    onClick={() => openConversation(mainConversation.team_id, mainConversation.id)}
                    className="flex w-full items-center justify-between gap-2 rounded-lg px-2.5 py-2 text-left"
                    style={
                      mainConversation.id === chat.activeSessionId
                        ? { backgroundColor: "var(--bg-subtle)", color: "var(--ink-primary)" }
                        : { color: "var(--ink-secondary)" }
                    }
                  >
                    <span className="flex min-w-0 items-center gap-2 text-[13px] font-semibold">
                      <IconSpark size={14} style={{ color: "var(--accent-ink)" }} />
                      <span className="truncate">{t("chat.mainTitle")}</span>
                    </span>
                    {mainConversation.unread_count > 0 && (
                      <span
                        className="shrink-0 rounded-full px-1.5 text-[10px] font-semibold"
                        style={{ backgroundColor: "var(--danger-soft)", color: "var(--danger)" }}
                      >
                        {mainConversation.unread_count}
                      </span>
                    )}
                  </button>
                </div>
              )}

              {channelConversations.length > 0 && (
                <div className="px-2 pb-1 pt-1.5 text-[10.5px] font-semibold" style={{ color: "var(--ink-muted)" }}>
                  {t("chat.group.channels")}
                </div>
              )}
              {channelConversations.map((item) => {
                const displayTitle =
                  item.channel_name &&
                  !item.title.toLowerCase().includes(item.channel_name.toLowerCase())
                    ? `${item.channel_name} · ${item.title}`
                    : item.title;
                const roleLabel = item.is_group ? t("chat.channelGroup") : t("chat.channelDm");
                const subtitle = item.is_personal
                  ? roleLabel
                  : `${item.team_name} · ${roleLabel}`;
                return (
                  <ConversationRow
                    key={item.id}
                    id={item.id}
                    testIdPrefix="conversation"
                    title={displayTitle}
                    subtitle={subtitle}
                    unread={item.unread_count}
                    channelKind={item.channel_kind}
                    active={item.id === chat.activeSessionId}
                    deletable={false}
                    confirmingDelete={false}
                    deleteLabel={t("chat.deleteSession")}
                    confirmDeleteLabel={t("chat.confirmDeleteSession")}
                    cancelLabel={t("common.cancel")}
                    onClick={() => openConversation(item.team_id, item.id)}
                    onRequestDelete={() => undefined}
                    onConfirmDelete={() => undefined}
                    onCancelDelete={() => undefined}
                  />
                );
              })}

              {otherPersonalConversations.length > 0 && (
                <div className="px-2 pb-1 pt-2 text-[10.5px] font-semibold" style={{ color: "var(--ink-muted)" }}>
                  {t("chat.group.personal")}
                </div>
              )}
              {otherPersonalConversations.map((item) => {
                const key = rowKey(item.team_id, item.id);
                return (
                  <ConversationRow
                    key={item.id}
                    id={item.id}
                    testIdPrefix="conversation"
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
              })}

              <details data-testid="side-quests-drawer" className="group mt-3">
                <summary
                  data-testid="side-quests-summary"
                  className="flex cursor-pointer list-none items-center gap-1.5 px-2 py-1 text-[10.5px] font-semibold [&::-webkit-details-marker]:hidden"
                  style={{ color: "var(--ink-muted)" }}
                >
                  <IconChevronRight
                    size={12}
                    className="transition-transform group-open:rotate-90"
                  />
                  <span>
                    {t("chat.group.sideQuests")} ({sideQuestConversations.length})
                  </span>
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
                          testIdPrefix="conversation"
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
            </>
          ) : (
            <>
              {mainSession && (
                <div data-testid="conversation-main" className="mb-2">
                  <button
                    type="button"
                    data-testid={`session-${mainSession.id}`}
                    onClick={() => {
                      chat.selectSession(mainSession.id);
                      if (activeTeam) void chat.markActiveRead(activeTeam.id, mainSession.id);
                      setSessionsOpen(false);
                    }}
                    className="flex w-full items-center justify-between gap-2 rounded-lg px-2.5 py-2 text-left"
                    style={
                      mainSession.id === chat.activeSessionId
                        ? { backgroundColor: "var(--bg-subtle)", color: "var(--ink-primary)" }
                        : { color: "var(--ink-secondary)" }
                    }
                  >
                    <span className="flex min-w-0 items-center gap-2 text-[13px] font-semibold">
                      <IconSpark size={14} style={{ color: "var(--accent-ink)" }} />
                      <span className="truncate">{t("chat.mainTitle")}</span>
                    </span>
                  </button>
                </div>
              )}
              {fallbackOtherSessions.map((session) => {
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
                    onClick={() => {
                      chat.selectSession(session.id);
                      if (activeTeam) void chat.markActiveRead(activeTeam.id, session.id);
                      setSessionsOpen(false);
                    }}
                    onRequestDelete={() => setConfirmDeleteKey(key)}
                    onConfirmDelete={() => void confirmDelete(tid, session.id)}
                    onCancelDelete={() => setConfirmDeleteKey(null)}
                  />
                );
              })}
              {fallbackSideQuests.length > 0 && (
                <details data-testid="side-quests-drawer" className="group mt-3">
                  <summary
                    data-testid="side-quests-summary"
                    className="flex cursor-pointer list-none items-center gap-1.5 px-2 py-1 text-[10.5px] font-semibold [&::-webkit-details-marker]:hidden"
                    style={{ color: "var(--ink-muted)" }}
                  >
                    <IconChevronRight
                      size={12}
                      className="transition-transform group-open:rotate-90"
                    />
                    <span>
                      {t("chat.group.sideQuests")} ({fallbackSideQuests.length})
                    </span>
                  </summary>
                  <div className="mt-1 space-y-0.5">
                    {fallbackSideQuests.map((session) => {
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
                          onClick={() => {
                            chat.selectSession(session.id);
                            if (activeTeam) void chat.markActiveRead(activeTeam.id, session.id);
                            setSessionsOpen(false);
                          }}
                          onRequestDelete={() => setConfirmDeleteKey(key)}
                          onConfirmDelete={() => void confirmDelete(tid, session.id)}
                          onCancelDelete={() => setConfirmDeleteKey(null)}
                        />
                      );
                    })}
                  </div>
                </details>
              )}
            </>
          )}
        </div>
      </aside>
      {sessionsOpen && (
        <div
          className="fixed inset-0 z-20 bg-black/45 md:hidden"
          data-testid="sessions-backdrop"
          onClick={() => setSessionsOpen(false)}
        />
      )}

      {/* Conversation */}
      <div className="flex min-w-0 flex-1 flex-col">
        {/* Mobile-only sessions toggle (QA P1-6) */}
        <div
          className="flex items-center gap-2 px-3 py-1.5 md:hidden"
          style={{ borderBottom: "1px solid var(--border)", backgroundColor: "var(--bg-canvas)" }}
        >
          <button
            type="button"
            data-testid="sessions-toggle"
            onClick={() => setSessionsOpen((current) => !current)}
            className="ovo-btn text-xs"
            style={{ padding: "0.2rem 0.6rem" }}
          >
            {t("chat.sessions")}
          </button>
        </div>

        {/* Compact session header */}
        {activeTeam && chat.activeSessionId && (
          <div
            className="flex items-center gap-2 px-4 py-2"
            style={{ borderBottom: "1px solid var(--border)", backgroundColor: "var(--bg-canvas)" }}
          >
            {isViewingSideQuest && (mainConversation || mainSession) && (
              <button
                type="button"
                data-testid="back-to-main"
                onClick={backToMain}
                className="ovo-btn-ghost shrink-0 text-xs"
                style={{ padding: "0.2rem 0.5rem" }}
              >
                ← {t("chat.backToMain")}
              </button>
            )}
            <span
              data-testid="session-title"
              className="min-w-0 flex-1 truncate text-[13px] font-semibold"
              style={{ color: "var(--ink-primary)" }}
            >
              {headerTitle}
            </span>
            {!channelKind && (
              <button
                type="button"
                data-testid="new-topic-button"
                onClick={() => void chat.newTopic()}
                className="ovo-btn shrink-0 text-xs"
                style={{ padding: "0.2rem 0.6rem" }}
              >
                <IconPlus size={12} />
                {t("chat.newTopic")}
              </button>
            )}
          </div>
        )}

        <div className="min-h-0 flex-1">
          {activeTeam && chat.activeSessionId ? (
            <ChatView
              teamId={activeTeam.id}
              sessionId={chat.activeSessionId}
              isPersonalTeam={Boolean(activeTeam.is_personal)}
              channelKind={channelKind}
              initialPrompt={promptParam || undefined}
              messages={chat.messages.map((message) => ({
                id: message.id,
                role: message.role,
                kind: message.kind,
                content: message.content,
                detail: message.detail,
              }))}
              streaming={chat.streaming}
              approval={chat.approval}
              error={chat.error}
              onDismissError={chat.clearError}
              onSend={(content, options) => chat.send(content, options)}
              onDecision={(decision, message, secrets) =>
                chat.resolveApproval(decision, message, secrets)
              }
              onOpenArtifact={(content) => setArtifactContent(content)}
              devices={chat.devices}
              pendingMessages={chat.pendingMessages}
              onInterruptPending={chat.interruptPending}
              onWithdrawPending={chat.withdrawPending}
              onInterruptRun={chat.interruptRun}
              onNewTopic={(label) => chat.newTopic(label)}
              onSideQuest={(content, options) => chat.startSideQuest(content, options)}
              onRewind={(messageId) => chat.rewindMessage(messageId)}
              activeSideQuest={chat.activeSideQuest}
              onDismissSideQuest={chat.dismissSideQuest}
              onOpenSideQuest={(tid, sid) => {
                chat.dismissSideQuest();
                openConversation(tid, sid);
              }}
            />
          ) : (
            <div className="flex h-full items-center justify-center p-4" data-testid="chat-no-session">
              <div className="ovo-panel max-w-sm px-6 py-8 text-center">
                <IconSpark size={22} style={{ color: "var(--accent-ink)" }} />
                <div className="mt-2 text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
                  {t("chat.mainTitle")}
                </div>
                <p className="mt-1 text-xs" style={{ color: "var(--ink-secondary)" }}>
                  {chat.sessionsLoading ? t("common.loading") : t("chat.noSessionFactory")}
                </p>
              </div>
            </div>
          )}
        </div>
      </div>

      {/* Artifacts side panel — overlay below md, static column at md+ */}
      {artifactContent !== null && (
        <div
          className="fixed inset-0 z-40 md:static md:z-auto md:w-96"
          data-testid="artifact-slot"
        >
          <ArtifactPanel
            content={artifactContent}
            onClose={() => setArtifactContent(null)}
          />
        </div>
      )}
    </div>
  );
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
