/**
 * Chat state for one team context: session list, message history, the live
 * zero-polling SSE stream (token deltas / run lifecycle / HITL approvals),
 * the pending-message queue and the online-device indicator feed.
 *
 * Iron rules honoured here (v1 lessons):
 * - ONE stream per active session, opened on mount and reconnected by the
 *   SseClient itself — never a polling timer for chat sync.
 * - `message.created` events trigger a history reload (event-driven, not a
 *   cursor); unread marking is explicit.
 * - Streaming text accumulates per turn and is flushed into the durable
 *   history when `run.completed` / `approval.required` arrives.
 *
 * Step 6: `send(content, options?)` resolves to `true`/`false` so the
 * composer can PRESERVE the user's draft on failure (e.g. a 422), and the
 * pending queue (list / withdraw / interrupt) is wired with graceful
 * guards so unmocked test environments never break the chat surface.
 */

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";

import { api, sessionEventsUrl } from "../lib/api";
import { SseClient } from "../lib/sse";
import type {
  Approval,
  ConversationItem,
  Device,
  Message,
  PendingMessage,
  SendMessageOptions,
  Session,
  SessionEvent,
} from "../lib/types";
import { useAuth } from "./auth";

interface ChatContextValue {
  sessions: Session[];
  sessionsLoading: boolean;
  activeSessionId: string | null;
  selectSession: (sessionId: string | null) => void;
  createSession: (title?: string) => Promise<Session>;
  messages: Message[];
  messagesLoading: boolean;
  streaming: { active: boolean; text: string };
  approval: Approval | null;
  devices: Device[];
  devicesError: string | null;
  error: string | null;
  clearError: () => void;
  /** Resolves true on success, false on failure (draft preservation). */
  send: (content: string, options?: SendMessageOptions) => Promise<boolean>;
  resolveApproval: (decision: string, message?: string) => Promise<void>;
  refreshSessions: () => Promise<void>;
  refreshDevices: () => Promise<void>;
  markActiveRead: () => Promise<void>;
  allConversations: ConversationItem[];
  refreshAllConversations: () => Promise<void>;
  // -- pending queue (Step 5 Wave 5B) -------------------------------------------
  pendingMessages: PendingMessage[];
  refreshPending: () => Promise<void>;
  /** Withdraw a queued message; resolves with its text to restore in the
   *  composer (null when nothing was withdrawn). */
  withdrawPending: (pendingId: string) => Promise<string | null>;
  interruptPending: (pendingId: string) => Promise<void>;
  interruptRun: () => Promise<void>;
}

const ChatContext = createContext<ChatContextValue | null>(null);

const DEVICE_REFRESH_INTERVAL_MS = 15_000;

