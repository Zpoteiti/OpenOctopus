/**
 * One chat bubble. Fully `React.memo`-ised with stable keys at the list level
 * (v1 lesson: a single streaming token must never re-render the whole list).
 *
 * - User messages render as plain text pills (whitespace preserved).
 * - Assistant messages render sanitized markdown.
 * - The Artifacts button appears ONLY when the message actually contains
 *   extractable artifacts.
 * - Resolved `approval_request` messages render a polished card: action
 *   title, status badge, concise summary and a collapsible raw-args drawer.
 */

import { memo, useEffect, useMemo, useState } from "react";

import { extractArtifacts } from "../lib/artifacts";
import { handleDesktopMarkdownLinkClick } from "../lib/cobrowserContext";
import { useOptionalI18n } from "../lib/i18n";
import { renderMarkdown } from "../lib/markdown";
import type { Message } from "../lib/types";
import { IconCheck, IconChevronRight, IconClose, IconRefresh } from "./Icons";
import {
  actionSummary,
  InterleavedTimeline,
  parseTimeline,
  parseWorkTrace,
  WorkTraceCard,
} from "./WorkTraceCard";

export interface ToolResultImage {
  mime?: string;
  dataUrl: string;
  title?: string;
  url?: string;
}

export function parseToolResultImages(
  detail: Record<string, unknown> | null | undefined,
): ToolResultImage[] {
  const raw = detail?.images;
  if (!Array.isArray(raw)) return [];
  const images: ToolResultImage[] = [];
  for (const item of raw) {
    if (!item || typeof item !== "object") continue;
    const record = item as Record<string, unknown>;
    const dataUrl = typeof record.dataUrl === "string" ? record.dataUrl : "";
    if (!dataUrl.startsWith("data:image/")) continue;
    images.push({
      mime: typeof record.mime === "string" ? record.mime : undefined,
      dataUrl,
      title: typeof record.title === "string" ? record.title : undefined,
      url: typeof record.url === "string" ? record.url : undefined,
    });
  }
  return images;
}

