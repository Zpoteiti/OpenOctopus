/**
 * Chat page (v2.1): unified conversation sidebar — grouped Personal and Org
 * Group Channels from the cross-team index (falling back seamlessly to the
 * active team's sessions) — a compact session header, the live conversation
 * and the Artifacts side panel. HITL approvals render as native decision
 * cards.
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

import { useEffect, useRef, useState } from "react";

import {
  IconCheck,
  IconClose,
  IconEdit,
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
  const [manageMode, setManageMode] = useState(false);
  const [selectedKeys, setSelectedKeys] = useState<Set<string>>(() => new Set());
  const [editingKey, setEditingKey] = useState<string | null>(null);
  const [editingTitle, setEditingTitle] = useState("");
  const [confirmDeleteKey, setConfirmDeleteKey] = useState<string | null>(null);
  const [busyBatchDelete, setBusyBatchDelete] = useState(false);
  const editDoneRef = useRef(false);

  const rowKey = (teamId: string, sessionId: string) => `${teamId}:${sessionId}`;

  const toggleManageMode = () => {
    setManageMode((current) => {
      const next = !current;
      setSelectedKeys(new Set());
      setEditingKey(null);
      setConfirmDeleteKey(null);
      return next;
    });
  };

  const toggleSelected = (teamId: string, sessionId: string) => {
    const key = rowKey(teamId, sessionId);
    setSelectedKeys((current) => {
      const next = new Set(current);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const startRename = (teamId: string, sessionId: string, currentTitle: string) => {
    editDoneRef.current = false;
    setConfirmDeleteKey(null);
    setEditingKey(rowKey(teamId, sessionId));
    setEditingTitle(currentTitle);
  };

  const cancelRename = () => {
    editDoneRef.current = true;
    setEditingKey(null);
    setEditingTitle("");
  };

  const commitRename = async (teamId: string, sessionId: string, originalTitle: string) => {
    if (editDoneRef.current) return;
    editDoneRef.current = true;
    const trimmed = editingTitle.trim();
    setEditingKey(null);
    setEditingTitle("");
    if (!teamId || !trimmed || trimmed === originalTitle) return;
    await chat.renameSession(teamId, sessionId, trimmed);
  };

  const confirmDelete = async (teamId: string, sessionId: string) => {
    setConfirmDeleteKey(null);
    if (!teamId) return;
    await chat.deleteSession(teamId, sessionId);
  };

  const runBatchDelete = async () => {
    if (selectedKeys.size === 0 || busyBatchDelete) return;
    const items: Array<{ teamId: string; sessionId: string }> = [];
    for (const key of selectedKeys) {
      const sep = key.indexOf(":");
      if (sep <= 0) continue;
      items.push({ teamId: key.slice(0, sep), sessionId: key.slice(sep + 1) });
    }
    if (items.length === 0) return;
    setBusyBatchDelete(true);
    try {
      await chat.batchDeleteSessions(items);
      setSelectedKeys(new Set());
      setManageMode(false);
    } finally {
      setBusyBatchDelete(false);
    }
  };

  // Unified conversation list: the cross-team index wins when populated;
  // otherwise fall back seamlessly to the active team's sessions.
  const conversations = chat.allConversations;
  const useConversations = conversations.length > 0;
  const personalConversations = conversations.filter((item) => item.is_personal);
  const orgConversations = conversations.filter((item) => !item.is_personal);

  const activeSession = chat.sessions.find((session) => session.id === chat.activeSessionId) ?? null;
  const activeConversation = conversations.find(
    (item) => item.id === chat.activeSessionId,
  ) ?? null;
  const channelKind = activeConversation?.channel_kind ?? null;

  const openConversation = (teamId: string, sessionId: string) => {
    if (activeTeam && teamId !== activeTeam.id) selectTeam(teamId);
    chat.selectSession(sessionId);
    void chat.markActiveRead(teamId, sessionId);
    setSessionsOpen(false);
  };

  // Mark the active conversation read when it changes (compaction now lives
  // behind the composer's context-usage ring — no header button).
  const activeSessionId = chat.activeSessionId;
  const markActiveRead = chat.markActiveRead;
  useEffect(() => {
    if (!activeSessionId) return;
    void markActiveRead();
  }, [activeSessionId, markActiveRead]);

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
          <div className="flex shrink-0 items-center gap-1">
            <button
              type="button"
              data-testid="sessions-manage-toggle"
              onClick={toggleManageMode}
              className="ovo-btn text-xs"
              style={{ padding: "0.25rem 0.45rem" }}
            >
              {manageMode ? t("chat.doneManage") : t("chat.manageSessions")}
            </button>
            <button
              type="button"
              data-testid="new-session"
              onClick={() => void chat.createSession()}
              className="ovo-btn-primary text-xs"
              style={{ padding: "0.25rem 0.6rem" }}
            >
              <IconPlus size={13} />
              {t("chat.newSession")}
            </button>
          </div>
        </div>
        <div className="flex-1 overflow-auto px-2 pb-2" data-testid="session-list">
          {useConversations ? (
            <>
              {personalConversations.length > 0 && (
                <div className="px-2 pb-1 pt-1.5 text-[10.5px] font-semibold" style={{ color: "var(--ink-muted)" }}>
                  {t("chat.group.personal")}
                </div>
              )}
              {personalConversations.map((item) => {
                const key = rowKey(item.team_id, item.id);
                return (
                  <ConversationRow
                    key={item.id}
                    id={item.id}
                    testIdPrefix="conversation"
                    title={item.title}
                    unread={item.unread_count}
                    channelKind={item.channel_kind}
                    active={item.id === chat.activeSessionId}
                    manageMode={manageMode}
                    selected={selectedKeys.has(key)}
                    editing={editingKey === key}
                    editingTitle={editingTitle}
                    confirmingDelete={confirmDeleteKey === key}
                    renameLabel={t("chat.renameSession")}
                    deleteLabel={t("chat.deleteSession")}
                    confirmDeleteLabel={t("chat.confirmDeleteSession")}
                    cancelLabel={t("common.cancel")}
                    onClick={() => openConversation(item.team_id, item.id)}
                    onToggleSelect={() => toggleSelected(item.team_id, item.id)}
                    onStartRename={() => startRename(item.team_id, item.id, item.title)}
                    onEditingTitleChange={setEditingTitle}
                    onCommitRename={() => void commitRename(item.team_id, item.id, item.title)}
                    onCancelRename={cancelRename}
                    onRequestDelete={() => {
                      setEditingKey(null);
                      setConfirmDeleteKey(key);
                    }}
                    onConfirmDelete={() => void confirmDelete(item.team_id, item.id)}
                    onCancelDelete={() => setConfirmDeleteKey(null)}
                  />
                );
              })}
              {orgConversations.length > 0 && (
                <div className="px-2 pb-1 pt-3 text-[10.5px] font-semibold" style={{ color: "var(--ink-muted)" }}>
                  {t("chat.group.orgs")}
                </div>
              )}
              {orgConversations.map((item) => {
                const key = rowKey(item.team_id, item.id);
                return (
                  <ConversationRow
                    key={item.id}
                    id={item.id}
                    testIdPrefix="conversation"
                    title={item.title}
                    unread={item.unread_count}
                    channelKind={item.channel_kind}
                    subtitle={item.team_name}
                    active={item.id === chat.activeSessionId}
                    manageMode={manageMode}
                    selected={selectedKeys.has(key)}
                    editing={editingKey === key}
                    editingTitle={editingTitle}
                    confirmingDelete={confirmDeleteKey === key}
                    renameLabel={t("chat.renameSession")}
                    deleteLabel={t("chat.deleteSession")}
                    confirmDeleteLabel={t("chat.confirmDeleteSession")}
                    cancelLabel={t("common.cancel")}
                    onClick={() => openConversation(item.team_id, item.id)}
                    onToggleSelect={() => toggleSelected(item.team_id, item.id)}
                    onStartRename={() => startRename(item.team_id, item.id, item.title)}
                    onEditingTitleChange={setEditingTitle}
                    onCommitRename={() => void commitRename(item.team_id, item.id, item.title)}
                    onCancelRename={cancelRename}
                    onRequestDelete={() => {
                      setEditingKey(null);
                      setConfirmDeleteKey(key);
                    }}
                    onConfirmDelete={() => void confirmDelete(item.team_id, item.id)}
                    onCancelDelete={() => setConfirmDeleteKey(null)}
                  />
                );
              })}
            </>
          ) : (
            chat.sessions.map((session) => {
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
                  manageMode={manageMode}
                  selected={selectedKeys.has(key)}
                  editing={editingKey === key}
                  editingTitle={editingTitle}
                  confirmingDelete={confirmDeleteKey === key}
                  renameLabel={t("chat.renameSession")}
                  deleteLabel={t("chat.deleteSession")}
                  confirmDeleteLabel={t("chat.confirmDeleteSession")}
                  cancelLabel={t("common.cancel")}
                  onClick={() => {
                    chat.selectSession(session.id);
                    if (activeTeam) void chat.markActiveRead(activeTeam.id, session.id);
                    setSessionsOpen(false);
                  }}
                  onToggleSelect={() => toggleSelected(tid, session.id)}
                  onStartRename={() => startRename(tid, session.id, session.title)}
                  onEditingTitleChange={setEditingTitle}
                  onCommitRename={() => void commitRename(tid, session.id, session.title)}
                  onCancelRename={cancelRename}
                  onRequestDelete={() => {
                    setEditingKey(null);
                    setConfirmDeleteKey(key);
                  }}
                  onConfirmDelete={() => void confirmDelete(tid, session.id)}
                  onCancelDelete={() => setConfirmDeleteKey(null)}
                />
              );
            })
          )}
        </div>
        {manageMode && (
          <div
            className="flex items-center justify-between gap-2 px-2.5 py-2"
            style={{ borderTop: "1px solid var(--border)", backgroundColor: "var(--bg-canvas)" }}
          >
            <button
              type="button"
              data-testid="sessions-batch-delete"
              disabled={selectedKeys.size === 0 || busyBatchDelete}
              onClick={() => void runBatchDelete()}
              className="ovo-btn flex-1 justify-center text-xs disabled:opacity-50"
              style={{
                padding: "0.3rem 0.5rem",
                backgroundColor: selectedKeys.size > 0 ? "var(--danger-soft)" : undefined,
                color: selectedKeys.size > 0 ? "var(--danger)" : "var(--ink-muted)",
              }}
            >
              {t("chat.deleteSelected").replace("{count}", String(selectedKeys.size))}
            </button>
            <button
              type="button"
              onClick={toggleManageMode}
              className="ovo-btn text-xs"
              style={{ padding: "0.3rem 0.55rem" }}
            >
              {t("common.cancel")}
            </button>
          </div>
        )}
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

        {/* Compact session header: title only (compaction moved to the ring) */}
        {activeTeam && chat.activeSessionId && (
          <div
            className="flex items-center gap-2 px-4 py-2"
            style={{ borderBottom: "1px solid var(--border)", backgroundColor: "var(--bg-canvas)" }}
          >
            <span
              data-testid="session-title"
              className="min-w-0 flex-1 truncate text-[13px] font-semibold"
              style={{ color: "var(--ink-primary)" }}
            >
              {activeSession?.title ?? activeConversation?.title ?? t("chat.sessions")}
            </span>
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
              onDecision={(decision, message) => chat.resolveApproval(decision, message)}
              onOpenArtifact={(content) => setArtifactContent(content)}
              devices={chat.devices}
              pendingMessages={chat.pendingMessages}
              onInterruptPending={chat.interruptPending}
              onWithdrawPending={chat.withdrawPending}
              onInterruptRun={chat.interruptRun}
            />
          ) : (
            <div className="flex h-full items-center justify-center p-4" data-testid="chat-no-session">
              <div className="ovo-panel max-w-sm px-6 py-8 text-center">
                <IconSpark size={22} style={{ color: "var(--accent-ink)" }} />
                <div className="mt-2 text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
                  {t("chat.noSessionTitle")}
                </div>
                <p className="mt-1 text-xs" style={{ color: "var(--ink-secondary)" }}>
                  {chat.sessionsLoading ? t("common.loading") : t("chat.noSessionFactory")}
                </p>
                <button
                  type="button"
                  data-testid="new-session-cta"
                  onClick={() => void chat.createSession()}
                  className="ovo-btn-primary mt-4 text-xs"
                >
                  <IconPlus size={13} />
                  {t("chat.newSession")}
                </button>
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
  manageMode,
  selected,
  editing,
  editingTitle,
  confirmingDelete,
  renameLabel,
  deleteLabel,
  confirmDeleteLabel,
  cancelLabel,
  onClick,
  onToggleSelect,
  onStartRename,
  onEditingTitleChange,
  onCommitRename,
  onCancelRename,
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
  manageMode: boolean;
  selected: boolean;
  editing: boolean;
  editingTitle: string;
  confirmingDelete: boolean;
  renameLabel: string;
  deleteLabel: string;
  confirmDeleteLabel: string;
  cancelLabel: string;
  onClick: () => void;
  onToggleSelect: () => void;
  onStartRename: () => void;
  onEditingTitleChange: (value: string) => void;
  onCommitRename: () => void;
  onCancelRename: () => void;
  onRequestDelete: () => void;
  onConfirmDelete: () => void;
  onCancelDelete: () => void;
}) {
  return (
    <div
      className="group flex w-full items-center gap-1 rounded-lg px-2 py-1.5"
      style={
        active
          ? { backgroundColor: "var(--bg-subtle)", color: "var(--ink-primary)" }
          : { color: "var(--ink-secondary)" }
      }
    >
      {manageMode && (
        <input
          type="checkbox"
          data-testid={`select-session-${id}`}
          checked={selected}
          onChange={onToggleSelect}
          className="h-3.5 w-3.5 shrink-0 accent-[var(--accent)]"
          aria-label={title}
        />
      )}
      {editing ? (
        <input
          type="text"
          data-testid={`rename-session-input-${id}`}
          value={editingTitle}
          autoFocus
          onChange={(event) => onEditingTitleChange(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter") {
              event.preventDefault();
              onCommitRename();
            } else if (event.key === "Escape") {
              event.preventDefault();
              onCancelRename();
            }
          }}
          onBlur={onCommitRename}
          className="min-w-0 flex-1 rounded px-1.5 py-0.5 text-[13px] outline-none"
          style={{
            backgroundColor: "var(--bg-canvas)",
            color: "var(--ink-primary)",
            border: "1px solid var(--border-strong)",
          }}
        />
      ) : (
        <button
          type="button"
          data-testid={`${testIdPrefix}-${id}`}
          onClick={manageMode ? onToggleSelect : onClick}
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
      )}
      {!manageMode && !editing && (
        confirmingDelete ? (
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
          <div className="flex shrink-0 items-center gap-0.5 opacity-0 transition-opacity group-hover:opacity-100 focus-within:opacity-100">
            <button
              type="button"
              data-testid={`rename-session-${id}`}
              title={renameLabel}
              aria-label={renameLabel}
              onClick={onStartRename}
              className="rounded p-0.5 hover:bg-black/10"
              style={{ color: "var(--ink-muted)" }}
            >
              <IconEdit size={12} />
            </button>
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
        )
      )}
    </div>
  );
}