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
  ActiveSideQuest,
  Approval,
  ConversationItem,
  Device,
  Message,
  PendingMessage,
  SendMessageOptions,
  Session,
  SessionEvent,
  TimelineBlock,
  WorkTraceStep,
} from "../lib/types";
import { useAuth } from "./auth";

interface StreamingState {
  active: boolean;
  text: string;
  trace: WorkTraceStep[];
  timeline: TimelineBlock[];
}

const EMPTY_STREAMING: StreamingState = {
  active: false,
  text: "",
  trace: [],
  timeline: [],
};

interface ChatContextValue {
  sessions: Session[];
  sessionsLoading: boolean;
  activeSessionId: string | null;
  selectSession: (sessionId: string | null) => void;
  createSession: (title?: string) => Promise<Session>;
  renameSession: (targetTeamId: string, sessionId: string, title: string) => Promise<void>;
  deleteSession: (targetTeamId: string, sessionId: string) => Promise<void>;
  batchDeleteSessions: (items: Array<{ teamId: string; sessionId: string }>) => Promise<void>;
  messages: Message[];
  messagesLoading: boolean;
  messagesLoadedSessionId: string | null;
  streaming: StreamingState;
  approval: Approval | null;
  devices: Device[];
  devicesError: string | null;
  error: string | null;
  clearError: () => void;
  /** Resolves true on success, false on failure (draft preservation). */
  send: (content: string, options?: SendMessageOptions) => Promise<boolean>;
  resolveApproval: (
    decision: string,
    message?: string,
    secrets?: Record<string, string>,
  ) => Promise<void>;
  refreshSessions: () => Promise<void>;
  refreshDevices: () => Promise<void>;
  reloadActiveMessages: () => Promise<void>;
  markStreamingActive: () => void;
  markActiveRead: (overrideTeamId?: string, overrideSessionId?: string) => Promise<void>;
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
  // -- Main thread (`OvO`) / Topic divider / Side quest / Rewind ------------------
  newTopic: (label?: string) => Promise<boolean>;
  rewindMessage: (messageId: string) => Promise<string | null>;
  startSideQuest: (content: string, options?: SendMessageOptions) => Promise<boolean>;
  activeSideQuest: ActiveSideQuest | null;
  dismissSideQuest: () => void;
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
  const [messagesLoadedSessionId, setMessagesLoadedSessionId] = useState<string | null>(null);
  const [streaming, setStreaming] = useState<StreamingState>(EMPTY_STREAMING);
  const [approval, setApproval] = useState<Approval | null>(null);
  const [devices, setDevices] = useState<Device[]>([]);
  const [devicesError, setDevicesError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [allConversations, setAllConversations] = useState<ConversationItem[]>([]);
  const [pendingMessages, setPendingMessages] = useState<PendingMessage[]>([]);
  const [activeSideQuest, setActiveSideQuest] = useState<ActiveSideQuest | null>(null);

  const streamRef = useRef<SseClient | null>(null);
  const sideQuestStreamRef = useRef<SseClient | null>(null);
  const deviceRefreshTimer = useRef<number | null>(null);
  /** Which team the active session belongs to (stale-lookup guard, QA P1-3). */
  const sessionTeamRef = useRef<string | null>(null);
  const activeSessionIdRef = useRef<string | null>(null);
  useEffect(() => {
    activeSessionIdRef.current = activeSessionId;
  }, [activeSessionId]);

  const refreshSessions = useCallback(async () => {
    if (!teamId) return;
    setSessionsLoading(true);
    try {
      const list = await api.listSessions(teamId);
      setSessions(list);
      sessionTeamRef.current = teamId;
      setActiveSessionId((current) => {
        if (current && list.some((session) => session.id === current)) return current;
        const main = list.find((session) => session.kind === "main");
        return main?.id ?? list[0]?.id ?? null;
      });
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
      setDevices(Array.isArray(list) ? list : []);
      setDevicesError(null);
    } catch (err) {
      setDevicesError(err instanceof Error ? err.message : String(err));
    }
  }, [teamId]);

  // Cross-team conversation index (GET /conversations). Graceful by design:
  // offline, 401 or a test mock without `listConversations` must never break
  // the chat surface — failures keep the current (initially empty) list.
  const refreshAllConversations = useCallback(async () => {
    try {
      const list = await api.listConversations();
      const items = Array.isArray(list) ? list : [];
      setAllConversations(items);
      if (teamId) {
        const mainInTeam = items.find((c) => c.kind === "main" && c.team_id === teamId);
        if (mainInTeam) {
          setActiveSessionId((current) => {
            if (current) return current;
            sessionTeamRef.current = mainInTeam.team_id;
            return mainInTeam.id;
          });
        }
      }
    } catch {
      // Non-fatal: keep the current list (empty when the fetch never succeeded).
    }
  }, [teamId]);

  // Pending queue (GET .../pending). Guarded + silent: an environment without
  // the endpoint (older server, test mock) simply shows an empty queue.
  const refreshPending = useCallback(async () => {
    if (!teamId || !activeSessionId) return;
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
      const targetTeamId = teamId;
      try {
        const list = await api.listMessages(targetTeamId, sessionId);
        if (
          activeSessionIdRef.current !== sessionId ||
          sessionTeamRef.current !== targetTeamId
        ) {
          return;
        }
        setMessages(list);
        setMessagesLoadedSessionId(sessionId);
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
        if (
          activeSessionIdRef.current === sessionId &&
          sessionTeamRef.current === targetTeamId
        ) {
          setMessagesLoadedSessionId(sessionId);
        }
      }
    },
    [teamId],
  );

  const reloadActiveMessages = useCallback(async () => {
    const sessionId = activeSessionIdRef.current;
    if (sessionId) await reloadMessages(sessionId);
  }, [reloadMessages]);

  const markStreamingActive = useCallback(() => {
    setStreaming((current) =>
      current.active ? current : { ...current, active: true },
    );
  }, []);

  const selectSession = useCallback(
    (sessionId: string | null) => {
      if (
        sessionId !== null &&
        sessionId === activeSessionIdRef.current &&
        sessionTeamRef.current === teamId
      ) {
        return;
      }
      activeSessionIdRef.current = sessionId;
      setActiveSessionId(sessionId);
      if (sessionId) sessionTeamRef.current = teamId;
      setApproval(null);
      setStreaming(EMPTY_STREAMING);
      setMessages([]);
      setMessagesLoadedSessionId(null);
      setMessagesLoading(Boolean(sessionId));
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
      setMessagesLoadedSessionId(null);
      setMessagesLoading(false);
      setApproval(null);
      setStreaming(EMPTY_STREAMING);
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
    // Hydrate mid-run status when reopening a session whose turn is still running server-side.
    void api
      .getSession(teamId, activeSessionId)
      .then((detail) => {
        if (!cancelled && detail?.is_running === true) {
          setStreaming((current) => (current.active ? current : { ...current, active: true }));
        }
      })
      .catch(() => {
        // Non-fatal: older mocks may omit getSession.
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
        case "token_delta": {
          const delta = event.text ?? "";
          setStreaming((current) => {
            const last = current.timeline[current.timeline.length - 1];
            const nextTimeline: TimelineBlock[] =
              delta.length === 0
                ? current.timeline
                : last && last.kind === "text"
                  ? [...current.timeline.slice(0, -1), { kind: "text", text: last.text + delta }]
                  : [...current.timeline, { kind: "text", text: delta }];
            return {
              ...current,
              active: true,
              text: current.text + delta,
              timeline: nextTimeline,
            };
          });
          break;
        }
        case "reasoning_delta":
          if (typeof event.text === "string" && event.text.length > 0) {
            const delta = event.text;
            setStreaming((current) => {
              const last = current.trace[current.trace.length - 1];
              const nextTrace: WorkTraceStep[] =
                last && last.kind === "reasoning"
                  ? [...current.trace.slice(0, -1), { kind: "reasoning", text: last.text + delta }]
                  : [...current.trace, { kind: "reasoning", text: delta }];
              const lastTl = current.timeline[current.timeline.length - 1];
              const nextTimeline: TimelineBlock[] =
                lastTl && lastTl.kind === "reasoning"
                  ? [...current.timeline.slice(0, -1), { kind: "reasoning", text: lastTl.text + delta }]
                  : [...current.timeline, { kind: "reasoning", text: delta }];
              return { ...current, active: true, trace: nextTrace, timeline: nextTimeline };
            });
          }
          break;
        case "tool.call": {
          const tcId = typeof event.tool_call_id === "string" ? event.tool_call_id : undefined;
          const toolName = typeof event.name === "string" ? event.name : "tool";
          setStreaming((current) => {
            const idx = current.trace.findIndex(
              (step) => step.kind === "tool_call" && tcId && step.id === tcId,
            );
            const nextTrace = [...current.trace];
            const entry: WorkTraceStep = {
              kind: "tool_call",
              id: tcId,
              name: toolName,
              args: event.args,
              status: "running",
            };
            if (idx >= 0) nextTrace[idx] = { ...nextTrace[idx], ...entry };
            else nextTrace.push(entry);
            const tlIdx = current.timeline.findIndex(
              (block) => block.kind === "tool_call" && tcId && block.id === tcId,
            );
            const nextTimeline = [...current.timeline];
            if (tlIdx >= 0) nextTimeline[tlIdx] = { ...nextTimeline[tlIdx], ...entry };
            else nextTimeline.push(entry);
            return { ...current, active: true, trace: nextTrace, timeline: nextTimeline };
          });
          break;
        }
        case "tool.result": {
          const tcId = typeof event.tool_call_id === "string" ? event.tool_call_id : undefined;
          const toolName = typeof event.name === "string" ? event.name : "tool";
          const resultText = typeof event.result === "string" ? event.result : "";
          setStreaming((current) => {
            const applyResult = <T extends TimelineBlock>(items: T[]): T[] => {
              const next = [...items];
              let idx = next.findIndex(
                (step) => step.kind === "tool_call" && tcId && step.id === tcId,
              );
              if (idx < 0) {
                for (let i = next.length - 1; i >= 0; i -= 1) {
                  const candidate = next[i];
                  if (
                    candidate.kind === "tool_call" &&
                    candidate.status === "running" &&
                    candidate.name === toolName
                  ) {
                    idx = i;
                    break;
                  }
                }
              }
              const doneEntry = {
                kind: "tool_call" as const,
                id: tcId,
                name: toolName,
                args: event.args,
                result: resultText,
                status: "done" as const,
              } as T;
              if (idx >= 0) {
                const prev = next[idx];
                next[idx] = {
                  ...doneEntry,
                  args:
                    event.args !== undefined
                      ? event.args
                      : prev.kind === "tool_call"
                        ? prev.args
                        : undefined,
                };
              } else {
                next.push(doneEntry);
              }
              return next;
            };
            return {
              ...current,
              active: true,
              trace: applyResult(current.trace),
              timeline: applyResult(current.timeline),
            };
          });
          break;
        }
        case "session.updated":
          if (typeof event.title === "string" && event.session_id) {
            const updatedId = event.session_id;
            const updatedTitle = event.title;
            setSessions((current) =>
              current.map((s) => (s.id === updatedId ? { ...s, title: updatedTitle } : s)),
            );
            setAllConversations((current) =>
              current.map((c) => (c.id === updatedId ? { ...c, title: updatedTitle } : c)),
            );
          }
          break;
        case "run.started":
          setStreaming({ active: true, text: "", trace: [], timeline: [] });
          break;
        case "approval.required":
          setApproval({
            session_id: activeSessionId ?? "",
            pending: true,
            actions: event.actions ?? [],
            allowed_decisions: event.allowed_decisions ?? [],
          });
          setStreaming(EMPTY_STREAMING);
          break;
        case "approval.resolved":
          setApproval(null);
          setStreaming((current) =>
            current.active ? current : { active: true, text: "", trace: [], timeline: [] },
          );
          break;
        case "run.completed":
          setStreaming(EMPTY_STREAMING);
          setApproval(null);
          if (teamId && activeSessionId) void reloadMessages(activeSessionId);
          void refreshDevices();
          void refreshPending();
          break;
        case "run.failed":
          setStreaming(EMPTY_STREAMING);
          setApproval(null);
          setError(event.error ?? "run failed");
          if (teamId && activeSessionId) void reloadMessages(activeSessionId);
          void refreshDevices();
          break;
        case "pending.created":
        case "pending.withdrawn":
          void refreshPending();
          break;
        case "pending.dispatched":
          void refreshPending();
          if (teamId && activeSessionId) void reloadMessages(activeSessionId);
          break;
        case "message.created":
          if (
            teamId &&
            activeSessionId &&
            (event.role === "user" ||
              event.role === "assistant" ||
              event.role === "approval" ||
              event.role === "system")
          ) {
            void reloadMessages(activeSessionId);
            void refreshPending();
          }
          break;
        case "session.topic_changed":
          setApproval(null);
          setStreaming(EMPTY_STREAMING);
          if (teamId && activeSessionId) void reloadMessages(activeSessionId);
          void refreshPending();
          break;
        case "session.rewound":
          setApproval(null);
          setStreaming(EMPTY_STREAMING);
          if (teamId && activeSessionId) void reloadMessages(activeSessionId);
          void refreshPending();
          break;
        case "side_quest.created":
          void refreshAllConversations();
          break;
        default:
          break;
      }
    },
    // QA fix: refreshDevices + refreshPending were missing — the stale closure
    // could clear the indicator feed against a previous team context.
    [
      activeSessionId,
      teamId,
      reloadMessages,
      refreshDevices,
      refreshPending,
      refreshAllConversations,
    ],
  );

  const createSession = useCallback(
    async (title?: string): Promise<Session> => {
      if (!teamId) throw new Error("no team selected");
      const session = await api.createSession(teamId, title);
      setSessions((current) => [session, ...current]);
      selectSession(session.id);
      void refreshAllConversations();
      return session;
    },
    [teamId, selectSession, refreshAllConversations],
  );

  const renameSession = useCallback(
    async (targetTeamId: string, sessionId: string, title: string): Promise<void> => {
      const cleaned = title.trim();
      if (!cleaned) return;
      await api.renameSession(targetTeamId, sessionId, cleaned);
      setSessions((current) =>
        current.map((s) => (s.id === sessionId ? { ...s, title: cleaned } : s)),
      );
      setAllConversations((current) =>
        current.map((c) => (c.id === sessionId ? { ...c, title: cleaned } : c)),
      );
    },
    [],
  );

  const deleteSession = useCallback(
    async (targetTeamId: string, sessionId: string): Promise<void> => {
      await api.deleteSession(targetTeamId, sessionId);
      setSessions((current) => {
        const next = current.filter((s) => s.id !== sessionId);
        if (activeSessionId === sessionId) selectSession(next[0]?.id ?? null);
        return next;
      });
      setAllConversations((current) => current.filter((c) => c.id !== sessionId));
      void refreshAllConversations();
    },
    [activeSessionId, selectSession, refreshAllConversations],
  );

  const batchDeleteSessions = useCallback(
    async (items: Array<{ teamId: string; sessionId: string }>): Promise<void> => {
      if (items.length === 0) return;
      const byTeam = new Map<string, string[]>();
      for (const item of items) {
        const list = byTeam.get(item.teamId) ?? [];
        list.push(item.sessionId);
        byTeam.set(item.teamId, list);
      }
      const deletedSet = new Set<string>();
      for (const [tid, ids] of byTeam.entries()) {
        const res = await api.batchDeleteSessions(tid, ids);
        for (const id of res.deleted_ids ?? ids) deletedSet.add(id);
      }
      setSessions((current) => {
        const next = current.filter((s) => !deletedSet.has(s.id));
        if (activeSessionId && deletedSet.has(activeSessionId)) {
          selectSession(next[0]?.id ?? null);
        }
        return next;
      });
      setAllConversations((current) => current.filter((c) => !deletedSet.has(c.id)));
      void refreshAllConversations();
    },
    [activeSessionId, selectSession, refreshAllConversations],
  );

  const send = useCallback(
    async (content: string, options?: SendMessageOptions): Promise<boolean> => {
      if (!teamId || !activeSessionId) return false;
      const isQueued = streaming.active || approval !== null;
      if (!isQueued) {
        setStreaming({ active: true, text: "", trace: [], timeline: [] });
      }
      try {
        const message = await api.postMessage(teamId, activeSessionId, content, options);
        if (!isQueued) {
          setMessages((current) => [...current, message]);
        }
        void refreshPending();
        return true;
      } catch (err) {
        if (!isQueued) {
          setStreaming(EMPTY_STREAMING);
        }
        setError(err instanceof Error ? err.message : String(err));
        return false;
      }
    },
    [teamId, activeSessionId, refreshPending, streaming.active, approval],
  );

  /** Withdraw a queued message back into the composer; resolves with its text. */
  const withdrawPending = useCallback(
    async (pendingId: string): Promise<string | null> => {
      if (!teamId || !activeSessionId) return null;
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
    try {
      await api.interruptSession(teamId, activeSessionId);
    } catch {
      // Non-fatal: the run yields at its next safe boundary regardless.
    }
    setStreaming(EMPTY_STREAMING);
  }, [teamId, activeSessionId]);

  const resolveApproval = useCallback(
    async (decision: string, message?: string, secrets?: Record<string, string>) => {
      if (!teamId || !activeSessionId) return;
      const prevApproval = approval;
      setApproval(null);
      setStreaming({ active: true, text: "", trace: [], timeline: [] });
      try {
        await api.resolveApproval(teamId, activeSessionId, decision, message, secrets);
        await reloadMessages(activeSessionId);
      } catch (err) {
        setApproval(prevApproval);
        setStreaming(EMPTY_STREAMING);
        throw err;
      }
    },
    [teamId, activeSessionId, reloadMessages, approval],
  );

  const markActiveRead = useCallback(
    async (overrideTeamId?: string, overrideSessionId?: string) => {
      const targetTeamId = overrideTeamId ?? teamId;
      const targetSessionId = overrideSessionId ?? activeSessionId;
      if (!targetTeamId || !targetSessionId) return;
      const nowIso = new Date().toISOString();
      setSessions((current) =>
        current.map((session) =>
          session.id === targetSessionId
            ? { ...session, unread_count: 0, last_read_at: nowIso }
            : session,
        ),
      );
      setAllConversations((current) =>
        current.map((item) =>
          item.id === targetSessionId ? { ...item, unread_count: 0 } : item,
        ),
      );
      try {
        await api.markRead(targetTeamId, targetSessionId);
      } catch {
        // Non-fatal: unread counters resync on the next session refresh.
      }
    },
    [teamId, activeSessionId],
  );

  const clearError = useCallback(() => {
    setError(null);
  }, []);

  const dismissSideQuest = useCallback(() => {
    sideQuestStreamRef.current?.close();
    sideQuestStreamRef.current = null;
    setActiveSideQuest(null);
  }, []);

  useEffect(
    () => () => {
      sideQuestStreamRef.current?.close();
      sideQuestStreamRef.current = null;
    },
    [],
  );

  const newTopic = useCallback(
    async (label?: string): Promise<boolean> => {
      if (!teamId || !activeSessionId) return false;
      try {
        await api.newTopic(teamId, activeSessionId, label);
        setApproval(null);
        setStreaming(EMPTY_STREAMING);
        await reloadMessages(activeSessionId);
        void refreshPending();
        return true;
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
        return false;
      }
    },
    [teamId, activeSessionId, reloadMessages, refreshPending],
  );

  const rewindMessage = useCallback(
    async (messageId: string): Promise<string | null> => {
      if (!teamId || !activeSessionId) return null;
      try {
        const out = await api.rewindSession(teamId, activeSessionId, messageId);
        setApproval(null);
        setStreaming(EMPTY_STREAMING);
        await reloadMessages(activeSessionId);
        void refreshPending();
        return out.restored_content;
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
        return null;
      }
    },
    [teamId, activeSessionId, reloadMessages, refreshPending],
  );

  const startSideQuest = useCallback(
    async (content: string, options?: SendMessageOptions): Promise<boolean> => {
      if (!teamId || !activeSessionId) return false;
      try {
        const out = await api.createSideQuest(teamId, activeSessionId, content, options);
        sideQuestStreamRef.current?.close();
        const sqTeamId = out.session.team_id;
        const sqSessionId = out.session.id;
        setActiveSideQuest({
          sessionId: sqSessionId,
          teamId: sqTeamId,
          question: content,
          answer: "",
          active: true,
          error: null,
          trace: [],
          timeline: [],
        });
        void refreshAllConversations();

        const client = new SseClient({
          url: sessionEventsUrl(sqTeamId, sqSessionId),
          onEvent: (event: SessionEvent) => {
            if (event.type === "token_delta" && typeof event.text === "string") {
              const delta = event.text;
              setActiveSideQuest((curr) =>
                curr && curr.sessionId === sqSessionId
                  ? { ...curr, active: true, answer: curr.answer + delta }
                  : curr,
              );
            } else if (event.type === "run.completed" || event.type === "approval.required") {
              void api
                .listMessages(sqTeamId, sqSessionId)
                .then((msgs) => {
                  const lastAssistant = [...msgs]
                    .reverse()
                    .find((m) => m.role === "assistant" && m.kind === "message");
                  setActiveSideQuest((curr) =>
                    curr && curr.sessionId === sqSessionId
                      ? {
                          ...curr,
                          active: false,
                          answer: lastAssistant?.content || curr.answer,
                        }
                      : curr,
                  );
                })
                .catch(() => {
                  setActiveSideQuest((curr) =>
                    curr && curr.sessionId === sqSessionId ? { ...curr, active: false } : curr,
                  );
                });
              client.close();
              if (sideQuestStreamRef.current === client) sideQuestStreamRef.current = null;
              void refreshAllConversations();
            } else if (event.type === "run.failed") {
              setActiveSideQuest((curr) =>
                curr && curr.sessionId === sqSessionId
                  ? { ...curr, active: false, error: event.error ?? "run failed" }
                  : curr,
              );
              client.close();
              if (sideQuestStreamRef.current === client) sideQuestStreamRef.current = null;
            }
          },
        });
        sideQuestStreamRef.current = client;
        void client.start();
        return true;
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
        return false;
      }
    },
    [teamId, activeSessionId, refreshAllConversations],
  );

  const value = useMemo(
    () => ({
      sessions,
      sessionsLoading,
      activeSessionId,
      selectSession,
      createSession,
      renameSession,
      deleteSession,
      batchDeleteSessions,
      messages,
      messagesLoading,
      messagesLoadedSessionId,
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
      reloadActiveMessages,
      markStreamingActive,
      markActiveRead,
      allConversations,
      refreshAllConversations,
      pendingMessages,
      refreshPending,
      withdrawPending,
      interruptPending,
      interruptRun,
      newTopic,
      rewindMessage,
      startSideQuest,
      activeSideQuest,
      dismissSideQuest,
    }),
    [
      sessions,
      sessionsLoading,
      activeSessionId,
      selectSession,
      createSession,
      renameSession,
      deleteSession,
      batchDeleteSessions,
      messages,
      messagesLoading,
      messagesLoadedSessionId,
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
      reloadActiveMessages,
      markStreamingActive,
      markActiveRead,
      allConversations,
      refreshAllConversations,
      pendingMessages,
      refreshPending,
      withdrawPending,
      interruptPending,
      interruptRun,
      newTopic,
      rewindMessage,
      startSideQuest,
      activeSideQuest,
      dismissSideQuest,
    ],
  );

  return <ChatContext.Provider value={value}>{children}</ChatContext.Provider>;
}

export function useChat(): ChatContextValue {
  const context = useContext(ChatContext);
  if (!context) throw new Error("useChat must be used inside <ChatProvider>");
  return context;
}