export const MessageBubble = memo(function MessageBubble({
  message,
  onOpenArtifact,
  onRewind,
}: {
  message: Message;
  onOpenArtifact?: (content: string) => void;
  onRewind?: (messageId: string) => Promise<void> | void;
}) {
  const { t } = useOptionalI18n();
  const [confirmingRewind, setConfirmingRewind] = useState(false);
  const [lightboxImage, setLightboxImage] = useState<ToolResultImage | null>(null);
  const isUser = message.role === "user";
  const isApproval = message.kind === "approval_request";
  const isTopicDivider =
    message.kind === "system" &&
    typeof message.detail === "object" &&
    message.detail !== null &&
    message.detail.event === "topic_divider";
  const isSystemError =
    message.role === "system" &&
    message.kind === "system" &&
    !isTopicDivider &&
    (message.detail?.error === true || message.content.startsWith("run failed:"));
  const automationMeta =
    !isUser &&
    typeof message.detail?.automation === "object" &&
    message.detail.automation !== null
      ? (message.detail.automation as { job_name?: unknown; kind?: unknown })
      : null;
  const automationLabel =
    automationMeta && typeof automationMeta.job_name === "string" && automationMeta.job_name
      ? automationMeta.job_name
      : null;
  const timeline = useMemo(
    () => (!isUser && !isApproval ? parseTimeline(message.detail?.timeline) : []),
    [isUser, isApproval, message.detail],
  );
  const workTrace = useMemo(
    () =>
      !isUser && !isApproval && timeline.length === 0
        ? parseWorkTrace(message.detail?.work_trace)
        : [],
    [isUser, isApproval, timeline.length, message.detail],
  );
  const approvalStatus =
    isApproval && typeof message.detail?.status === "string"
      ? message.detail.status
      : "pending";
  const isResolvedApproval =
    isApproval &&
    (approvalStatus === "approve" ||
      approvalStatus === "reject" ||
      approvalStatus === "respond" ||
      approvalStatus === "edit");
  const hasArtifacts = useMemo(
    () => !isUser && onOpenArtifact !== undefined && extractArtifacts(message.content).length > 0,
    [isUser, onOpenArtifact, message.content],
  );
  const toolImages = useMemo(
    () => (isUser ? [] : parseToolResultImages(message.detail)),
    [isUser, message.detail],
  );

  useEffect(() => {
    if (!lightboxImage) return undefined;
    const onKeyDown = (event: globalThis.KeyboardEvent) => {
      if (event.key === "Escape") setLightboxImage(null);
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [lightboxImage]);

  if (isTopicDivider) {
    return (
      <div
        data-testid="topic-divider"
        data-message-id={message.id}
        role="separator"
        className="my-3 flex items-center gap-3 text-[11px] font-medium"
        style={{ color: "var(--ink-muted)" }}
      >
        <span className="h-px flex-1" style={{ backgroundColor: "var(--border)" }} />
        <span className="shrink-0">{message.content || t("chat.topicDivider")}</span>
        <span className="h-px flex-1" style={{ backgroundColor: "var(--border)" }} />
      </div>
    );
  }

  const bubbleStyle = isUser
    ? {
        maxWidth: "80%",
        backgroundColor: "var(--accent)",
        color: "#06231f",
        borderRadius: "14px 14px 4px 14px",
      }
    : isApproval
      ? {
          maxWidth: "85%",
          backgroundColor: "var(--bg-surface)",
          border: "1px solid var(--border-strong)",
          borderLeft: "3px solid var(--warn)",
          borderRadius: "14px",
          color: "var(--ink-primary)",
        }
      : isSystemError
        ? {
            maxWidth: "85%",
            backgroundColor: "var(--bg-surface)",
            border: "1px solid var(--border)",
            borderLeft: "3px solid var(--danger)",
            borderRadius: "14px 14px 14px 4px",
            color: "var(--ink-primary)",
          }
        : {
            maxWidth: "85%",
            backgroundColor: "var(--bg-surface)",
            border: "1px solid var(--border)",
            borderRadius: "14px 14px 14px 4px",
            color: "var(--ink-primary)",
          };

  if (isResolvedApproval) {
    const actions = Array.isArray(message.detail?.actions)
      ? (message.detail.actions as Array<Record<string, unknown>>)
      : [];
    return (
      <div
        data-testid={`bubble-${message.id}`}
        data-role={message.role}
        data-kind={message.kind}
        style={{ maxWidth: "85%" }}
      >
        <WorkTraceCard
          active={false}
          steps={[
            {
              kind: "approval",
              decision: approvalStatus,
              actions: actions.map((a) => ({
                name: typeof a.name === "string" ? a.name : undefined,
                args: a.args,
              })),
            },
          ]}
        />
      </div>
    );
  }

  return (
    <div
      className="group"
      data-testid={`bubble-${message.id}`}
      data-role={message.role}
      data-kind={message.kind}
    >
      {automationLabel && (
        <div
          data-testid="automation-badge"
          className="mb-1 inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[10.5px] font-medium"
          style={{
            backgroundColor: "var(--bg-subtle)",
            color: "var(--ink-muted)",
            border: "1px solid var(--border)",
          }}
        >
          <span>{t("chat.automationBadge")}:</span>
          <span>{automationLabel}</span>
        </div>
      )}
      {isSystemError ? (
        <>
          {timeline.length > 0 ? (
            <div className="mb-1.5" data-testid="failed-run-trace">
              <InterleavedTimeline active={false} blocks={timeline} />
            </div>
          ) : workTrace.length > 0 ? (
            <div className="mb-1.5" style={{ maxWidth: "85%" }} data-testid="failed-run-trace">
              <WorkTraceCard active={false} steps={workTrace} />
            </div>
          ) : null}
          <div className="mr-auto" style={bubbleStyle}>
            <div
              className="ovo-md px-4 py-2.5"
              onClick={handleDesktopMarkdownLinkClick}
              dangerouslySetInnerHTML={{ __html: renderMarkdown(message.content) }}
            />
            {toolImages.length > 0 && (
              <div
                data-testid="tool-result-images"
                className="flex flex-wrap gap-1.5 px-4 pb-2.5 pt-0.5"
              >
                {toolImages.map((image, index) => {
                  const label = image.title || t("chat.imagePreview");
                  return (
                    <button
                      key={`${image.dataUrl.slice(0, 32)}-${index}`}
                      type="button"
                      data-testid={`tool-result-image-${index}`}
                      aria-label={label}
                      title={image.title || image.url || label}
                      onClick={() => setLightboxImage(image)}
                      className="overflow-hidden rounded-lg"
                      style={{
                        border: "1px solid var(--border)",
                        backgroundColor: "var(--bg-subtle)",
                        padding: 0,
                        cursor: "zoom-in",
                      }}
                    >
                      <img
                        src={image.dataUrl}
                        alt={label}
                        loading="lazy"
                        className="block h-20 w-auto max-w-[180px] object-cover"
                      />
                    </button>
                  );
                })}
              </div>
            )}
          </div>
        </>
      ) : timeline.length > 0 ? (
        <InterleavedTimeline active={false} blocks={timeline} />
      ) : (
        <>
          {workTrace.length > 0 && (
            <div className="mb-1.5" style={{ maxWidth: "85%" }}>
              <WorkTraceCard active={false} steps={workTrace} />
            </div>
          )}
          <div className={isUser ? "ml-auto" : "mr-auto"} style={bubbleStyle}>
            {isApproval ? (
              <ApprovalMessageBody message={message} t={t} />
            ) : (
              <>
                <div
                  className={isUser ? "whitespace-pre-wrap px-4 py-2.5 text-sm" : "ovo-md px-4 py-2.5"}
                  onClick={isUser ? undefined : handleDesktopMarkdownLinkClick}
                  {...(isUser
                    ? { children: message.content }
                    : { dangerouslySetInnerHTML: { __html: renderMarkdown(message.content) } })}
                />
                {toolImages.length > 0 && (
                  <div
                    data-testid="tool-result-images"
                    className="flex flex-wrap gap-1.5 px-4 pb-2.5 pt-0.5"
                  >
                    {toolImages.map((image, index) => {
                      const label = image.title || t("chat.imagePreview");
                      return (
                        <button
                          key={`${image.dataUrl.slice(0, 32)}-${index}`}
                          type="button"
                          data-testid={`tool-result-image-${index}`}
                          aria-label={label}
                          title={image.title || image.url || label}
                          onClick={() => setLightboxImage(image)}
                          className="overflow-hidden rounded-lg"
                          style={{
                            border: "1px solid var(--border)",
                            backgroundColor: "var(--bg-subtle)",
                            padding: 0,
                            cursor: "zoom-in",
                          }}
                        >
                          <img
                            src={image.dataUrl}
                            alt={label}
                            loading="lazy"
                            className="block h-20 w-auto max-w-[180px] object-cover"
                          />
                        </button>
                      );
                    })}
                  </div>
                )}
              </>
            )}
          </div>
        </>
      )}
      {isUser && message.kind === "message" && onRewind && (
        <div className="mt-1 flex justify-end gap-1">
          {confirmingRewind ? (
            <>
              <button
                type="button"
                data-testid={`confirm-rewind-msg-${message.id}`}
                onClick={() => {
                  setConfirmingRewind(false);
                  void onRewind(message.id);
                }}
                className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-medium"
                style={{ backgroundColor: "var(--danger-soft)", color: "var(--danger)" }}
              >
                <IconCheck size={11} />
                {t("chat.confirmRewind")}
              </button>
              <button
                type="button"
                onClick={() => setConfirmingRewind(false)}
                aria-label={t("common.cancel")}
                className="rounded p-0.5"
                style={{ color: "var(--ink-muted)" }}
              >
                <IconClose size={11} />
              </button>
            </>
          ) : (
            <button
              type="button"
              data-testid={`rewind-msg-${message.id}`}
              onClick={() => setConfirmingRewind(true)}
              className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] opacity-0 transition-opacity group-hover:opacity-100 focus:opacity-100"
              style={{ color: "var(--ink-muted)" }}
            >
              <IconRefresh size={11} />
              {t("chat.rewind")}
            </button>
          )}
        </div>
      )}
      {hasArtifacts && onOpenArtifact && (
        <button
          type="button"
          className="mt-1 inline-flex items-center gap-1 text-xs"
          style={{ color: "var(--accent-ink)", background: "transparent", border: "none", cursor: "pointer", padding: 0 }}
          onClick={() => onOpenArtifact(message.content)}
        >
          <IconChevronRight size={12} />
          {t("chat.artifacts")}
        </button>
      )}
      {lightboxImage && (
        <div
          data-testid="image-lightbox"
          role="dialog"
          aria-modal="true"
          aria-label={lightboxImage.title || t("chat.imagePreview")}
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/80 p-4"
          onClick={(event) => {
            if (event.target === event.currentTarget) setLightboxImage(null);
          }}
        >
          <div className="relative max-h-full max-w-full">
            <img
              src={lightboxImage.dataUrl}
              alt={lightboxImage.title || t("chat.imagePreview")}
              className="max-h-[85vh] max-w-[90vw] rounded-lg object-contain shadow-2xl"
            />
            <button
              type="button"
              data-testid="image-lightbox-close"
              aria-label={t("chat.closeImagePreview")}
              title={t("chat.closeImagePreview")}
              onClick={() => setLightboxImage(null)}
              className="absolute right-1 top-1 rounded-full bg-black/60 px-2 py-0.5 text-xs text-white"
            >
              ✕
            </button>
          </div>
        </div>
      )}
    </div>
  );
});

function ApprovalMessageBody({
  message,
  t,
}: {
  message: Message;
  t: (key: string) => string;
}) {
  const status = typeof message.detail?.status === "string" ? message.detail.status : "pending";
  const summary =
    message.content && message.content !== "Approval required" ? message.content : null;
  const actions = Array.isArray(message.detail?.actions)
    ? (message.detail.actions as Array<Record<string, unknown>>)
    : [];

  return (
    <div className="space-y-2 px-4 py-3">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-[13px] font-semibold">{t("approval.title")}</span>
        {renderApprovalStatusBadge(status, t)}
      </div>
      {summary && (
        <div className="text-xs" style={{ color: "var(--ink-secondary)" }}>
          {summary}
        </div>
      )}
      {actions.length > 0 && (
        <ul className="space-y-1.5 text-sm">
          {actions.map((action, index) => {
            const summary = actionSummary(action);
            return (
              <li key={index}>
                <div className="flex min-w-0 items-center gap-1.5">
                  <span className="shrink-0 font-mono text-xs font-semibold">{String(action.name ?? "tool")}</span>
                  {summary && (
                    <span className="min-w-0 truncate font-mono text-[11px]" style={{ color: "var(--ink-muted)" }}>
                      {summary}
                    </span>
                  )}
                </div>
                <details className="mt-0.5">
                <summary
                  className="cursor-pointer select-none text-[11px]"
                  style={{ color: "var(--ink-muted)" }}
                >
                  {t("approval.rawArgs")}
                </summary>
                <pre
                  className="mt-1 overflow-x-auto rounded-lg p-2 text-[11px]"
                  style={{
                    backgroundColor: "var(--code-bg)",
                    border: "1px solid var(--border)",
                    color: "var(--code-ink)",
                  }}
                >
                  {JSON.stringify(omitToolCallId(action), null, 2)}
                </pre>
              </details>
            </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}

function renderApprovalStatusBadge(status: string, t: (key: string) => string) {
  const key =
    status === "approve"
      ? "approve"
      : status === "reject"
        ? "reject"
        : status === "respond"
          ? "respond"
          : status === "edit"
            ? "edit"
            : "pending";
  const tone =
    key === "approve"
      ? { backgroundColor: "var(--ok-soft)", color: "var(--ok)" }
      : key === "reject"
        ? { backgroundColor: "var(--danger-soft)", color: "var(--danger)" }
        : { backgroundColor: "var(--warn-soft)", color: "var(--warn)" };
  return (
    <span className="ovo-badge" style={tone}>
      {t(`approval.status.${key}`)}
    </span>
  );
}

function omitToolCallId(action: Record<string, unknown>): Record<string, unknown> {
  const { tool_call_id: _omit, ...rest } = action;
  return rest;
}

/** The live streaming bubble (token deltas accumulate here). */
export const StreamingBubble = memo(function StreamingBubble({ text }: { text: string }) {
  if (!text) return null;
  return (
    <div data-testid="streaming-bubble">
      <div
        className="mr-auto"
        style={{
          maxWidth: "85%",
          backgroundColor: "var(--bg-surface)",
          border: "1px solid var(--border)",
          borderRadius: "14px 14px 14px 4px",
        }}
      >
        <div className="ovo-md whitespace-pre-wrap px-4 py-2.5" data-testid="streaming-text" style={{ color: "var(--ink-primary)" }}>
          {text}
        </div>
        <span
          className="mb-2 ml-4 inline-block h-1.5 w-1.5 animate-pulse rounded-full"
          style={{ backgroundColor: "var(--accent)" }}
        />
      </div>
    </div>
  );
});