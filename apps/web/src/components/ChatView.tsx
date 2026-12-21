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
 *
 * Step 6 additions: IME-safe Enter submit, draft preservation on send
 * failure, attachment upload chips, the pending-message queue bar with
 * Interrupt/Edit, a Stop control while streaming, and a bottom-left model
 * picker + thinking-variant selector (org / personal providers).
 */

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ChangeEvent,
  type KeyboardEvent,
  type UIEvent,
  type WheelEvent,
} from "react";

import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import type {
  Approval,
  AttachmentOut,
  AvailableModelsResponse,
  Device,
  ModelCatalogProvider,
  PendingMessage,
  SendMessageOptions,
} from "../lib/types";
import { ApprovalCard } from "./ApprovalCard";
import { DeviceStatus } from "./DeviceStatus";
import { IconPaperclip, IconSend, IconSpark, IconStop } from "./Icons";
import { MessageBubble, StreamingBubble } from "./MessageBubble";

const BOTTOM_THRESHOLD_PX = 48;
const MODEL_CHOICE_KEY = "ovo-model-choice";

interface ModelChoice {
  connectionId: string;
  scope: "org" | "personal";
  modelName: string;
}

export function ChatView({
  teamId,
  isPersonalTeam,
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
  pendingMessages,
  onInterruptPending,
  onWithdrawPending,
  onInterruptRun,
}: {
  /** Enables model listing + attachment uploads; omitted in unit tests. */
  teamId?: string | null;
  /** Personal-space sessions default to a personal model, orgs to an org model. */
  isPersonalTeam?: boolean;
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
  /** Resolves `false` on failure so the draft can be restored. */
  onSend: (content: string, options?: SendMessageOptions) => Promise<boolean> | boolean | void;
  onDecision: (decision: string, message?: string) => Promise<void> | void;
  onOpenArtifact?: (content: string) => void;
  devices?: Device[];
  /** QA P1-4: render 422/429/run.failed as a dismissible banner. */
  error?: string | null;
  onDismissError?: () => void;
  pendingMessages?: PendingMessage[];
  onInterruptPending?: (pendingId: string) => Promise<void> | void;
  onWithdrawPending?: (pendingId: string) => Promise<string | null> | string | null;
  onInterruptRun?: () => Promise<void> | void;
}) {
  const { t } = useI18n();
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [pinned, setPinned] = useState(true);
  const [draft, setDraft] = useState("");
  const [attachments, setAttachments] = useState<AttachmentOut[]>([]);
  const [uploadError, setUploadError] = useState<string | null>(null);

  // -- model picker state -------------------------------------------------------
  const [availableModels, setAvailableModels] = useState<AvailableModelsResponse | null>(null);
  const [catalogProviders, setCatalogProviders] = useState<ModelCatalogProvider[]>([]);
  const [modelsChecked, setModelsChecked] = useState(false);
  const [selected, setSelected] = useState<ModelChoice | null>(null);
  const [variant, setVariant] = useState("");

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

  // Load available models + catalog (guarded: unmocked environments simply
  // hide the picker; unit tests never pass `teamId`, so no fetch happens).
  useEffect(() => {
    if (!teamId) return;
    let cancelled = false;
    const load = async () => {
      try {
        if (typeof api.getAvailableModels === "function") {
          const models = await api.getAvailableModels(teamId);
          if (!cancelled && models) setAvailableModels(models);
        }
      } catch {
        // Non-fatal: the picker stays hidden.
      }
      try {
        if (typeof api.getModelCatalog === "function") {
          const catalog = await api.getModelCatalog();
          const providers = Array.isArray(catalog?.providers) ? catalog.providers : [];
          if (!cancelled) setCatalogProviders(providers);
        }
      } catch {
        // Non-fatal: variant levels fall back to the default ladder.
      }
      if (!cancelled) setModelsChecked(true);
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, [teamId]);

  const orgConnections = useMemo(
    () => availableModels?.org ?? [],
    [availableModels],
  );
  const personalConnections = useMemo(
    () => availableModels?.personal ?? [],
    [availableModels],
  );
  const allConnections = useMemo(
    () => [...orgConnections, ...personalConnections],
    [orgConnections, personalConnections],
  );

  // Default selection: org sessions prefer an ORG model, personal/DM sessions
  // prefer a PERSONAL model; a persisted manual choice wins when it still
  // exists.
  useEffect(() => {
    if (selected || !availableModels) return;
    const preferOrg = isPersonalTeam !== true;
    const primary = preferOrg ? orgConnections : personalConnections;
    const secondary = preferOrg ? personalConnections : orgConnections;
    const candidates = primary.length > 0 ? primary : secondary;
    if (candidates.length === 0) return;

    let storedId: string | null = null;
    let storedModel: string | null = null;
    try {
      const raw = localStorage.getItem(MODEL_CHOICE_KEY);
      if (raw) {
        const parts = raw.split("|");
        storedId = parts[1] ?? null;
        storedModel = parts[2] ?? null;
      }
    } catch {
      // Storage unavailable — fall back to the default choice.
    }
    const stored = allConnections.find((connection) => connection.id === storedId);
    const chosen = stored ?? candidates[0];
    setSelected({
      connectionId: chosen.id,
      scope: orgConnections.some((connection) => connection.id === chosen.id)
        ? "org"
        : "personal",
      modelName:
        stored && storedModel ? storedModel : (chosen.default_model ?? ""),
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [availableModels, selected, isPersonalTeam]);

  const changeModel = useCallback(
    (connectionId: string) => {
      const connection = allConnections.find((item) => item.id === connectionId);
      if (!connection) return;
      const scope: "org" | "personal" = orgConnections.some(
        (item) => item.id === connectionId,
      )
        ? "org"
        : "personal";
      const next: ModelChoice = {
        connectionId,
        scope,
        modelName: connection.default_model ?? "",
      };
      setSelected(next);
      setVariant("");
      try {
        localStorage.setItem(MODEL_CHOICE_KEY, `${scope}|${connectionId}|${next.modelName}`);
      } catch {
        // Non-fatal: the choice simply won't persist across reloads.
      }
    },
    [allConnections, orgConnections],
  );

  // Reasoning variants: only when the selected model actually supports them.
  const selectedSpec = useMemo(() => {
    if (!selected) return null;
    const connection = allConnections.find((item) => item.id === selected.connectionId);
    if (!connection) return null;
    const provider = catalogProviders.find(
      (item) => item.id === connection.provider || item.label === connection.provider,
    );
    const wanted = selected.modelName || connection.default_model || "";
    return provider?.models.find((model) => model.id === wanted || model.name === wanted) ?? null;
  }, [selected, allConnections, catalogProviders]);

  const variantLevels =
    selectedSpec?.reasoning_output === true
      ? selectedSpec.reasoning_effort_levels?.length
        ? selectedSpec.reasoning_effort_levels
        : ["low", "medium", "high"]
      : null;

  const modelsUnavailable =
    modelsChecked &&
    availableModels !== null &&
    orgConnections.length === 0 &&
    personalConnections.length === 0;

  const buildOptions = useCallback((): SendMessageOptions => {
    const options: SendMessageOptions = {};
    if (selected?.connectionId) options.connection_id = selected.connectionId;
    if (selected?.modelName) options.model_name = selected.modelName;
    if (variant) options.variant = variant;
    if (attachments.length > 0) {
      options.attachments = attachments.map(
        (attachment) => attachment.relative_path || attachment.path,
      );
    }
    return options;
  }, [selected, variant, attachments]);

  const submit = useCallback(async () => {
    const content = draft.trim();
    if (!content) return;
    const snapshotAttachments = attachments;
    const options = buildOptions();
    setDraft("");
    setAttachments([]);
    setPinned(true);
    const result = await onSend(content, options);
    if (result === false) {
      // PRESERVE the user's draft on failure (e.g. a 422) — never eat text.
      setDraft(content);
      setAttachments(snapshotAttachments);
    }
  }, [draft, attachments, buildOptions, onSend]);

  // IME-safe Enter: composing keystrokes (中文/日本語 pinyin etc.) must never
  // submit mid-composition.
  const handleKeyDown = useCallback(
    (event: KeyboardEvent<HTMLTextAreaElement>) => {
      if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
        event.preventDefault();
        void submit();
      }
    },
    [submit],
  );

  // -- attachments ---------------------------------------------------------------
  const pickFiles = useCallback(
    (event: ChangeEvent<HTMLInputElement>) => {
      const files = Array.from(event.target.files ?? []);
      event.target.value = ""; // allow re-picking the same file
      if (!teamId || files.length === 0) return;
      setUploadError(null);
      const upload = async () => {
        for (const file of files) {
          try {
            const out = await api.uploadAttachment(teamId, file);
            setAttachments((current) => [...current, out]);
          } catch (err) {
            setUploadError(err instanceof Error ? err.message : t("chat.uploadFailed"));
          }
        }
      };
      void upload();
    },
    [teamId, t],
  );

  const removeAttachment = useCallback((index: number) => {
    setAttachments((current) => current.filter((_, position) => position !== index));
  }, []);

  // -- pending queue ---------------------------------------------------------------
  const withdrawToDraft = useCallback(
    async (pendingId: string) => {
      const text = await onWithdrawPending?.(pendingId);
      if (typeof text === "string" && text) setDraft(text);
    },
    [onWithdrawPending],
  );

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="chat-view">
      {error && (
        <div
          role="alert"
          data-testid="chat-error-banner"
          className="flex items-start gap-2 px-4 py-2 text-[13px]"
          style={{
            backgroundColor: "var(--danger-soft)",
            borderBottom: "1px solid var(--border)",
            color: "var(--danger)",
          }}
        >
          <span className="min-w-0 flex-1 break-words">{error}</span>
          {onDismissError && (
            <button
              type="button"
              data-testid="chat-error-dismiss"
              aria-label={t("chat.dismissError")}
              title={t("chat.dismissError")}
              onClick={onDismissError}
              className="ovo-btn-ghost shrink-0 text-xs"
              style={{ padding: "0.1rem 0.4rem" }}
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
        className="ovo-scroll flex-1 overflow-y-auto"
      >
        <div className="mx-auto w-full max-w-3xl space-y-3 px-4 py-4">
          {messages.length === 0 && !streaming.active && modelsUnavailable && (
            <div
              data-testid="chat-no-model"
              className="ovo-panel mx-auto max-w-md px-5 py-6 text-center"
            >
              <IconSpark size={22} style={{ color: "var(--accent-ink)" }} />
              <div className="mt-2 text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
                {t("chat.noModelTitle")}
              </div>
              <p className="mt-1 text-xs" style={{ color: "var(--ink-secondary)" }}>
                {t("chat.noModelBody")}
              </p>
              <a
                href="#/settings"
                data-testid="chat-no-model-cta"
                className="ovo-btn-primary mt-3 text-xs no-underline"
              >
                {t("chat.noModelCta")}
              </a>
            </div>
          )}
          {messages.length === 0 && !streaming.active && !modelsUnavailable && (
            <div
              data-testid="chat-empty"
              className="mx-auto max-w-md py-10 text-center text-[13px]"
              style={{ color: "var(--ink-muted)" }}
            >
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
            <div className="text-xs" data-testid="chat-thinking" style={{ color: "var(--ink-muted)" }}>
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
      </div>

      <div
        className="px-4 py-3"
        style={{ borderTop: "1px solid var(--border)", backgroundColor: "var(--bg-canvas)" }}
      >
        <div className="mx-auto w-full max-w-3xl">
          {pendingMessages && pendingMessages.length > 0 && (
            <div
              data-testid="chat-pending-bar"
              className="ovo-panel mb-2 px-3 py-2"
              style={{ borderLeft: "3px solid var(--accent)" }}
            >
              <div
                className="mb-1 text-[11px] font-semibold"
                style={{ color: "var(--ink-muted)" }}
              >
                {t("chat.pendingQueue")} ({pendingMessages.length})
              </div>
              {pendingMessages.map((pending) => (
                <div
                  key={pending.id}
                  data-testid={`pending-row-${pending.id}`}
                  className="flex items-center gap-2 py-0.5"
                >
                  <span
                    className="min-w-0 flex-1 truncate text-xs"
                    style={{ color: "var(--ink-secondary)" }}
                  >
                    {pending.content}
                  </span>
                  <button
                    type="button"
                    data-testid={`pending-edit-${pending.id}`}
                    onClick={() => void withdrawToDraft(pending.id)}
                    className="ovo-btn-ghost text-xs"
                    style={{ padding: "0.1rem 0.4rem" }}
                  >
                    {t("chat.edit")}
                  </button>
                  <button
                    type="button"
                    data-testid={`pending-interrupt-${pending.id}`}
                    onClick={() => void onInterruptPending?.(pending.id)}
                    className="ovo-btn-ghost text-xs"
                    style={{ padding: "0.1rem 0.4rem" }}
                  >
                    {t("chat.interrupt")}
                  </button>
                </div>
              ))}
            </div>
          )}

          {attachments.length > 0 && (
            <div className="mb-2 flex flex-wrap gap-1.5" data-testid="chat-attachments">
              {attachments.map((attachment, index) => (
                <span
                  key={`${attachment.path}-${index}`}
                  data-testid={`attachment-chip-${index}`}
                  className="ovo-badge"
                  style={{ maxWidth: "220px" }}
                >
                  <span className="truncate">{attachment.filename}</span>
                  <button
                    type="button"
                    aria-label={t("chat.removeAttachment")}
                    onClick={() => removeAttachment(index)}
                    className="ml-0.5 cursor-pointer"
                    style={{ background: "none", border: "none", color: "inherit", padding: 0 }}
                  >
                    ✕
                  </button>
                </span>
              ))}
            </div>
          )}
          {uploadError && (
            <div className="mb-2 text-xs" style={{ color: "var(--danger)" }} data-testid="chat-upload-error">
              {uploadError}
            </div>
          )}

          <form
            className="flex flex-col gap-2"
            onSubmit={(event) => {
              event.preventDefault();
              void submit();
            }}
          >
            <textarea
              data-testid="chat-composer"
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
              onKeyDown={handleKeyDown}
              placeholder={t("chat.placeholder")}
              aria-label={t("chat.placeholder")}
              rows={2}
              className="ovo-input resize-none"
            />
            <div className="flex flex-wrap items-center gap-2">
              {teamId && (
                <>
                  <button
                    type="button"
                    data-testid="chat-attach"
                    aria-label={t("chat.attach")}
                    title={t("chat.attach")}
                    onClick={() => fileInputRef.current?.click()}
                    className="ovo-btn-ghost"
                    style={{ padding: "0.35rem 0.5rem" }}
                  >
                    <IconPaperclip size={16} />
                  </button>
                  <input
                    ref={fileInputRef}
                    type="file"
                    multiple
                    data-testid="chat-file-input"
                    onChange={pickFiles}
                    className="hidden"
                  />
                </>
              )}

              {allConnections.length > 0 && (
                <label className="flex items-center gap-1.5 text-xs" style={{ color: "var(--ink-muted)" }}>
                  <span className="sr-only">{t("chat.model")}</span>
                  <select
                    data-testid="chat-model"
                    aria-label={t("chat.model")}
                    value={selected?.connectionId ?? ""}
                    onChange={(event) => changeModel(event.target.value)}
                    className="ovo-input text-xs"
                    style={{ width: "auto", padding: "0.3rem 0.5rem" }}
                  >
                    <optgroup label={t("chat.orgConnections")}>
                      {orgConnections.map((connection) => (
                        <option key={connection.id} value={connection.id}>
                          {`${connection.name} · ${connection.provider}${connection.default_model ? `/${connection.default_model}` : ""}`}
                        </option>
                      ))}
                    </optgroup>
                    <optgroup label={t("chat.myConnections")}>
                      {personalConnections.map((connection) => (
                        <option key={connection.id} value={connection.id}>
                          {`${connection.name} · ${connection.provider}${connection.default_model ? `/${connection.default_model}` : ""}`}
                        </option>
                      ))}
                    </optgroup>
                  </select>
                </label>
              )}

              {variantLevels && variantLevels.length > 0 && (
                <label className="flex items-center gap-1.5 text-xs" style={{ color: "var(--ink-muted)" }}>
                  <span className="sr-only">{t("chat.thinkingVariant")}</span>
                  <select
                    data-testid="chat-variant"
                    aria-label={t("chat.thinkingVariant")}
                    value={variant}
                    onChange={(event) => setVariant(event.target.value)}
                    className="ovo-input text-xs"
                    style={{ width: "auto", padding: "0.3rem 0.5rem" }}
                  >
                    <option value="">{t("chat.variantOff")}</option>
                    {variantLevels.map((level) => (
                      <option key={level} value={level}>
                        {level}
                      </option>
                    ))}
                  </select>
                </label>
              )}

              <div className="ml-auto flex items-center gap-2">
                {streaming.active && onInterruptRun && (
                  <button
                    type="button"
                    data-testid="chat-stop"
                    onClick={() => void onInterruptRun()}
                    className="ovo-btn text-xs"
                  >
                    <IconStop size={14} />
                    {t("chat.stop")}
                  </button>
                )}
                <button
                  type="submit"
                  data-testid="chat-send"
                  disabled={!draft.trim()}
                  className="ovo-btn-primary"
                >
                  <IconSend size={14} />
                  {t("chat.send")}
                </button>
              </div>
            </div>
          </form>
          {devices && devices.length > 0 && (
            <div className="mt-2">
              <DeviceStatus devices={devices} />
            </div>
          )}
        </div>
      </div>
    </div>
  );
}