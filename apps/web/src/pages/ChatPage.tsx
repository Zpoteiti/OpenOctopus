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

import { useEffect, useState } from "react";

import { IconPlus, IconSpark } from "../components/Icons";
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
        <div className="flex items-center justify-between px-3 py-2.5">
          <span className="text-xs font-semibold" style={{ color: "var(--ink-muted)" }}>
            {t("chat.conversations")}
          </span>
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
        <div className="flex-1 overflow-auto px-2 pb-2" data-testid="session-list">
          {useConversations ? (
            <>
              {personalConversations.length > 0 && (
                <div className="px-2 pb-1 pt-1.5 text-[10.5px] font-semibold" style={{ color: "var(--ink-muted)" }}>
                  {t("chat.group.personal")}
                </div>
              )}
              {personalConversations.map((item) => (
                <ConversationRow
                  key={item.id}
                  id={item.id}
                  title={item.title}
                  unread={item.unread_count}
                  channelKind={item.channel_kind}
                  active={item.id === chat.activeSessionId}
                  onClick={() => openConversation(item.team_id, item.id)}
                />
              ))}
              {orgConversations.length > 0 && (
                <div className="px-2 pb-1 pt-3 text-[10.5px] font-semibold" style={{ color: "var(--ink-muted)" }}>
                  {t("chat.group.orgs")}
                </div>
              )}
              {orgConversations.map((item) => (
                <ConversationRow
                  key={item.id}
                  id={item.id}
                  title={item.title}
                  unread={item.unread_count}
                  channelKind={item.channel_kind}
                  subtitle={item.team_name}
                  active={item.id === chat.activeSessionId}
                  onClick={() => openConversation(item.team_id, item.id)}
                />
              ))}
            </>
          ) : (
            chat.sessions.map((session) => (
              <button
                key={session.id}
                type="button"
                data-testid={`session-${session.id}`}
                onClick={() => {
                  chat.selectSession(session.id);
                  if (activeTeam) void chat.markActiveRead(activeTeam.id, session.id);
                  setSessionsOpen(false);
                }}
                className="flex w-full items-center justify-between gap-2 rounded-lg px-2.5 py-1.5 text-left"
                style={
                  session.id === chat.activeSessionId
                    ? { backgroundColor: "var(--bg-subtle)", color: "var(--ink-primary)" }
                    : { color: "var(--ink-secondary)" }
                }
              >
                <span className="truncate text-[13px]">{session.title}</span>
                {session.unread_count > 0 && (
                  <span
                    className="rounded-full px-1.5 text-[10px] font-semibold"
                    style={{ backgroundColor: "var(--danger-soft)", color: "var(--danger)" }}
                  >
                    {session.unread_count}
                  </span>
                )}
              </button>
            ))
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
              {activeSession?.title ?? t("chat.sessions")}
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
  title,
  subtitle,
  unread,
  channelKind,
  active,
  onClick,
}: {
  id: string;
  title: string;
  subtitle?: string;
  unread: number;
  channelKind?: string | null;
  active: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      data-testid={`conversation-${id}`}
      onClick={onClick}
      className="flex w-full items-center justify-between gap-2 rounded-lg px-2.5 py-1.5 text-left"
      style={
        active
          ? { backgroundColor: "var(--bg-subtle)", color: "var(--ink-primary)" }
          : { color: "var(--ink-secondary)" }
      }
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
      {unread > 0 && (
        <span
          className="rounded-full px-1.5 text-[10px] font-semibold"
          style={{ backgroundColor: "var(--danger-soft)", color: "var(--danger)" }}
        >
          {unread}
        </span>
      )}
    </button>
  );
}