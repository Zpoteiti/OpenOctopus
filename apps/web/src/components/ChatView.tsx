/**
 * Chat view (v2.1) with STABLE, flicker-free scrolling and the unified
 * composer:
 *
 * - **Synchronous wheel-up intent capture** + auto-pin only while pinned
 *   (v1 lessons preserved).
 * - **Read-only mirror** for 3rd-party IM channels: when the active
 *   conversation carries a `channel_kind`, the composer is replaced by a calm
 *   banner ("Read-only mirror of {channel} — reply in that channel.").
 * - **Composer bottom action row**: LEFT — attach files, unified model picker
 *   (all orgs + personal, grouped by owner) with an Off/Low/Med/High reasoning
 *   selector when the model supports reasoning. RIGHT — per-message permission
 *   mode selector, circular context-usage ring (popover with manual compaction)
 *   and Send / Stop. The pending queue bar is preserved above the composer.
 *
 * Preserved testids: chat-view, chat-scroll, chat-composer, chat-send,
 * chat-error-banner, chat-error-dismiss, chat-thinking, chat-approval-slot,
 * chat-attach, chat-stop, chat-model, chat-variant, chat-pending-bar, …
 */

import {
  Suspense,
  lazy,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ChangeEvent,
  type KeyboardEvent,
  type ReactNode,
  type UIEvent,
  type WheelEvent,
} from "react";

import { api } from "../lib/api";
import {
  COBROWSER_CONTEXT_EVENT,
  COBROWSER_PENDING_CONTEXT_KEY,
  appendCoBrowserContext,
  buildBrowserContext,
  formatCoBrowserContext,
} from "../lib/cobrowserContext";
import { getDesktopApi, type CoBrowserContextPayloadOut } from "../lib/desktop";
import { useI18n } from "../lib/i18n";
import {
  buildModelPickerGroups,
  modelsForConnection as expandConnectionModels,
} from "../lib/modelPicker";
import { ModelPicker } from "./ModelPicker";
import {
  OnboardingSoulCard,
  type OnboardingSoulValues,
} from "./OnboardingSoulCard";
import { VoiceBar } from "./VoiceBar";
import type {
  ActiveSideQuest,
  Approval,
  AttachmentOut,
  AvailableModelsResponse,
  ContextUsageOut,
  Device,
  ModelCatalogProvider,
  ModelConnection,
  PendingMessage,
  PermissionMode,
  SendMessageOptions,
  SkillItem,
  TimelineBlock,
  WorkTraceStep,
} from "../lib/types";
import { useAuth } from "../state/auth";
import { ApprovalCard } from "./ApprovalCard";
import {
  IconChat,
  IconCompact,
  IconMic,
  IconPaperclip,
  IconPhone,
  IconRefresh,
  IconSend,
  IconSkill,
  IconSpark,
  IconStop,
} from "./Icons";
import { MessageBubble, StreamingBubble } from "./MessageBubble";
import { InterleavedTimeline, WorkTraceCard } from "./WorkTraceCard";

const BOTTOM_THRESHOLD_PX = 48;
const MODEL_CHOICE_KEY = "ovo-model-choice";

const RealtimeCallPanel = lazy(() =>
  import("./RealtimeCallPanel").then((module) => ({ default: module.RealtimeCallPanel })),
);

interface ModelChoice {
  connectionId: string;
  scope: "org" | "personal";
  modelName: string;
}

interface ChatMessage {
  id: string;
  role: string;
  kind: string;
  content: string;
  detail: Record<string, unknown> | null;
}

interface SlashPaletteItem {
  name: string;
  insert: string;
  description: string;
  kind: "command" | "skill";
  aliases: string[];
  icon: ReactNode;
}

function normalizePermissionMode(value: string | null | undefined): PermissionMode | null {
  return value === "read_only" || value === "request_review" || value === "turbo"
    ? value
    : null;
}

