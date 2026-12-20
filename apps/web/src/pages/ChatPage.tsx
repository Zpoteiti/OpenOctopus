/**
 * Chat page: session sidebar (unread counts) + zero-polling live conversation
 * + Artifacts side panel. HITL approvals render as native decision cards.
 */

import { useState } from "react";

import { ChatView } from "../components/ChatView";
import { ArtifactPanel } from "../components/ArtifactPanel";
import { useI18n } from "../lib/i18n";
import { useChat } from "../state/chat";
import { useTeams } from "../state/teams";

export function ChatPage() {
  const { t } = useI18n();
  const { activeTeam } = useTeams();
  const chat = useChat();
  const [artifactContent, setArtifactContent] = useState<string | null>(null);

  return (
    <div className="flex h-full" data-testid="chat-page">
      {/* Session sidebar */}
      <aside className="flex w-64 flex-col border-r border-slate-200 bg-white dark:border-slate-700 dark:bg-slate-900">
        <div className="flex items-center justify-between px-3 py-2">
          <span className="text-xs font-semibold uppercase text-slate-400">
            {t("chat.sessions")}
          </span>
          <button
            type="button"
            data-testid="new-session"
            onClick={() => void chat.createSession()}
            className="rounded bg-brand-600 px-2 py-1 text-xs text-white hover:bg-brand-700"
          >
            + {t("chat.newSession")}
          </button>
        </div>
        <div className="flex-1 overflow-auto" data-testid="session-list">
          {chat.sessions.map((session) => (
            <button
              key={session.id}
              type="button"
              data-testid={`session-${session.id}`}
              onClick={() => {
                chat.selectSession(session.id);
                void chat.markActiveRead();
              }}
              className={
                session.id === chat.activeSessionId
                  ? "flex w-full items-center justify-between gap-2 bg-brand-50 px-3 py-2 text-left dark:bg-brand-900"
                  : "flex w-full items-center justify-between gap-2 px-3 py-2 text-left hover:bg-slate-50 dark:hover:bg-slate-800"
              }
            >
              <span className="truncate text-sm text-slate-700 dark:text-slate-200">
                {session.title}
              </span>
              {session.unread_count > 0 && (
                <span className="rounded-full bg-rose-500 px-1.5 text-xs text-white">
                  {session.unread_count}
                </span>
              )}
            </button>
          ))}
        </div>
      </aside>

      {/* Conversation */}
      <div className="min-w-0 flex-1">
        {activeTeam && chat.activeSessionId ? (
          <ChatView
            messages={chat.messages.map((message) => ({
              id: message.id,
              role: message.role,
              kind: message.kind,
              content: message.content,
              detail: message.detail,
            }))}
            streaming={chat.streaming}
            approval={chat.approval}
            onSend={(content) => chat.send(content)}
            onDecision={(decision, message) => chat.resolveApproval(decision, message)}
            onOpenArtifact={(content) => setArtifactContent(content)}
            devices={chat.devices}
          />
        ) : (
          <div className="flex h-full items-center justify-center text-sm text-slate-400">
            {chat.sessionsLoading ? t("common.loading") : t("chat.empty")}
          </div>
        )}
      </div>

      {/* Artifacts side panel */}
      {artifactContent !== null && (
        <div className="w-96" data-testid="artifact-slot">
          <ArtifactPanel
            content={artifactContent}
            onClose={() => setArtifactContent(null)}
          />
        </div>
      )}
    </div>
  );
}