export function ChatProvider({
  teamId,
  children,
}: {
  teamId: string | null;
  children: ReactNode;
}) {
  const { user } = useAuth();
  const [sessions, setSessions] = useState<Session[]>([]);
  const [sessionsLoading, setSessionsLoading] = useState(false);
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [messages, setMessages] = useState<Message[]>([]);
  const [messagesLoading, setMessagesLoading] = useState(false);
  const [streaming, setStreaming] = useState<{ active: boolean; text: string }>({
    active: false,
    text: "",
  });
  const [approval, setApproval] = useState<Approval | null>(null);
  const [devices, setDevices] = useState<Device[]>([]);
  const [devicesError, setDevicesError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [allConversations, setAllConversations] = useState<ConversationItem[]>([]);
  const [pendingMessages, setPendingMessages] = useState<PendingMessage[]>([]);

  const streamRef = useRef<SseClient | null>(null);
  const deviceRefreshTimer = useRef<number | null>(null);
  /** Which team the active session belongs to (stale-lookup guard, QA P1-3). */
  const sessionTeamRef = useRef<string | null>(null);

  const refreshSessions = useCallback(async () => {
    if (!teamId) return;
    setSessionsLoading(true);
    try {
      const list = await api.listSessions(teamId);
      setSessions(list);
      sessionTeamRef.current = teamId;
      setActiveSessionId((current) =>
        current && list.some((session) => session.id === current)
          ? current
          : (list[0]?.id ?? null),
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSessionsLoading(false);
    }
  }, [teamId]);

  const refreshDevices = useCallback(async () => {
    if (!teamId) {
      setDevices([]);
      return;
    }
    try {
      const list = await api.listDevices(teamId);
      setDevices(list);
      setDevicesError(null);
    } catch (err) {
      setDevicesError(err instanceof Error ? err.message : String(err));
    }
  }, [teamId]);

  // Cross-team conversation index (GET /conversations). Graceful by design:
  // offline, 401 or a test mock without `listConversations` must never break
  // the chat surface — failures keep the current (initially empty) list.
  const refreshAllConversations = useCallback(async () => {
    if (typeof api.listConversations !== "function") return;
    try {
      const list = await api.listConversations();
      setAllConversations(Array.isArray(list) ? list : []);
    } catch {
      // Non-fatal: keep the current list (empty when the fetch never succeeded).
    }
  }, []);

  // Pending queue (GET .../pending). Guarded + silent: an environment without
  // the endpoint (older server, test mock) simply shows an empty queue.
  const refreshPending = useCallback(async () => {
    if (!teamId || !activeSessionId) return;
    if (typeof api.listPendingMessages !== "function") return;
    try {
      const list = await api.listPendingMessages(teamId, activeSessionId);
      setPendingMessages(Array.isArray(list) ? list : []);
    } catch {
      // Non-fatal: the queue is advisory; SSE keeps the surface live.
    }
  }, [teamId, activeSessionId]);

  const reloadMessages = useCallback(
    async (sessionId: string) => {
      if (!teamId) return;
      try {
        const list = await api.listMessages(teamId, sessionId);
        setMessages(list);
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      }
    },
    [teamId],
  );

  const selectSession = useCallback(
    (sessionId: string | null) => {
      setActiveSessionId(sessionId);
      if (sessionId) sessionTeamRef.current = teamId;
      setApproval(null);
      setStreaming({ active: false, text: "" });
      setMessages([]);
      setPendingMessages([]);
    },
    [teamId],
  );

  // QA P1-3 side effect: when the team switches, the previous team's session
  // id lingers for one render — the history/SSE effects then target the WRONG
  // team and surface a transient 404 "session not found" banner. Clearing the
  // session state on a CONFIRMED team change (ref-guarded, so the initial
  // mount is untouched) makes every lookup team-consistent.
  const prevTeamId = useRef<string | null>(null);
  useEffect(() => {
    if (prevTeamId.current !== null && prevTeamId.current !== teamId) {
      setActiveSessionId(null);
      setMessages([]);
      setApproval(null);
      setStreaming({ active: false, text: "" });
      setPendingMessages([]);
      setError(null);
    }
    prevTeamId.current = teamId;
  }, [teamId]);

  // Load sessions + devices when the team context changes.
  useEffect(() => {
    if (!teamId || !user) return;
    void refreshSessions();
    void refreshDevices();
    deviceRefreshTimer.current = window.setInterval(
      () => void refreshDevices(),
      DEVICE_REFRESH_INTERVAL_MS,
    );
    return () => {
      if (deviceRefreshTimer.current !== null) {
        window.clearInterval(deviceRefreshTimer.current);
        deviceRefreshTimer.current = null;
      }
    };
  }, [teamId, user, refreshSessions, refreshDevices]);

  // Load the cross-team conversation index on mount and whenever the team
  // context changes (a switch is a natural refresh point for the index).
  useEffect(() => {
    void refreshAllConversations();
  }, [teamId, refreshAllConversations]);

  // Load history + the pending queue + open the ONE event stream for the
  // active session.
  useEffect(() => {
    if (!teamId || !activeSessionId) {
      streamRef.current?.close();
      streamRef.current = null;
      return;
    }
    // QA P1-3 side-effect guard: during a team switch the previous team's
    // session id lingers in state for one render — reloading it under the NEW
    // team would 404 ("session not found") and surface a phantom error banner.
    // The session's owning team is tracked in a ref; a mismatch means "stale,
    // wait for the team's own refreshSessions to install its session".
    if (sessionTeamRef.current !== null && sessionTeamRef.current !== teamId) {
      return;
    }

    let cancelled = false;
    setMessagesLoading(true);
    void reloadMessages(activeSessionId).finally(() => {
      if (!cancelled) setMessagesLoading(false);
    });
    void refreshPending();
    // Hydrate pending HITL approval on mount / page refresh.
    void api
      .getApprovals(teamId, activeSessionId)
      .then((pending) => {
        if (!cancelled && pending.pending) {
          setApproval(pending);
        }
      })
      .catch(() => {
        // Non-fatal: SSE approval.required remains live.
      });

    const client = new SseClient({
      url: sessionEventsUrl(teamId, activeSessionId),
      onOpen: () => {
        // Re-sync on (re)connect: durable history wins over partial streams.
        void reloadMessages(activeSessionId);
        void refreshPending();
      },
      onEvent: (event: SessionEvent) => {
        if (cancelled) return;
        handleEvent(event);
      },
    });
    streamRef.current = client;
    void client.start();

    return () => {
      cancelled = true;
      client.close();
      streamRef.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [teamId, activeSessionId]);

  const handleEvent = useCallback(
    (event: SessionEvent) => {
      switch (event.type) {
        case "token_delta":
          setStreaming((current) => ({
            active: true,
            text: current.text + (event.text ?? ""),
          }));
          break;
        case "run.started":
          setStreaming({ active: true, text: "" });
          break;
        case "approval.required":
          setApproval({
            session_id: activeSessionId ?? "",
            pending: true,
            actions: event.actions ?? [],
            allowed_decisions: event.allowed_decisions ?? [],
          });
          setStreaming({ active: false, text: "" });
          break;
        case "approval.resolved":
          setApproval(null);
          break;
        case "run.completed":
          setStreaming({ active: false, text: "" });
          setApproval(null);
          if (teamId && activeSessionId) void reloadMessages(activeSessionId);
          void refreshDevices();
          void refreshPending();
          break;
        case "run.failed":
          setStreaming({ active: false, text: "" });
          setApproval(null);
          setError(event.error ?? "run failed");
          if (teamId && activeSessionId) void reloadMessages(activeSessionId);
          void refreshDevices();
          break;
        case "message.created":
          if (
            teamId &&
            activeSessionId &&
            (event.role === "user" ||
              event.role === "assistant" ||
              event.role === "approval")
          ) {
            void reloadMessages(activeSessionId);
            void refreshPending();
          }
          break;
        default:
          break;
      }
    },
    // QA fix: refreshDevices + refreshPending were missing — the stale closure
    // could clear the indicator feed against a previous team context.
    [activeSessionId, teamId, reloadMessages, refreshDevices, refreshPending],
  );

  const createSession = useCallback(
    async (title?: string): Promise<Session> => {
      if (!teamId) throw new Error("no team selected");
      const session = await api.createSession(teamId, title);
      setSessions((current) => [session, ...current]);
      selectSession(session.id);
      return session;
    },
    [teamId, selectSession],
  );

  const send = useCallback(
    async (content: string, options?: SendMessageOptions): Promise<boolean> => {
      if (!teamId || !activeSessionId) return false;
      setStreaming({ active: true, text: "" });
      try {
        const message = await api.postMessage(teamId, activeSessionId, content, options);
        setMessages((current) => [...current, message]);
        void refreshPending();
        return true;
      } catch (err) {
        setStreaming({ active: false, text: "" });
        setError(err instanceof Error ? err.message : String(err));
        return false;
      }
    },
    [teamId, activeSessionId, refreshPending],
  );

  /** Withdraw a queued message back into the composer; resolves with its text. */
  const withdrawPending = useCallback(
    async (pendingId: string): Promise<string | null> => {
      if (!teamId || !activeSessionId) return null;
      if (typeof api.deletePendingMessage !== "function") return null;
      try {
        const out = await api.deletePendingMessage(teamId, activeSessionId, pendingId);
        setPendingMessages((current) => current.filter((item) => item.id !== pendingId));
        return out?.content ?? null;
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
        return null;
      }
    },
    [teamId, activeSessionId],
  );

  /** Interrupt ONE queued message (it yields at the next safe boundary). */
  const interruptPending = useCallback(
    async (pendingId: string) => {
      if (!teamId || !activeSessionId) return;
      if (typeof api.interruptPendingMessage !== "function") return;
      try {
        await api.interruptPendingMessage(teamId, activeSessionId, pendingId);
        await refreshPending();
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      }
    },
    [teamId, activeSessionId, refreshPending],
  );

  /** Stop / interrupt the ACTIVE run of the session. */
  const interruptRun = useCallback(async () => {
    if (!teamId || !activeSessionId) return;
    if (typeof api.interruptSession !== "function") return;
    try {
      await api.interruptSession(teamId, activeSessionId);
    } catch {
      // Non-fatal: the run yields at its next safe boundary regardless.
    }
    setStreaming({ active: false, text: "" });
  }, [teamId, activeSessionId]);

  const resolveApproval = useCallback(
    async (decision: string, message?: string) => {
      if (!teamId || !activeSessionId) return;
      await api.resolveApproval(teamId, activeSessionId, decision, message);
      setApproval(null);
      await reloadMessages(activeSessionId);
    },
    [teamId, activeSessionId, reloadMessages],
  );

  const markActiveRead = useCallback(async () => {
    if (!teamId || !activeSessionId) return;
    try {
      await api.markRead(teamId, activeSessionId);
      setSessions((current) =>
        current.map((session) =>
          session.id === activeSessionId
            ? { ...session, unread_count: 0, last_read_at: new Date().toISOString() }
            : session,
        ),
      );
    } catch {
      // Non-fatal: unread counters resync on the next session refresh.
    }
  }, [teamId, activeSessionId]);

  const clearError = useCallback(() => {
    setError(null);
  }, []);

  const value = useMemo(
    () => ({
      sessions,
      sessionsLoading,
      activeSessionId,
      selectSession,
      createSession,
      messages,
      messagesLoading,
      streaming,
      approval,
      devices,
      devicesError,
      error,
      clearError,
      send,
      resolveApproval,
      refreshSessions,
      refreshDevices,
      markActiveRead,
      allConversations,
      refreshAllConversations,
      pendingMessages,
      refreshPending,
      withdrawPending,
      interruptPending,
      interruptRun,
    }),
    [
      sessions,
      sessionsLoading,
      activeSessionId,
      selectSession,
      createSession,
      messages,
      messagesLoading,
      streaming,
      approval,
      devices,
      devicesError,
      error,
      clearError,
      send,
      resolveApproval,
      refreshSessions,
      refreshDevices,
      markActiveRead,
      allConversations,
      refreshAllConversations,
      pendingMessages,
      refreshPending,
      withdrawPending,
      interruptPending,
      interruptRun,
    ],
  );

  return <ChatContext.Provider value={value}>{children}</ChatContext.Provider>;
}

export function useChat(): ChatContextValue {
  const context = useContext(ChatContext);
  if (!context) throw new Error("useChat must be used inside <ChatProvider>");
  return context;
}