export function ChatView({
  teamId,
  sessionId,
  isPersonalTeam,
  channelKind,
  initialPrompt,
  messagesLoading = false,
  isMainSession = false,
  onReloadMessages,
  onOnboardingTurnStarted,
  messages,
  streaming,
  approval,
  approvalBusy,
  onSend,
  onDecision,
  onOpenArtifact,
  devices: _devices,
  error,
  onDismissError,
  pendingMessages,
  onInterruptPending,
  onWithdrawPending,
  onInterruptRun,
  onNewTopic,
  onSideQuest,
  onRewind,
  activeSideQuest,
  onDismissSideQuest,
  onOpenSideQuest,
}: {
  /** Enables model listing + attachment uploads; omitted in unit tests. */
  teamId?: string | null;
  /** Active session — powers the context-usage ring (graceful when absent). */
  sessionId?: string | null;
  /** Personal-space sessions default to a personal model, orgs to an org model. */
  isPersonalTeam?: boolean;
  /** Non-empty for 3rd-party IM channels (wechat / discord / telegram / …). */
  channelKind?: string | null;
  /** Pre-fills the composer draft once (Automations webhook CTA -> ?prompt=). */
  initialPrompt?: string;
  /** True while the active session's history has not arrived yet. */
  messagesLoading?: boolean;
  /** Enables first-time main-chat onboarding. */
  isMainSession?: boolean;
  onReloadMessages?: () => Promise<void> | void;
  onOnboardingTurnStarted?: () => void;
  messages: ChatMessage[];
  streaming: {
    active: boolean;
    text: string;
    trace?: WorkTraceStep[];
    timeline?: TimelineBlock[];
  };
  approval: Approval | null;
  approvalBusy?: boolean;
  /** Resolves `false` on failure so the draft can be restored. */
  onSend: (content: string, options?: SendMessageOptions) => Promise<boolean> | boolean | void;
  onDecision: (
    decision: string,
    message?: string,
    secrets?: Record<string, string>,
  ) => Promise<void> | void;
  onOpenArtifact?: (content: string) => void;
  devices?: Device[];
  /** QA P1-4: render 422/429/run.failed as a dismissible banner. */
  error?: string | null;
  onDismissError?: () => void;
  pendingMessages?: PendingMessage[];
  onInterruptPending?: (pendingId: string) => Promise<void> | void;
  onWithdrawPending?: (pendingId: string) => Promise<string | null> | string | null;
  onInterruptRun?: () => Promise<void> | void;
  onNewTopic?: (label?: string) => Promise<boolean> | boolean | void;
  onSideQuest?: (
    content: string,
    options?: SendMessageOptions,
  ) => Promise<boolean> | boolean | void;
  onRewind?: (messageId: string) => Promise<string | null> | string | null;
  activeSideQuest?: ActiveSideQuest | null;
  onDismissSideQuest?: () => void;
  onOpenSideQuest?: (teamId: string, sessionId: string) => void;
}) {
  const { t, locale } = useI18n();
  const { user, refreshMe } = useAuth();
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const ringWrapperRef = useRef<HTMLDivElement | null>(null);
  const composerRef = useRef<HTMLTextAreaElement | null>(null);
  const processedContexts = useRef(new WeakSet<object>());
  const [pinned, setPinned] = useState(true);
  const [draft, setDraft] = useState("");
  const [attachments, setAttachments] = useState<AttachmentOut[]>([]);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [callOpen, setCallOpen] = useState(false);
  const [voiceOpen, setVoiceOpen] = useState(false);
  const [skills, setSkills] = useState<SkillItem[]>([]);
  const [slashActiveIndex, setSlashActiveIndex] = useState(0);
  const [slashDismissedDraft, setSlashDismissedDraft] = useState<string | null>(null);

  // -- first-time main-chat onboarding ------------------------------------------
  const [stagedOnboarding, setStagedOnboarding] = useState<{
    teamId: string;
    sessionId: string;
    messages: ChatMessage[];
  } | null>(null);
  const [onboardingStage, setOnboardingStage] = useState(0);
  const [onboardingStartState, setOnboardingStartState] = useState<
    "idle" | "starting" | "started" | "unavailable"
  >("idle");
  const [onboardingDismissed, setOnboardingDismissed] = useState(false);
  const [onboardingSubmitting, setOnboardingSubmitting] = useState(false);
  const onboardingRequestedForRef = useRef<string | null>(null);
  const onboardingTimersRef = useRef<number[]>([]);
  const sessionKey = `${teamId ?? ""}:${sessionId ?? ""}`;
  const sessionKeyRef = useRef(sessionKey);
  sessionKeyRef.current = sessionKey;
  const onReloadMessagesRef = useRef(onReloadMessages);
  onReloadMessagesRef.current = onReloadMessages;
  const onOnboardingTurnStartedRef = useRef(onOnboardingTurnStarted);
  onOnboardingTurnStartedRef.current = onOnboardingTurnStarted;

  // Load skills once for the `/` command palette (best-effort: unmocked
  // environments simply show the built-in commands).
  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      try {
        const list = await api.listSkills();
        if (!cancelled && Array.isArray(list)) setSkills(list);
      } catch {
        // Non-fatal: the palette falls back to built-in commands.
      }
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, []);

  // Pending `ask_ovo_brain` tool-call resolvers (wait for the next assistant reply).
  const pendingBrainRef = useRef<
    Array<{
      baseline: Set<string>;
      finish: (text: string) => void;
      timer: number;
    }>
  >([]);
  const messagesRef = useRef(messages);
  messagesRef.current = messages;

  const readonlyChannel = Boolean(channelKind && channelKind.trim().length > 0);

  const stagedOnboardingMessages = useMemo(() => {
    if (
      !stagedOnboarding ||
      stagedOnboarding.sessionId !== sessionId ||
      stagedOnboarding.teamId !== teamId
    ) {
      return [] as ChatMessage[];
    }
    return stagedOnboarding.messages;
  }, [stagedOnboarding, sessionId, teamId]);

  const stagedIds = useMemo(
    () => new Set(stagedOnboardingMessages.map((message) => message.id)),
    [stagedOnboardingMessages],
  );

  const hasUserMessage = messages.some((message) => message.role === "user");
  const awaitingSoulInMessages =
    !hasUserMessage &&
    messages.some(
      (message) =>
        message.detail?.onboarding === true &&
        message.detail?.stage === "greeting_2" &&
        message.detail?.awaiting_soul === true,
    );

  const stagedActive = stagedOnboardingMessages.length > 0 && !onboardingDismissed;
  const stagedVisible = useMemo(() => {
    if (!stagedActive) return [] as ChatMessage[];
    const count =
      onboardingStage <= 1
        ? 1
        : onboardingStage === 2
          ? 2
          : stagedOnboardingMessages.length;
    return stagedOnboardingMessages.slice(
      0,
      Math.min(count, stagedOnboardingMessages.length),
    );
  }, [stagedActive, onboardingStage, stagedOnboardingMessages]);

  const combinedMessages = useMemo(() => {
    if (!stagedActive) return messages;
    const base = messages.filter((message) => !stagedIds.has(message.id));
    return [...base, ...stagedVisible];
  }, [messages, stagedActive, stagedIds, stagedVisible]);

  const onboardingStartable =
    Boolean(isMainSession) &&
    !readonlyChannel &&
    !streaming.active &&
    !messagesLoading &&
    messages.length === 0 &&
    Boolean(teamId) &&
    Boolean(sessionId) &&
    typeof api.startSessionOnboarding === "function" &&
    !onboardingDismissed;

  const onboardingStartInFlight =
    onboardingStartable &&
    (onboardingStartState === "idle" || onboardingStartState === "starting");

  const showChatLoading =
    !streaming.active &&
    messages.length === 0 &&
    stagedVisible.length === 0 &&
    (Boolean(messagesLoading) || onboardingStartInFlight);

  const awaitingSoulVisible =
    (stagedActive && onboardingStage >= 3) ||
    (awaitingSoulInMessages && !stagedActive);

  const showOnboardingCard =
    Boolean(isMainSession) &&
    !readonlyChannel &&
    !streaming.active &&
    !onboardingDismissed &&
    !hasUserMessage &&
    awaitingSoulVisible;

  const freshOnboardingConversation =
    combinedMessages.length > 0 &&
    combinedMessages.length <= 5 &&
    combinedMessages.every(
      (message) =>
        message.detail !== null &&
        typeof message.detail === "object" &&
        message.detail.onboarding === true,
    );

  const showStarterChips =
    Boolean(isMainSession) &&
    !readonlyChannel &&
    !streaming.active &&
    !showChatLoading &&
    !(stagedActive && onboardingStage < 3) &&
    (awaitingSoulVisible || freshOnboardingConversation);

  // Clear staged onboarding state when the selected session changes.
  useEffect(() => {
    for (const timer of onboardingTimersRef.current) window.clearTimeout(timer);
    onboardingTimersRef.current = [];
    setStagedOnboarding(null);
    setOnboardingStage(0);
    setOnboardingDismissed(false);
    setOnboardingSubmitting(false);
    setOnboardingStartState("idle");
  }, [teamId, sessionId]);

  useEffect(
    () => () => {
      for (const timer of onboardingTimersRef.current) window.clearTimeout(timer);
      onboardingTimersRef.current = [];
    },
    [],
  );

  // First empty main-chat visit seeds the onboarding greetings once per session.
  useEffect(() => {
    if (!onboardingStartable || !teamId || !sessionId) return;
    if (onboardingRequestedForRef.current === sessionId) return;
    onboardingRequestedForRef.current = sessionId;
    setOnboardingStartState("starting");
    const targetKey = sessionKey;
    const targetTeamId = teamId;
    const targetSessionId = sessionId;
    const targetLocale = locale;
    void (async () => {
      try {
        const res = await api.startSessionOnboarding(
          targetTeamId,
          targetSessionId,
          targetLocale,
        );
        if (sessionKeyRef.current !== targetKey) return;
        if (
          res?.started &&
          res.awaiting_soul &&
          Array.isArray(res.messages) &&
          res.messages.length > 0
        ) {
          const created: ChatMessage[] = res.messages.map((message) => ({
            id: message.id,
            role: message.role,
            kind: message.kind,
            content: message.content,
            detail: message.detail ?? null,
          }));
          setOnboardingStartState("started");
          setStagedOnboarding({
            teamId: targetTeamId,
            sessionId: targetSessionId,
            messages: created,
          });
          setOnboardingStage(1);
          const timers: number[] = [];
          timers.push(
            window.setTimeout(() => {
              if (sessionKeyRef.current !== targetKey) return;
              setOnboardingStage(2);
            }, 650),
          );
          timers.push(
            window.setTimeout(() => {
              if (sessionKeyRef.current !== targetKey) return;
              setOnboardingStage(3);
              void onReloadMessagesRef.current?.();
            }, 1000),
          );
          onboardingTimersRef.current = timers;
        } else {
          setOnboardingStartState("started");
          if (res?.awaiting_soul) void onReloadMessagesRef.current?.();
        }
      } catch {
        if (sessionKeyRef.current !== targetKey) return;
        setOnboardingStartState("unavailable");
      }
    })();
  }, [onboardingStartable, teamId, sessionId, locale, sessionKey]);

  // -- model picker state -------------------------------------------------------
  const [availableModels, setAvailableModels] = useState<AvailableModelsResponse | null>(null);
  const [catalogProviders, setCatalogProviders] = useState<ModelCatalogProvider[]>([]);
  const [modelsChecked, setModelsChecked] = useState(false);
  const [selected, setSelected] = useState<ModelChoice | null>(null);
  const [variant, setVariant] = useState("");

  // -- per-message permission mode (v2.1) & per-session memory (PR B) -----------
  const userDefaultMode = normalizePermissionMode(user?.default_permission_mode);
  const [permissionMode, setPermissionMode] = useState<PermissionMode>(
    userDefaultMode ?? "request_review",
  );
  const permissionTouched = useRef(false);
  const [sessionModelLoaded, setSessionModelLoaded] = useState(false);
  const [favoriteModels, setFavoriteModels] = useState<string[]>(() => {
    try {
      const raw = localStorage.getItem("ovo.favorite_models.v1");
      const parsed: unknown = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed)
        ? parsed.filter((item): item is string => typeof item === "string")
        : [];
    } catch {
      return [];
    }
  });
  const favoritesMigrated = useRef(false);

  // Sync favorite models with backend User.favorite_models (one-time legacy migration).
  useEffect(() => {
    if (!user) return;
    const serverFavs = Array.isArray(user.favorite_models) ? user.favorite_models : [];
    if (serverFavs.length > 0) {
      setFavoriteModels(serverFavs);
      favoritesMigrated.current = true;
      return;
    }
    if (favoritesMigrated.current) return;
    favoritesMigrated.current = true;
    let legacy: string[] = [];
    try {
      const raw = localStorage.getItem("ovo.favorite_models.v1");
      const parsed: unknown = raw ? JSON.parse(raw) : [];
      if (Array.isArray(parsed)) {
        legacy = parsed.filter((item): item is string => typeof item === "string");
      }
    } catch {
      legacy = [];
    }
    if (legacy.length > 0) {
      setFavoriteModels(legacy);
      void api
        .updateMyPreferences({ favorite_models: legacy })
        .then(() => refreshMe().catch(() => undefined))
        .catch(() => undefined);
    }
  }, [user, refreshMe]);

  const handleToggleFavorite = useCallback(
    (modelValue: string) => {
      setFavoriteModels((prev) => {
        const next = prev.includes(modelValue)
          ? prev.filter((item) => item !== modelValue)
          : [...prev, modelValue];
        try {
          localStorage.setItem("ovo.favorite_models.v1", JSON.stringify(next));
        } catch {
          // Storage unavailable — backend remains authoritative.
        }
        if (user) {
          void api
            .updateMyPreferences({ favorite_models: next })
            .then(() => refreshMe().catch(() => undefined))
            .catch(() => undefined);
        }
        return next;
      });
    },
    [user, refreshMe],
  );

  // Reset per-session choice when switching sessions, then hydrate from backend.
  useEffect(() => {
    permissionTouched.current = false;
    setSessionModelLoaded(false);
    setSelected(null);
    setVariant("");
    setPermissionMode(userDefaultMode ?? "request_review");
    if (!teamId || !sessionId) {
      setSessionModelLoaded(true);
      return;
    }
    let cancelled = false;
    void api
      .getSession(teamId, sessionId)
      .then((detail) => {
        if (cancelled) return;
        const savedPerm = normalizePermissionMode(detail?.session_permission_mode);
        if (savedPerm && !permissionTouched.current) {
          setPermissionMode(savedPerm);
        }
        if (detail?.model_connection_id && detail?.model_name) {
          const scope: "org" | "personal" = orgConnections.some(
            (c) => c.id === detail.model_connection_id,
          )
            ? "org"
            : "personal";
          setSelected({
            connectionId: detail.model_connection_id,
            scope,
            modelName: detail.model_name,
          });
          setVariant(detail.model_variant ?? "");
        }
      })
      .catch(() => {
        // Non-fatal: fall back to user last-used / default selection.
      })
      .finally(() => {
        if (!cancelled) setSessionModelLoaded(true);
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [teamId, sessionId]);

  useEffect(() => {
    // Seed from the personal default until the user flips it in the composer.
    if (permissionTouched.current || !userDefaultMode) return;
    setPermissionMode(userDefaultMode);
  }, [userDefaultMode]);

  // -- context usage ring (v2.1) --------------------------------------------------
  const [contextUsage, setContextUsage] = useState<ContextUsageOut | null>(null);
  const [ringOpen, setRingOpen] = useState(false);
  const [compacting, setCompacting] = useState(false);
  const [compactInstructions, setCompactInstructions] = useState("");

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
  const messageCount = combinedMessages.length;
  const streamingText = streaming.text;
  useEffect(() => {
    if (!pinned) return;
    const element = scrollRef.current;
    if (element) element.scrollTop = element.scrollHeight;
  }, [messageCount, streamingText, pinned, approval]);

  // Load available models across ALL orgs + personal providers, grouped by
  // owner (guarded: unmocked environments simply hide the picker).
  useEffect(() => {
    if (!teamId) return;
    let cancelled = false;
    const load = async () => {
      try {
        const models = await api.getAvailableModels();
        if (!cancelled && models) setAvailableModels(models);
      } catch {
        // Non-fatal: the picker stays hidden.
      }
      try {
        const catalog = await api.getModelCatalog();
        const providers = Array.isArray(catalog?.providers) ? catalog.providers : [];
        if (!cancelled) setCatalogProviders(providers);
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

  // Context usage: graceful by design — an unmocked endpoint keeps the ring
  // in its neutral "unknown" state instead of crashing.
  useEffect(() => {
    if (!teamId || !sessionId) return;
    let cancelled = false;
    const load = async () => {
      try {
        const usage = await api.getContextUsage(teamId, sessionId);
        if (!cancelled) setContextUsage(usage ?? null);
      } catch {
        if (!cancelled) setContextUsage(null);
      }
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, [teamId, sessionId, messageCount]);

  // `?prompt=` pre-fill (once per navigation target).
  useEffect(() => {
    if (initialPrompt) setDraft(initialPrompt);
  }, [initialPrompt]);

  // -- Co-Browser context hand-off ------------------------------------------------
  const appendContext = useCallback((payload: CoBrowserContextPayloadOut) => {
    if (!payload || typeof payload !== "object") return;
    if (payload.kind !== "page" && payload.kind !== "selection" && payload.kind !== "element") return;
    if (processedContexts.current.has(payload)) return;
    processedContexts.current.add(payload);
    const formatted = formatCoBrowserContext(payload);
    setDraft((current) => appendCoBrowserContext(current, formatted));
    composerRef.current?.focus();
  }, []);

  const consumePendingContext = useCallback((): boolean => {
    try {
      const raw = sessionStorage.getItem(COBROWSER_PENDING_CONTEXT_KEY);
      if (!raw) return false;
      sessionStorage.removeItem(COBROWSER_PENDING_CONTEXT_KEY);
      const parsed = JSON.parse(raw) as CoBrowserContextPayloadOut;
      appendContext(parsed);
      return true;
    } catch {
      // Malformed pending context: ignore and keep the composer clean.
      return false;
    }
  }, [appendContext]);

  useEffect(() => {
    consumePendingContext();
  }, [consumePendingContext]);

  useEffect(() => {
    const onCustom = (event: Event) => {
      if (consumePendingContext()) return;
      // Fallback when no pending context was stashed (e.g. storage blocked).
      const detail = (event as CustomEvent<CoBrowserContextPayloadOut>).detail;
      if (detail) appendContext(detail);
    };
    window.addEventListener(COBROWSER_CONTEXT_EVENT, onCustom);
    return () => {
      window.removeEventListener(COBROWSER_CONTEXT_EVENT, onCustom);
    };
  }, [appendContext, consumePendingContext]);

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

  const modelsForConnection = useCallback(
    (connection: ModelConnection) =>
      expandConnectionModels(connection, catalogProviders, { capability: "chat" }),
    [catalogProviders],
  );

  // Default selection: session override (already set above) > user's backend
  // last-used model > localStorage > org/personal first available.
  useEffect(() => {
    if (!sessionModelLoaded || selected || !availableModels) return;
    const preferOrg = isPersonalTeam !== true;
    const primary = preferOrg ? orgConnections : personalConnections;
    const secondary = preferOrg ? personalConnections : orgConnections;
    const candidates = primary.length > 0 ? primary : secondary;
    if (candidates.length === 0) return;

    let storedId: string | null = user?.last_model_connection_id ?? null;
    let storedModel: string | null = user?.last_model_name ?? null;
    const storedVariant: string | null = user?.last_model_variant ?? null;
    if (!storedId) {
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
    }
    const stored = allConnections.find((connection) => connection.id === storedId);
    const chosen = stored ?? candidates[0];
    const fallbackModel =
      chosen.default_model ?? modelsForConnection(chosen)[0]?.modelId ?? "";
    setSelected({
      connectionId: chosen.id,
      scope: orgConnections.some((connection) => connection.id === chosen.id)
        ? "org"
        : "personal",
      modelName: stored && storedModel ? storedModel : fallbackModel,
    });
    if (stored && storedVariant) {
      setVariant(storedVariant);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [availableModels, selected, isPersonalTeam, catalogProviders, sessionModelLoaded, user?.last_model_connection_id, user?.last_model_name, user?.last_model_variant]);

  const changeModel = useCallback(
    (encoded: string) => {
      const sepIndex = encoded.indexOf("::");
      const connectionId = sepIndex >= 0 ? encoded.slice(0, sepIndex) : encoded;
      const explicitModel = sepIndex >= 0 ? encoded.slice(sepIndex + 2) : null;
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
        modelName:
          explicitModel !== null
            ? explicitModel
            : (connection.default_model ?? modelsForConnection(connection)[0]?.modelId ?? ""),
      };
      setSelected(next);
      setVariant("");
      try {
        localStorage.setItem(MODEL_CHOICE_KEY, `${scope}|${connectionId}|${next.modelName}`);
      } catch {
        // Non-fatal: the choice simply won't persist across reloads.
      }
    },
    [allConnections, orgConnections, modelsForConnection],
  );

  const pickerLabels = useMemo(
    () => ({
      orgFallback: t("chat.orgConnections"),
      personalFallback: t("chat.myConnections"),
    }),
    [t],
  );

  // Unified picker grouping: aggregate connections sharing (scope, owner, label)
  // so multiple custom endpoints under the same provider label form one group.
  const modelGroups = useMemo(
    () =>
      buildModelPickerGroups(availableModels, catalogProviders, pickerLabels, {
        capability: "chat",
      }),
    [availableModels, catalogProviders, pickerLabels],
  );

  const hasSttModel = useMemo(
    () =>
      buildModelPickerGroups(availableModels, catalogProviders, pickerLabels, {
        capability: "stt",
      }).length > 0,
    [availableModels, catalogProviders, pickerLabels],
  );

  const hasRealtimeVoiceModel = useMemo(
    () =>
      buildModelPickerGroups(availableModels, catalogProviders, pickerLabels, {
        capability: "voice_realtime",
      }).length > 0,
    [availableModels, catalogProviders, pickerLabels],
  );

  // Reasoning variants: only when the selected model actually supports them.
  const selectedConnection = useMemo(
    () => allConnections.find((item) => item.id === selected?.connectionId) ?? null,
    [allConnections, selected],
  );
  const selectedSpec = useMemo(() => {
    if (!selectedConnection) return null;
    const provider = catalogProviders.find(
      (item) => item.id === selectedConnection.provider || item.label === selectedConnection.provider,
    );
    const wanted = selected?.modelName || selectedConnection.default_model || "";
    return provider?.models.find((model) => model.id === wanted || model.name === wanted) ?? null;
  }, [selected, selectedConnection, catalogProviders]);

  const supportsReasoning =
    Boolean(selectedConnection?.reasoning_effort_levels?.length) ||
    selectedSpec?.reasoning_output === true ||
    selectedConnection?.supports_reasoning === true;

  const variantLevels = selectedConnection?.reasoning_effort_levels?.length
    ? selectedConnection.reasoning_effort_levels
    : supportsReasoning
      ? selectedSpec?.reasoning_effort_levels?.length
        ? selectedSpec.reasoning_effort_levels
        : ["low", "medium", "high"]
      : null;

  const variantLabel = useCallback(
    (level: string) => {
      if (level === "none") return t("chat.variantNone");
      if (level === "minimal") return t("chat.variantMinimal");
      if (level === "low") return t("chat.variantLow");
      if (level === "medium" || level === "med") return t("chat.variantMed");
      if (level === "high") return t("chat.variantHigh");
      if (level === "xhigh") return t("chat.variantXHigh");
      if (level === "max") return t("chat.variantMax");
      if (level === "ultra") return t("chat.variantUltra");
      return level;
    },
    [t],
  );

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
    options.permission_mode = permissionMode;
    return options;
  }, [selected, variant, attachments, permissionMode]);

  const applyStarterPrompt = useCallback((prompt: string) => {
    setDraft(prompt);
    composerRef.current?.focus();
  }, []);

  const openSlashStarter = useCallback(() => {
    setSlashDismissedDraft(null);
    setSlashActiveIndex(0);
    setDraft("/");
    composerRef.current?.focus();
  }, []);

  const handleOnboardingSubmit = useCallback(
    async ({ assistantName, personaNotes, skipped }: OnboardingSoulValues) => {
      if (!teamId || !sessionId) return;
      setOnboardingSubmitting(true);
      try {
        const res = await api.completeSessionOnboarding(teamId, sessionId, {
          assistant_name: assistantName.trim() || null,
          persona_notes: personaNotes.trim() || null,
          skipped,
          locale,
          connection_id: selected?.connectionId ?? null,
          model_name: selected?.modelName ?? null,
          variant: variant || null,
          permission_mode: permissionMode,
        });
        setOnboardingDismissed(true);
        setStagedOnboarding(null);
        setOnboardingStage(0);
        for (const timer of onboardingTimersRef.current) window.clearTimeout(timer);
        onboardingTimersRef.current = [];
        if (res?.llm_triggered) onOnboardingTurnStartedRef.current?.();
        await onReloadMessagesRef.current?.();
      } catch {
        // Keep the card visible so the user can retry.
      } finally {
        setOnboardingSubmitting(false);
      }
    },
    [teamId, sessionId, locale, selected, variant, permissionMode],
  );

  const compactNow = useCallback(
    async (explicitInstructions?: string) => {
      if (!teamId || !sessionId) return;
      const focus = (explicitInstructions ?? compactInstructions).trim();
      setCompacting(true);
      try {
        await api.compactSession(teamId, sessionId, focus || undefined);
        if (explicitInstructions === undefined) setCompactInstructions("");
        const usage = await api.getContextUsage(teamId, sessionId);
        setContextUsage(usage ?? null);
      } catch {
        // Non-fatal: the popover stays open so the user can retry.
      } finally {
        setCompacting(false);
      }
    },
    [teamId, sessionId, compactInstructions],
  );

  const handleRewind = useCallback(
    async (messageId: string) => {
      if (!onRewind) return;
      const restored = await onRewind(messageId);
      if (typeof restored === "string" && restored) {
        setDraft(restored);
      }
      if (teamId && sessionId) {
        try {
          const usage = await api.getContextUsage(teamId, sessionId);
          setContextUsage(usage ?? null);
        } catch {
          // Non-fatal.
        }
      }
    },
    [onRewind, teamId, sessionId],
  );

  const submit = useCallback(async () => {
    const content = draft.trim();
    if (!content) return;
    const options = buildOptions();

    if (onSideQuest && /^\/btw\s+/i.test(content)) {
      const rest = content.replace(/^\/btw\s+/i, "").trim();
      if (rest) {
        setDraft("");
        const ok = await onSideQuest(rest, options);
        if (ok === false) setDraft(content);
        return;
      }
    }
    if (onNewTopic && (/^\/new$/i.test(content) || /^\/new\s+/i.test(content))) {
      const rest = content.replace(/^\/new\b/i, "").trim();
      setDraft("");
      const ok = await onNewTopic(rest || undefined);
      if (ok === false) setDraft(content);
      return;
    }
    if (
      teamId &&
      sessionId &&
      (/^\/compact$/i.test(content) || /^\/compact\s+/i.test(content))
    ) {
      const rest = content.replace(/^\/compact\b/i, "").trim();
      setDraft("");
      await compactNow(rest || undefined);
      return;
    }
    if (onRewind && /^\/(undo|rewind)$/i.test(content)) {
      const lastUser = [...messages]
        .reverse()
        .find(
          (m) =>
            m.role === "user" &&
            m.kind === "message" &&
            m.detail?.delivery !== "queued",
        );
      if (lastUser) {
        setDraft("");
        await handleRewind(lastUser.id);
        return;
      }
    }

    const snapshotAttachments = attachments;
    setDraft("");
    setAttachments([]);
    setPinned(true);
    let sendOptions = options;
    const desktopApi = getDesktopApi();
    if (desktopApi?.cobrowserState) {
      try {
        const browserState = await desktopApi.cobrowserState();
        const browserContext = buildBrowserContext(browserState);
        if (browserContext) {
          sendOptions = { ...options, browser_context: browserContext };
        }
      } catch {
        // Non-fatal: send the message without browser context.
      }
    }
    const result = await onSend(content, sendOptions);
    if (result === false) {
      // PRESERVE the user's draft on failure (e.g. a 422) — never eat text.
      setDraft(content);
      setAttachments(snapshotAttachments);
    }
  }, [
    draft,
    attachments,
    buildOptions,
    onSend,
    onSideQuest,
    onNewTopic,
    onRewind,
    teamId,
    sessionId,
    compactNow,
    messages,
    handleRewind,
  ]);

  // Submit arbitrary text (voice transcript / brain task) through the same path as Send.
  const submitText = useCallback(
    async (content: string): Promise<boolean> => {
      const trimmed = content.trim();
      if (!trimmed) return false;
      setPinned(true);
      const result = await onSend(trimmed, buildOptions());
      return result !== false;
    },
    [buildOptions, onSend],
  );

  // `ask_ovo_brain` bridge: submit a task into the active session and resolve
  // with the next assistant reply text so the realtime voice can speak it.
  const askBrain = useCallback(
    async (task: string): Promise<string> => {
      const trimmed = task.trim();
      if (!trimmed) return "Empty task.";
      const baseline = new Set(messagesRef.current.map((message) => message.id));
      const sent = await onSend(trimmed, buildOptions());
      if (sent === false) return "Failed to submit the task to OvO.";
      return await new Promise<string>((resolve) => {
        let settled = false;
        const finish = (text: string) => {
          if (settled) return;
          settled = true;
          resolve(text);
        };
        const timer = window.setTimeout(() => {
          pendingBrainRef.current = pendingBrainRef.current.filter(
            (entry) => entry.finish !== finish,
          );
          finish("Task submitted to OvO; the answer is still streaming in chat.");
        }, 30_000);
        pendingBrainRef.current.push({ baseline, finish, timer });
      });
    },
    [buildOptions, onSend],
  );

  useEffect(() => {
    if (pendingBrainRef.current.length === 0) return;
    const assistants = messages.filter(
      (message) => message.role === "assistant" && message.kind === "message",
    );
    for (const entry of [...pendingBrainRef.current]) {
      const fresh = [...assistants].reverse().find((message) => !entry.baseline.has(message.id));
      if (fresh && !streaming.active) {
        window.clearTimeout(entry.timer);
        pendingBrainRef.current = pendingBrainRef.current.filter((item) => item !== entry);
        entry.finish(fresh.content || "Done.");
      }
    }
  }, [messages, streaming.active]);

  useEffect(
    () => () => {
      for (const entry of pendingBrainRef.current) window.clearTimeout(entry.timer);
      pendingBrainRef.current = [];
    },
    [],
  );

  const lastAssistantReply = useMemo(() => {
    if (streaming.active) return null;
    const last = [...messages]
      .reverse()
      .find(
        (message) =>
          message.role === "assistant" &&
          message.kind === "message" &&
          message.content.trim().length > 0,
      );
    return last?.content ?? null;
  }, [messages, streaming.active]);

  const commandItems = useMemo<SlashPaletteItem[]>(() => {
    const items: SlashPaletteItem[] = [];
    if (onSideQuest) {
      items.push({
        name: "btw",
        insert: "/btw ",
        description: t("chat.slash.btw.desc"),
        kind: "command",
        aliases: [],
        icon: <IconSpark size={14} />,
      });
    }
    if (onNewTopic) {
      items.push({
        name: "new",
        insert: "/new ",
        description: t("chat.slash.new.desc"),
        kind: "command",
        aliases: [],
        icon: <IconChat size={14} />,
      });
    }
    items.push({
      name: "compact",
      insert: "/compact ",
      description: t("chat.slash.compact.desc"),
      kind: "command",
      aliases: [],
      icon: <IconCompact size={14} />,
    });
    if (onRewind) {
      items.push({
        name: "undo",
        insert: "/undo",
        description: t("chat.slash.undo.desc"),
        kind: "command",
        aliases: ["rewind"],
        icon: <IconRefresh size={14} />,
      });
    }
    return items;
  }, [onSideQuest, onNewTopic, onRewind, t]);

  const skillItems = useMemo<SlashPaletteItem[]>(
    () =>
      skills.map((skill) => ({
        name: skill.name,
        insert: `/${skill.name} `,
        description: skill.description ?? "",
        kind: "skill",
        aliases: [],
        icon: <IconSkill size={14} />,
      })),
    [skills],
  );

  const slashQuery = draft.startsWith("/") ? draft.slice(1).toLowerCase() : "";
  const visibleCommands = useMemo(
    () =>
      commandItems.filter(
        (item) =>
          item.name.toLowerCase().startsWith(slashQuery) ||
          item.aliases.some((alias) => alias.toLowerCase().startsWith(slashQuery)),
      ),
    [commandItems, slashQuery],
  );
  const visibleSkills = useMemo(
    () => skillItems.filter((item) => item.name.toLowerCase().startsWith(slashQuery)),
    [skillItems, slashQuery],
  );
  const visibleSlashItems = useMemo(
    () => [...visibleCommands, ...visibleSkills],
    [visibleCommands, visibleSkills],
  );
  const slashPaletteVisible =
    !readonlyChannel &&
    /^\/[^\s]*$/.test(draft) &&
    slashDismissedDraft !== draft &&
    visibleSlashItems.length > 0;
  const slashActive =
    visibleSlashItems.length === 0
      ? -1
      : Math.min(slashActiveIndex, visibleSlashItems.length - 1);

  useEffect(() => {
    setSlashActiveIndex(0);
  }, [draft]);

  const selectSlashItem = useCallback((item: SlashPaletteItem) => {
    setDraft(item.insert);
    setSlashDismissedDraft(null);
    setSlashActiveIndex(0);
    composerRef.current?.focus();
  }, []);

  // IME-safe Enter: composing keystrokes (中文/日本語 pinyin etc.) must never
  // submit mid-composition.
  const handleKeyDown = useCallback(
    (event: KeyboardEvent<HTMLTextAreaElement>) => {
      if (slashPaletteVisible) {
        if (event.key === "ArrowDown") {
          event.preventDefault();
          const count = visibleSlashItems.length;
          if (count > 0) setSlashActiveIndex((slashActive + 1) % count);
          return;
        }
        if (event.key === "ArrowUp") {
          event.preventDefault();
          const count = visibleSlashItems.length;
          if (count > 0) setSlashActiveIndex((slashActive - 1 + count) % count);
          return;
        }
        if (event.key === "Escape") {
          event.preventDefault();
          setSlashDismissedDraft(draft);
          return;
        }
        if (event.key === "Tab" && !event.shiftKey) {
          event.preventDefault();
          const item = visibleSlashItems[slashActive];
          if (item) selectSlashItem(item);
          return;
        }
        if (
          event.key === "Enter" &&
          !event.shiftKey &&
          !event.nativeEvent.isComposing
        ) {
          // Exact zero-arg commands submit directly; partial input completes
          // the highlighted palette item (command or skill) first.
          if (!/^\/(new|compact|undo|rewind)$/i.test(draft.trim())) {
            event.preventDefault();
            const item = visibleSlashItems[slashActive];
            if (item) selectSlashItem(item);
            return;
          }
        }
      }
      if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
        event.preventDefault();
        void submit();
      }
    },
    [
      slashPaletteVisible,
      visibleSlashItems,
      slashActive,
      draft,
      selectSlashItem,
      submit,
    ],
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

  // -- context ring popover dismissal (outside click + Esc) ----------------------
  useEffect(() => {
    if (!ringOpen) return undefined;
    const onPointerDown = (event: PointerEvent) => {
      if (ringWrapperRef.current && !ringWrapperRef.current.contains(event.target as Node)) {
        setRingOpen(false);
      }
    };
    const onKeyDown = (event: globalThis.KeyboardEvent) => {
      if (event.key === "Escape") setRingOpen(false);
    };
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [ringOpen]);

  // -- pending queue ---------------------------------------------------------------
  const withdrawToDraft = useCallback(
    async (pendingId: string) => {
      const text = await onWithdrawPending?.(pendingId);
      if (typeof text === "string" && text) setDraft(text);
    },
    [onWithdrawPending],
  );

  const visibleMessages = useMemo(
    () =>
      combinedMessages.filter((message) => {
        if (message.detail?.delivery === "queued") return false;
        if (approval && message.kind === "approval_request") {
          const st =
            typeof message.detail?.status === "string"
              ? message.detail.status
              : "pending";
          if (st === "pending") return false;
        }
        return true;
      }),
    [combinedMessages, approval],
  );
  const lastVisibleMessage =
    visibleMessages.length > 0 ? visibleMessages[visibleMessages.length - 1] : null;
  const showNoModelCta =
    modelsUnavailable &&
    lastVisibleMessage !== null &&
    lastVisibleMessage.role === "assistant" &&
    lastVisibleMessage.detail?.needs_model === true;
  const usagePercent = contextUsage
    ? Math.max(0, Math.min(100, Math.round(contextUsage.percent)))
    : 0;
  const ringCircumference = 2 * Math.PI * 9;

  const renderSlashRow = (item: SlashPaletteItem, index: number) => {
    const isActive = index === slashActive;
    return (
      <button
        key={`${item.kind}-${item.name}`}
        type="button"
        data-testid={`slash-command-item-${item.name}`}
        role="option"
        aria-selected={isActive}
        onMouseDown={(event) => event.preventDefault()}
        onClick={() => selectSlashItem(item)}
        className="flex w-full cursor-pointer items-center gap-2.5 px-3 py-2 text-left transition-colors"
        style={{
          backgroundColor: isActive ? "var(--bg-subtle)" : "transparent",
        }}
      >
        <span
          className="flex h-6 w-6 shrink-0 items-center justify-center rounded-md"
          style={{
            backgroundColor: "var(--bg-inset)",
            color: isActive ? "var(--accent-ink)" : "var(--ink-muted)",
          }}
        >
          {item.icon}
        </span>
        <span className="min-w-0 flex-1">
          <span className="flex items-baseline gap-1.5">
            <span
              className="text-xs font-semibold"
              style={{ color: "var(--ink-primary)" }}
            >
              /{item.name}
            </span>
            {item.aliases.length > 0 && (
              <span className="text-[10px]" style={{ color: "var(--ink-muted)" }}>
                /{item.aliases.join(" /")}
              </span>
            )}
          </span>
          <span
            className="block truncate text-[11px]"
            style={{ color: "var(--ink-muted)" }}
          >
            {item.description}
          </span>
        </span>
      </button>
    );
  };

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
          {showChatLoading && (
            <div
              data-testid="chat-loading"
              className="mx-auto flex max-w-md flex-col items-center gap-2 py-10 text-center"
              style={{ color: "var(--ink-muted)" }}
            >
              <span
                aria-hidden
                className="h-5 w-5 animate-spin rounded-full border-2 border-current border-t-transparent"
              />
              <span className="text-xs">{t("chat.loading")}</span>
            </div>
          )}
          {!showChatLoading &&
            messages.length === 0 &&
            stagedVisible.length === 0 &&
            !streaming.active &&
            modelsUnavailable && (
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
          {!showChatLoading &&
            messages.length === 0 &&
            stagedVisible.length === 0 &&
            !streaming.active &&
            !modelsUnavailable && (
              <div
                data-testid="chat-empty"
                className="mx-auto max-w-2xl py-6"
              >
                {!readonlyChannel ? (
                  <>
                    <h2
                      className="mb-4 text-center font-serif text-xl font-bold tracking-tight"
                      style={{ color: "var(--ink-primary)" }}
                    >
                      {t("chat.emptyHero")}
                    </h2>
                    <p
                      className="mx-auto max-w-lg text-center text-[13px]"
                      style={{ color: "var(--ink-secondary)" }}
                    >
                      {t("chat.empty")}
                    </p>
                  </>
                ) : (
                  <div className="py-6 text-center text-[13px]" style={{ color: "var(--ink-muted)" }}>
                    {t("chat.empty")}
                  </div>
                )}
              </div>
            )}
          {visibleMessages.map((message) => (
            <MessageBubble
              key={message.id}
              message={message as Parameters<typeof MessageBubble>[0]["message"]}
              onOpenArtifact={onOpenArtifact}
              onRewind={!readonlyChannel && onRewind ? handleRewind : undefined}
            />
          ))}
          {showNoModelCta && (
            <div
              data-testid="onboarding-no-model-cta"
              className="flex flex-wrap items-center gap-2 text-xs"
            >
              <a
                href="#/settings"
                className="ovo-btn-primary text-xs no-underline"
              >
                {t("onboarding.noModelCta.settings")}
              </a>
              <a href="#/mcp" className="ovo-btn text-xs no-underline">
                {t("onboarding.noModelCta.mcp")}
              </a>
            </div>
          )}
          {showOnboardingCard && (
            <div data-testid="chat-onboarding-slot">
              <OnboardingSoulCard
                busy={onboardingSubmitting}
                onSubmit={handleOnboardingSubmit}
              />
            </div>
          )}
          {showStarterChips && (
            <div
              data-testid="onboarding-starter-chips"
              className="flex flex-wrap items-center gap-2"
            >
              <span
                className="text-[11px] font-medium"
                style={{ color: "var(--ink-muted)" }}
              >
                {t("onboarding.chips.label")}
              </span>
              {modelsUnavailable ? (
                <a
                  href="#/mcp"
                  data-testid="onboarding-chip-gmail"
                  className="ovo-btn text-xs no-underline"
                >
                  {t("onboarding.chip.gmail")}
                </a>
              ) : (
                <button
                  type="button"
                  data-testid="onboarding-chip-gmail"
                  onClick={() => applyStarterPrompt(t("onboarding.chip.gmailPrompt"))}
                  className="ovo-btn text-xs"
                >
                  {t("onboarding.chip.gmail")}
                </button>
              )}
              <button
                type="button"
                data-testid="onboarding-chip-pair"
                onClick={() => applyStarterPrompt(t("onboarding.chip.pairPrompt"))}
                className="ovo-btn text-xs"
              >
                {t("onboarding.chip.pair")}
              </button>
              <button
                type="button"
                data-testid="onboarding-chip-brief"
                onClick={() => applyStarterPrompt(t("onboarding.chip.briefPrompt"))}
                className="ovo-btn text-xs"
              >
                {t("onboarding.chip.brief")}
              </button>
              <button
                type="button"
                data-testid="onboarding-chip-slash"
                onClick={openSlashStarter}
                className="ovo-btn text-xs"
              >
                {t("onboarding.chip.slash")}
              </button>
            </div>
          )}
          {streaming.active && (
            <div data-testid={!streaming.text ? "chat-thinking" : undefined}>
              {streaming.timeline && streaming.timeline.length > 0 ? (
                <InterleavedTimeline active blocks={streaming.timeline} />
              ) : (
                <>
                  <WorkTraceCard active steps={streaming.trace ?? []} />
                  {streamingText && <StreamingBubble text={streamingText} />}
                </>
              )}
            </div>
          )}
          {!streaming.active && <StreamingBubble text={streamingText} />}
          {approval && (
            <div data-testid="chat-approval-slot">
              <ApprovalCard approval={approval} onDecision={onDecision} busy={approvalBusy} />
            </div>
          )}
        </div>
      </div>

      <div
        className="px-4 py-3"
        style={{ backgroundColor: "var(--bg-canvas)" }}
      >
        <div className="mx-auto w-full max-w-3xl">
          {readonlyChannel && (
            <div
              data-testid="channel-readonly-banner"
              role="status"
              className="ovo-panel flex items-center gap-2 px-3.5 py-3 text-[13px]"
              style={{ color: "var(--ink-secondary)" }}
            >
              <span
                aria-hidden
                className="h-1.5 w-1.5 shrink-0 rounded-full"
                style={{ backgroundColor: "var(--info)" }}
              />
              {t("chat.channelReadonly").replace("{channel}", channelKind ?? "")}
            </div>
          )}

          {!readonlyChannel && (
            <>
              {activeSideQuest && (
                <section
                  aria-label={t("chat.sideQuestBadge")}
                  data-testid="side-quest-card"
                  className="ovo-panel mb-2 px-3 py-2.5"
                  style={{ borderLeft: "3px solid var(--info)" }}
                >
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex min-w-0 items-center gap-2">
                      <span
                        className="shrink-0 rounded px-1.5 py-0.5 text-[10px] font-semibold"
                        style={{ backgroundColor: "var(--bg-subtle)", color: "var(--info)" }}
                      >
                        {t("chat.sideQuestBadge")}
                      </span>
                      <span
                        className="min-w-0 truncate text-xs font-medium"
                        style={{ color: "var(--ink-primary)" }}
                      >
                        {activeSideQuest.question}
                      </span>
                    </div>
                    <div className="flex shrink-0 items-center gap-1.5">
                      {onOpenSideQuest && (
                        <button
                          type="button"
                          data-testid="side-quest-open-full"
                          onClick={() =>
                            onOpenSideQuest(activeSideQuest.teamId, activeSideQuest.sessionId)
                          }
                          className="ovo-btn-ghost text-[11px]"
                          style={{ padding: "0.1rem 0.4rem" }}
                        >
                          {t("chat.sideQuestOpenFull")}
                        </button>
                      )}
                      {onDismissSideQuest && (
                        <button
                          type="button"
                          data-testid="side-quest-dismiss"
                          aria-label={t("chat.closePanel")}
                          onClick={onDismissSideQuest}
                          className="ovo-btn-ghost text-xs"
                          style={{ padding: "0.1rem 0.35rem" }}
                        >
                          ✕
                        </button>
                      )}
                    </div>
                  </div>
                  <div
                    data-testid="side-quest-answer"
                    className="mt-1.5 max-h-36 overflow-y-auto whitespace-pre-wrap text-xs"
                    style={{
                      color: activeSideQuest.error ? "var(--danger)" : "var(--ink-secondary)",
                    }}
                  >
                    {activeSideQuest.error
                      ? activeSideQuest.error
                      : activeSideQuest.answer ||
                        (activeSideQuest.active ? t("chat.thinking") : "")}
                  </div>
                </section>
              )}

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

              {teamId && voiceOpen && (
                <VoiceBar
                  teamId={teamId}
                  sessionId={sessionId ?? null}
                  agentStreaming={streaming.active}
                  availableModels={availableModels}
                  catalogProviders={catalogProviders}
                  onTranscript={submitText}
                  lastAssistantReply={lastAssistantReply}
                />
              )}

              <div className="relative">
                {slashPaletteVisible && (
                  <div
                    data-testid="slash-command-palette"
                    role="listbox"
                    aria-label={t("chat.slashCommandsGroup")}
                    className="absolute bottom-full left-0 right-0 z-30 mb-2 max-h-72 overflow-y-auto rounded-xl py-1 shadow-xl"
                    style={{
                      backgroundColor: "var(--bg-surface)",
                      border: "1px solid var(--border-strong)",
                    }}
                  >
                    {visibleCommands.length > 0 && (
                      <div data-testid="slash-group-commands">
                        <div
                          className="px-3 pb-1 pt-2 text-[10px] font-semibold uppercase tracking-wide"
                          style={{ color: "var(--ink-muted)" }}
                        >
                          {t("chat.slashCommandsGroup")}
                        </div>
                        {visibleCommands.map((item, index) =>
                          renderSlashRow(item, index),
                        )}
                      </div>
                    )}
                    {visibleSkills.length > 0 && (
                      <div data-testid="slash-group-skills">
                        <div
                          className="px-3 pb-1 pt-2 text-[10px] font-semibold uppercase tracking-wide"
                          style={{ color: "var(--ink-muted)" }}
                        >
                          {t("chat.slashSkillsGroup")}
                        </div>
                        {visibleSkills.map((item, index) =>
                          renderSlashRow(item, visibleCommands.length + index),
                        )}
                      </div>
                    )}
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
                  ref={composerRef}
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
                  {/* LEFT: attach + unified model & reasoning picker */}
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

                  {modelGroups.length > 0 && (
                    <ModelPicker
                      groups={modelGroups}
                      value={selected ? `${selected.connectionId}::${selected.modelName}` : ""}
                      onChange={changeModel}
                      favorites={favoriteModels}
                      onToggleFavorite={handleToggleFavorite}
                    />
                  )}

                  {teamId && (
                    <>
                      <button
                        type="button"
                        data-testid="chat-voice-button"
                        aria-label={t("chat.voiceButton")}
                        aria-expanded={voiceOpen}
                        title={hasSttModel ? t("chat.voiceButton") : t("chat.voiceNeedsStt")}
                        onClick={() => setVoiceOpen((current) => !current)}
                        className={`ovo-btn-ghost${hasSttModel ? "" : " opacity-50"}`}
                        style={{ padding: "0.35rem 0.5rem" }}
                      >
                        <IconMic size={16} />
                      </button>
                      <button
                        type="button"
                        data-testid="chat-call-button"
                        aria-label={t("realtime.openCall")}
                        title={
                          hasRealtimeVoiceModel
                            ? t("realtime.openCall")
                            : t("chat.callNeedsRealtime")
                        }
                        onClick={() => setCallOpen(true)}
                        className={`ovo-btn-ghost${hasRealtimeVoiceModel ? "" : " opacity-50"}`}
                        style={{ padding: "0.35rem 0.5rem" }}
                      >
                        <IconPhone size={16} />
                      </button>
                    </>
                  )}

                  {variantLevels && variantLevels.length > 0 && (
                    <label className="flex items-center gap-1.5 text-xs" style={{ color: "var(--ink-muted)" }}>
                      <span className="sr-only">{t("chat.thinkingVariant")}</span>
                      <select
                        data-testid="chat-variant"
                        aria-label={t("chat.thinkingVariant")}
                        value={variant}
                        onChange={(event) => setVariant(event.target.value)}
                        className="ovo-input ovo-input-sm"
                        style={{ width: "auto" }}
                      >
                        <option value="">{t("chat.variantOff")}</option>
                        {variantLevels.map((level) => (
                          <option key={level} value={level}>
                            {variantLabel(level)}
                          </option>
                        ))}
                      </select>
                    </label>
                  )}

                  {/* RIGHT: permission mode + context ring + send/stop */}
                  <div className="ml-auto flex items-center gap-2">
                    <label className="flex items-center gap-1.5 text-xs" style={{ color: "var(--ink-muted)" }}>
                      <span className="sr-only">{t("chat.permissionMode")}</span>
                      <select
                        data-testid="chat-permission-mode"
                        aria-label={t("chat.permissionMode")}
                        value={permissionMode}
                        onChange={(event) => {
                          permissionTouched.current = true;
                          setPermissionMode(
                            normalizePermissionMode(event.target.value) ?? "request_review",
                          );
                        }}
                        className="ovo-input ovo-input-sm"
                        style={{ width: "auto" }}
                      >
                        <option value="read_only">{t("chat.perm.readOnly")}</option>
                        <option value="request_review">{t("chat.perm.askBeforeRisky")}</option>
                        <option value="turbo">{t("chat.perm.turbo")}</option>
                      </select>
                    </label>

                    <div className="relative" ref={ringWrapperRef}>
                      <button
                        type="button"
                        data-testid="context-ring-button"
                        aria-haspopup="dialog"
                        aria-expanded={ringOpen}
                        aria-label={
                          contextUsage
                            ? `${t("chat.contextUsage")}: ${usagePercent}%`
                            : t("chat.contextUsage")
                        }
                        title={t("chat.contextUsage")}
                        onClick={() => setRingOpen((current) => !current)}
                        className="ovo-btn-ghost"
                        style={{ padding: "0.25rem" }}
                      >
                        <svg
                          width="22"
                          height="22"
                          viewBox="0 0 22 22"
                          aria-hidden="true"
                          focusable="false"
                        >
                          <circle
                            cx="11"
                            cy="11"
                            r="9"
                            fill="none"
                            stroke="var(--bg-subtle)"
                            strokeWidth="2.5"
                          />
                          <circle
                            cx="11"
                            cy="11"
                            r="9"
                            fill="none"
                            stroke={usagePercent >= 80 ? "var(--warn)" : "var(--accent)"}
                            strokeWidth="2.5"
                            strokeLinecap="round"
                            strokeDasharray={`${(usagePercent / 100) * ringCircumference} ${ringCircumference}`}
                            transform="rotate(-90 11 11)"
                          />
                        </svg>
                      </button>
                      {ringOpen && (
                        <div
                          data-testid="context-ring-popover"
                          role="dialog"
                          aria-label={t("chat.contextUsage")}
                          className="absolute bottom-full right-0 z-30 mb-2 w-60 rounded-xl p-3 shadow-xl"
                          style={{
                            backgroundColor: "var(--bg-surface)",
                            border: "1px solid var(--border-strong)",
                          }}
                        >
                          <div
                            className="text-xs font-semibold"
                            data-testid="context-usage-percent"
                            style={{ color: "var(--ink-primary)" }}
                          >
                            {contextUsage
                              ? t("chat.contextPercent").replace("{percent}", String(usagePercent))
                              : t("chat.contextUnknown")}
                          </div>
                          {contextUsage && (
                            <div className="mt-1 text-xs" style={{ color: "var(--ink-secondary)" }}>
                              {t("chat.contextTokens")
                                .replace("{used}", String(contextUsage.used_tokens))
                                .replace("{max}", String(contextUsage.max_tokens))}
                            </div>
                          )}
                          <div className="mt-1 text-[11px]" style={{ color: "var(--ink-muted)" }}>
                            {t("chat.autoCompactHint")}
                          </div>
                          <input
                            type="text"
                            data-testid="context-compact-instructions"
                            value={compactInstructions}
                            onChange={(event) => setCompactInstructions(event.target.value)}
                            placeholder={t("chat.compactInstructionsPlaceholder")}
                            aria-label={t("chat.compactInstructionsPlaceholder")}
                            className="ovo-input ovo-input-sm mt-2 text-xs"
                          />
                          <button
                            type="button"
                            data-testid="context-compact-now"
                            disabled={compacting || !teamId || !sessionId}
                            onClick={() => void compactNow()}
                            className="ovo-btn mt-2 w-full text-xs"
                          >
                            {compacting ? t("chat.compacting") : t("chat.compactNow")}
                          </button>
                        </div>
                      )}
                    </div>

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
              </div>
            </>
          )}
        </div>
      </div>

      {callOpen && teamId && (
        <Suspense fallback={null}>
          <RealtimeCallPanel
            teamId={teamId}
            sessionId={sessionId ?? null}
            availableModels={availableModels}
            catalogProviders={catalogProviders}
            onClose={() => setCallOpen(false)}
            onAskBrain={askBrain}
            onUseStep1={() => setCallOpen(false)}
          />
        </Suspense>
      )}
    </div>
  );
}