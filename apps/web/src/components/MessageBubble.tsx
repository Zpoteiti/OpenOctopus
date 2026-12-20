/**
 * One chat bubble. Fully `React.memo`-ised with stable keys at the list level
 * (v1 lesson: a single streaming token must never re-render the whole list).
 */

import { memo } from "react";

import { renderMarkdown } from "../lib/markdown";
import type { Message } from "../lib/types";

export const MessageBubble = memo(function MessageBubble({
  message,
  onOpenArtifact,
}: {
  message: Message;
  onOpenArtifact?: (content: string) => void;
}) {
  const isUser = message.role === "user";
  const isApproval = message.kind === "approval_request";

  const bubbleClass = isUser
    ? "ml-auto max-w-[80%] rounded-2xl rounded-br-sm bg-brand-600 px-4 py-2.5 text-white"
    : isApproval
      ? "max-w-[85%] rounded-2xl border border-amber-300 bg-amber-50 px-4 py-3 text-amber-900 dark:border-amber-700 dark:bg-amber-950 dark:text-amber-100"
      : "mr-auto max-w-[85%] rounded-2xl rounded-bl-sm bg-white px-4 py-2.5 text-slate-800 shadow-sm dark:bg-slate-800 dark:text-slate-100";

  return (
    <div data-testid={`bubble-${message.id}`} data-role={message.role} data-kind={message.kind}>
      <div className={bubbleClass}>
        {isApproval ? (
          <div className="space-y-2">
            <div className="text-xs font-semibold uppercase tracking-wide">
              {message.content || "Approval required"}
            </div>
            {Array.isArray(message.detail?.actions) && (
              <ul className="space-y-1 text-sm">
                {(message.detail.actions as Array<Record<string, unknown>>).map((action, index) => (
                  <li key={index} className="font-mono text-xs">
                    {String(action.name ?? "tool")}{" "}
                    <span className="opacity-70">
                      {JSON.stringify(omitToolCallId(action))}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </div>
        ) : (
          <div
            className={isUser ? "whitespace-pre-wrap text-sm" : "ovo-md prose-sm text-sm"}
            {...(isUser
              ? { children: message.content }
              : { dangerouslySetInnerHTML: { __html: renderMarkdown(message.content) } })}
          />
        )}
      </div>
      {!isUser && onOpenArtifact && (
        <button
          type="button"
          className="mt-1 text-xs text-brand-700 underline dark:text-brand-300"
          onClick={() => onOpenArtifact(message.content)}
        >
          Artifacts ▸
        </button>
      )}
    </div>
  );
});

function omitToolCallId(action: Record<string, unknown>): Record<string, unknown> {
  const { tool_call_id: _omit, ...rest } = action;
  return rest;
}

/** The live streaming bubble (token deltas accumulate here). */
export const StreamingBubble = memo(function StreamingBubble({ text }: { text: string }) {
  if (!text) return null;
  return (
    <div data-testid="streaming-bubble">
      <div className="mr-auto max-w-[85%] rounded-2xl rounded-bl-sm bg-white px-4 py-2.5 text-sm text-slate-800 shadow-sm dark:bg-slate-800 dark:text-slate-100">
        <div className="whitespace-pre-wrap" data-testid="streaming-text">
          {text}
        </div>
        <span className="mt-1 inline-block h-2 w-2 animate-pulse rounded-full bg-brand-500" />
      </div>
    </div>
  );
});