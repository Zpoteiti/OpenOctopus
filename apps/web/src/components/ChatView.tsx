/**
 * Chat view with STABLE, flicker-free scrolling (v1 lessons applied):
 *
 * - **Synchronous wheel-up intent capture**: a wheel-up gesture flips the
 *   pin IMMEDIATELY in the event handler (not via the lagging scroll event),
 *   so streaming tokens never yank the user back to the bottom mid-read.
 * - **Auto-pin only while pinned**: new content scrolls to the bottom only
 *   when the user is already at (or near) the bottom.
 * - **Full React.memo + stable keys**: every bubble is keyed by its durable
 *   message id and memoised — a token delta re-renders only the streaming
 *   bubble, never the message list.
 */

import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type UIEvent,
  type WheelEvent,
} from "react";

import { useI18n } from "../lib/i18n";
import type { Approval, Device } from "../lib/types";
import { ApprovalCard } from "./ApprovalCard";
import { DeviceStatus } from "./DeviceStatus";
import { MessageBubble, StreamingBubble } from "./MessageBubble";

const BOTTOM_THRESHOLD_PX = 48;

export function ChatView({
  messages,
  streaming,
  approval,
  approvalBusy,
  onSend,
  onDecision,
  onOpenArtifact,
  devices,
  error,
  onDismissError,
}: {
  messages: Array<{
    id: string;
    role: string;
    kind: string;
    content: string;
    detail: Record<string, unknown> | null;
  }>;
  streaming: { active: boolean; text: string };
  approval: Approval | null;
  approvalBusy?: boolean;
  onSend: (content: string) => Promise<void> | void;
  onDecision: (decision: string, message?: string) => Promise<void> | void;
  onOpenArtifact?: (content: string) => void;
  devices?: Device[];
  /** QA P1-4: render 422/429/run.failed as a dismissible banner. */
  error?: string | null;
  onDismissError?: () => void;
}) {
  const { t } = useI18n();
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const [pinned, setPinned] = useState(true);
  const [draft, setDraft] = useState("");

  const handleWheel = useCallback((event: WheelEvent) => {
    // Synchronous intent capture: wheel-up means "I'm reading history".
    if (event.deltaY < 0) setPinned(false);
  }, []);

  const handleScroll = useCallback((event: UIEvent) => {
    const element = event.currentTarget as HTMLDivElement;
    const distance =
      element.scrollHeight - element.scrollTop - element.clientHeight;
    setPinned(distance <= BOTTOM_THRESHOLD_PX);
  }, []);

  // Auto-scroll to the bottom ONLY while pinned (streaming stays smooth).
  const messageCount = messages.length;
  const streamingText = streaming.text;
  useEffect(() => {
    if (!pinned) return;
    const element = scrollRef.current;
    if (element) element.scrollTop = element.scrollHeight;
  }, [messageCount, streamingText, pinned, approval]);

  const submit = useCallback(() => {
    const content = draft.trim();
    if (!content) return;
    setDraft("");
    setPinned(true);
    void onSend(content);
  }, [draft, onSend]);

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="chat-view">
      {error && (
        <div
          role="alert"
          data-testid="chat-error-banner"
          className="flex items-start gap-2 border-b border-rose-200 bg-rose-50 px-4 py-2 text-sm text-rose-700 dark:border-rose-900 dark:bg-rose-950 dark:text-rose-200"
        >
          <span className="min-w-0 flex-1 break-words">{error}</span>
          {onDismissError && (
            <button
              type="button"
              data-testid="chat-error-dismiss"
              aria-label={t("chat.dismissError")}
              title={t("chat.dismissError")}
              onClick={onDismissError}
              className="shrink-0 rounded px-1 text-rose-500 hover:bg-rose-100 dark:text-rose-300 dark:hover:bg-rose-900"
            >
              ✕
            </button>
          )}
        </div>
      )}
      <div
        ref={scrollRef}
        data-testid="chat-scroll"
        onWheel={handleWheel}
        onScroll={handleScroll}
        className="ovo-scroll flex-1 space-y-3 overflow-y-auto px-4 py-4"
      >
        {messages.length === 0 && !streaming.active && (
          <div className="mx-auto max-w-md py-10 text-center text-sm text-slate-400 dark:text-slate-500">
            {t("chat.empty")}
          </div>
        )}
        {messages.map((message) => (
          <MessageBubble
            key={message.id}
            message={message as Parameters<typeof MessageBubble>[0]["message"]}
            onOpenArtifact={onOpenArtifact}
          />
        ))}
        {streaming.active && !streaming.text && (
          <div className="text-xs text-slate-400" data-testid="chat-thinking">
            {t("chat.thinking")}
          </div>
        )}
        <StreamingBubble text={streamingText} />
        {approval && (
          <div data-testid="chat-approval-slot">
            <ApprovalCard approval={approval} onDecision={onDecision} busy={approvalBusy} />
          </div>
        )}
      </div>

      <div className="border-t border-slate-200 bg-white px-4 py-3 dark:border-slate-700 dark:bg-slate-900">
        <form
          className="flex items-end gap-2"
          onSubmit={(event) => {
            event.preventDefault();
            submit();
          }}
        >
          <textarea
            data-testid="chat-composer"
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.shiftKey) {
                event.preventDefault();
                submit();
              }
            }}
            placeholder={t("chat.placeholder")}
            rows={2}
            className="flex-1 resize-none rounded-xl border border-slate-300 bg-white p-2.5 text-sm text-slate-800 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-100"
          />
          <button
            type="submit"
            data-testid="chat-send"
            disabled={!draft.trim()}
            className="rounded-xl bg-brand-600 px-4 py-2.5 text-sm font-medium text-white hover:bg-brand-700 disabled:opacity-40"
          >
            {t("chat.send")}
          </button>
        </form>
        {devices && devices.length > 0 && (
          <div className="mt-2">
            <DeviceStatus devices={devices} />
          </div>
        )}
      </div>
    </div>
  );
}