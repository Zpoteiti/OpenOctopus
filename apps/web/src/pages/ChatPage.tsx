/**
 * Chat page: Single personal Web main thread (`OvO`), separated IM channels
 * (each org/bot/DM/group distinct), and collapsible `/btw` Side quests.
 *
 * The conversation index now lives in the unified sidebar (`Layout.tsx`):
 * brand header -> OvO main thread, Side quests and Channel messages sections.
 *
 * - Clicking a conversation from another org switches `activeTeam` smoothly
 *   before selecting the session.
 * - 3rd-party IM channels render a read-only mirror banner (composer hidden).
 * - `?prompt=...` on /chat pre-fills the composer draft (Automations CTA).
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
  const [promptParam] = useState<string>(readPromptParam);

  const conversations = chat.allConversations;
  const useConversations = conversations.length > 0;
  const mainConversation = useConversations
    ? (conversations.find((item) => item.kind === "main") ?? null)
    : null;
  const mainSession = !useConversations
    ? (chat.sessions.find((session) => session.kind === "main") ?? null)
    : null;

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
      {/* Conversation */}
      <div className="flex min-w-0 flex-1 flex-col">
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
              messagesLoading={
                chat.messagesLoading ||
                (chat.activeSessionId !== null &&
                  chat.messagesLoadedSessionId !== chat.activeSessionId)
              }
              isMainSession={isViewingMain}
              onReloadMessages={chat.reloadActiveMessages}
              onOnboardingTurnStarted={chat.markStreamingActive}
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
