/**
 * Voice Step 2 — full-duplex phone-call drawer.
 *
 * Opens from the ChatView composer phone button. Shows a capability-filtered
 * 3-level ModelPicker (`capability="voice_realtime"`), mints an ephemeral
 * token on Call Start, and connects directly to OpenAI Realtime (WebRTC) or
 * Gemini Live (WebSocket). Tool calls (`check_device_status`,
 * `ask_ovo_brain`) are bridged locally in the browser.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import { buildModelPickerGroups } from "../lib/modelPicker";
import type {
  AvailableModelsResponse,
  ModelCatalogProvider,
} from "../lib/types";
import type {
  RealtimeCallHandle,
  RealtimeCallState,
  RealtimeToolLogEntry,
  RealtimeTranscriptEntry,
} from "../lib/realtimeVoice";
import { ModelPicker } from "./ModelPicker";

export interface RealtimeCallPanelProps {
  teamId: string;
  sessionId?: string | null;
  availableModels?: AvailableModelsResponse | null;
  catalogProviders?: ModelCatalogProvider[];
  onClose: () => void;
  /** Wired from ChatView: submits a task into the active OvO session. */
  onAskBrain?: (task: string) => Promise<string>;
  /** Optional CTA to switch to Voice Step 1 (PTT / Hands-Free). */
  onUseStep1?: () => void;
}

function parseModelValue(value: string): { connectionId: string; modelId: string } {
  if (!value) return { connectionId: "", modelId: "" };
  const sep = value.indexOf("::");
  if (sep < 0) return { connectionId: value, modelId: "" };
  return { connectionId: value.slice(0, sep), modelId: value.slice(sep + 2) };
}

function formatDuration(seconds: number): string {
  const total = Math.max(0, Math.floor(seconds));
  const minutes = Math.floor(total / 60);
  const remainder = total % 60;
  return `${String(minutes).padStart(2, "0")}:${String(remainder).padStart(2, "0")}`;
}

export function RealtimeCallPanel({
  teamId,
  sessionId,
  availableModels,
  catalogProviders = [],
  onClose,
  onAskBrain,
  onUseStep1,
}: RealtimeCallPanelProps) {
  const { t } = useI18n();
  const [selectedValue, setSelectedValue] = useState("");
  const [callState, setCallState] = useState<RealtimeCallState>("idle");
  const [status, setStatus] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [muted, setMuted] = useState(false);
  const [elapsedSeconds, setElapsedSeconds] = useState(0);
  const [transcript, setTranscript] = useState<RealtimeTranscriptEntry[]>([]);
  const [toolLogs, setToolLogs] = useState<RealtimeToolLogEntry[]>([]);

  const handleRef = useRef<RealtimeCallHandle | null>(null);
  const mountedRef = useRef(true);

  const labels = useMemo(
    () => ({
      orgFallback: t("chat.orgConnections"),
      personalFallback: t("chat.myConnections"),
    }),
    [t],
  );

  const groups = useMemo(
    () =>
      buildModelPickerGroups(availableModels ?? null, catalogProviders, labels, {
        capability: "voice_realtime",
      }),
    [availableModels, catalogProviders, labels],
  );

  const allValues = useMemo(
    () => groups.flatMap((group) => group.options.map((option) => option.value)),
    [groups],
  );

  useEffect(() => {
    if (!selectedValue || !allValues.includes(selectedValue)) {
      setSelectedValue(allValues[0] ?? "");
    }
  }, [allValues, selectedValue]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      handleRef.current?.stop();
      handleRef.current = null;
    };
  }, []);

  useEffect(() => {
    if (callState !== "active") return undefined;
    const timer = window.setInterval(() => {
      setElapsedSeconds((current) => current + 1);
    }, 1000);
    return () => window.clearInterval(timer);
  }, [callState]);

  const inCall = callState === "connecting" || callState === "active";

  const startCall = useCallback(async () => {
    if (!selectedValue || inCall) return;
    setError(null);
    setTranscript([]);
    setToolLogs([]);
    setElapsedSeconds(0);
    setMuted(false);
    setCallState("connecting");
    setStatus(t("realtime.connecting"));
    try {
      const { connectionId, modelId } = parseModelValue(selectedValue);
      const token = await api.mintRealtimeToken({
        model_connection_id: connectionId,
        model: modelId,
        team_id: teamId,
        session_id: sessionId ?? null,
      });
      if (!mountedRef.current) return;
      const realtime = await import("../lib/realtimeVoice");
      if (!mountedRef.current) return;
      const dispatcher = realtime.createRealtimeToolDispatcher({
        teamId,
        sessionId: sessionId ?? null,
        askOvoBrain: onAskBrain,
      });
      const handle = await realtime.startRealtimeCall({
        token,
        teamId,
        sessionId: sessionId ?? null,
        dispatchToolCall: dispatcher,
        onState: (next) => {
          if (!mountedRef.current) return;
          setCallState(next);
          if (next === "active") setStatus(t("realtime.active"));
          if (next === "ended") setStatus(t("realtime.ended"));
        },
        onStatus: (message) => {
          if (mountedRef.current) setStatus(message);
        },
        onTranscript: (entry) => {
          if (mountedRef.current) setTranscript((current) => [...current.slice(-49), entry]);
        },
        onToolCall: (entry) => {
          if (mountedRef.current) setToolLogs((current) => [...current.slice(-49), entry]);
        },
        onError: (message) => {
          if (!mountedRef.current) return;
          setError(message);
          setStatus(message);
        },
      });
      if (!mountedRef.current) {
        handle.stop();
        return;
      }
      handleRef.current = handle;
    } catch (err) {
      if (!mountedRef.current) return;
      setError(err instanceof Error ? err.message : String(err));
      setCallState("error");
      setStatus(t("realtime.error"));
    }
  }, [inCall, onAskBrain, selectedValue, sessionId, t, teamId]);

  const hangUp = useCallback(() => {
    handleRef.current?.stop();
    handleRef.current = null;
    setCallState("ended");
    setStatus(t("realtime.ended"));
    setMuted(false);
  }, [t]);

  const closePanel = useCallback(() => {
    if (inCall) hangUp();
    onClose();
  }, [hangUp, inCall, onClose]);

  const toggleMute = useCallback(() => {
    setMuted((current) => {
      const next = !current;
      handleRef.current?.setMuted(next);
      return next;
    });
  }, []);

  const noModel = groups.length === 0;

  return (
    <div
      data-testid="realtime-call-panel"
      className="fixed inset-0 z-50 flex justify-end"
      role="dialog"
      aria-label={t("realtime.title")}
    >
      <button
        type="button"
        data-testid="realtime-backdrop"
        aria-label={t("realtime.close")}
        className="absolute inset-0 cursor-default border-0 bg-black/40 p-0"
        onClick={closePanel}
      />
      <aside
        className="relative flex h-full w-full max-w-md flex-col gap-3 overflow-y-auto p-4 shadow-2xl"
        style={{
          backgroundColor: "var(--bg-surface)",
          borderLeft: "1px solid var(--border-strong)",
        }}
      >
        <div className="flex items-center gap-2">
          <span className="text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
            {t("realtime.title")}
          </span>
          <span
            data-testid="realtime-status-badge"
            className="ovo-badge"
            style={
              callState === "active"
                ? { backgroundColor: "var(--ok-soft)", color: "var(--ok)" }
                : callState === "error"
                  ? { backgroundColor: "var(--danger-soft)", color: "var(--danger)" }
                  : callState === "connecting"
                    ? { backgroundColor: "var(--warn-soft)", color: "var(--warn)" }
                    : undefined
            }
          >
            {callState === "active"
              ? t("realtime.active")
              : callState === "connecting"
                ? t("realtime.connecting")
                : callState === "error"
                  ? t("realtime.error")
                  : callState === "ended"
                    ? t("realtime.ended")
                    : t("realtime.idle")}
          </span>
          {callState === "active" && (
            <span
              data-testid="realtime-duration"
              className="font-mono text-xs"
              style={{ color: "var(--ink-secondary)" }}
            >
              {formatDuration(elapsedSeconds)}
            </span>
          )}
          <button
            type="button"
            data-testid="realtime-close"
            aria-label={t("realtime.close")}
            title={t("realtime.close")}
            onClick={closePanel}
            className="ovo-btn-ghost ml-auto text-xs"
            style={{ padding: "0.1rem 0.4rem" }}
          >
            ✕
          </button>
        </div>

        {noModel ? (
          <div
            data-testid="realtime-no-model-notice"
            className="ovo-inset p-3 text-xs"
            style={{
              borderLeft: "3px solid var(--warn)",
              color: "var(--ink-secondary)",
            }}
          >
            <p style={{ color: "var(--warn)" }}>{t("realtime.noModel")}</p>
            <div className="mt-2 flex flex-wrap items-center gap-2">
              <a
                href="#/settings"
                data-testid="realtime-no-model-settings"
                className="ovo-btn-primary text-xs no-underline"
              >
                {t("realtime.noModelCta")}
              </a>
              <button
                type="button"
                data-testid="realtime-use-step1"
                onClick={() => {
                  if (onUseStep1) onUseStep1();
                  else onClose();
                }}
                className="ovo-btn text-xs"
              >
                {t("realtime.useStep1")}
              </button>
              <a
                href="#/settings?modelCategory=voice_realtime"
                data-testid="realtime-configure-model"
                onClick={onClose}
                className="ovo-btn text-xs no-underline"
              >
                {t("realtime.configureModel")}
              </a>
            </div>
          </div>
        ) : (
          <>
            <div>
              <span className="ovo-label">{t("realtime.model")}</span>
              <ModelPicker
                groups={groups}
                value={selectedValue}
                onChange={setSelectedValue}
                capability="voice_realtime"
                triggerTestId="realtime-model"
                popoverTestId="realtime-model-popover"
                ariaLabel={t("realtime.model")}
              />
            </div>

            <div className="flex flex-wrap items-center gap-2">
              {!inCall ? (
                <button
                  type="button"
                  data-testid="realtime-start-call"
                  disabled={!selectedValue}
                  onClick={() => void startCall()}
                  className="ovo-btn-primary text-xs"
                >
                  {t("realtime.start")}
                </button>
              ) : (
                <>
                  <button
                    type="button"
                    data-testid="realtime-mute"
                    aria-pressed={muted}
                    onClick={toggleMute}
                    className="ovo-btn text-xs"
                  >
                    {muted ? t("realtime.unmute") : t("realtime.mute")}
                  </button>
                  <button
                    type="button"
                    data-testid="realtime-hangup"
                    onClick={hangUp}
                    className="ovo-btn-primary text-xs"
                    style={{ backgroundColor: "var(--danger)", borderColor: "var(--danger)" }}
                  >
                    {t("realtime.hangup")}
                  </button>
                </>
              )}
            </div>
          </>
        )}

        <div
          data-testid="realtime-status"
          className="text-xs"
          style={{ color: error ? "var(--danger)" : "var(--ink-secondary)" }}
        >
          {error ?? (status || t("realtime.idle"))}
        </div>
        {error && (
          <div data-testid="realtime-error" className="text-xs" style={{ color: "var(--danger)" }}>
            {error}
          </div>
        )}

        <section className="min-h-0 flex-1">
          <div className="mb-1 text-[11px] font-semibold" style={{ color: "var(--ink-muted)" }}>
            {t("realtime.transcript")}
          </div>
          <div
            data-testid="realtime-transcript-log"
            className="ovo-inset max-h-48 space-y-1.5 overflow-y-auto p-2 text-xs"
          >
            {transcript.length === 0 ? (
              <span style={{ color: "var(--ink-muted)" }}>—</span>
            ) : (
              transcript.map((entry) => (
                <div key={entry.id} data-role={entry.role}>
                  <span
                    className="mr-1.5 font-semibold uppercase"
                    style={{
                      color:
                        entry.role === "user"
                          ? "var(--accent-ink)"
                          : entry.role === "assistant"
                            ? "var(--info)"
                            : "var(--ink-muted)",
                      fontSize: "10px",
                    }}
                  >
                    {entry.role}
                  </span>
                  <span style={{ color: "var(--ink-secondary)" }}>{entry.text}</span>
                </div>
              ))
            )}
          </div>
        </section>

        {toolLogs.length > 0 && (
          <section>
            <div className="mb-1 text-[11px] font-semibold" style={{ color: "var(--ink-muted)" }}>
              {t("realtime.tools")}
            </div>
            <div
              data-testid="realtime-tool-log"
              className="ovo-inset max-h-40 space-y-1.5 overflow-y-auto p-2 text-[11px]"
            >
              {toolLogs.map((entry) => (
                <div key={entry.id} data-tool={entry.name}>
                  <span className="font-mono font-semibold" style={{ color: "var(--ink-primary)" }}>
                    {entry.name}
                  </span>
                  <span
                    className="ovo-badge ml-1.5"
                    style={
                      entry.ok
                        ? { backgroundColor: "var(--ok-soft)", color: "var(--ok)" }
                        : { backgroundColor: "var(--danger-soft)", color: "var(--danger)" }
                    }
                  >
                    {entry.ok ? "ok" : "error"}
                  </span>
                  <div
                    className="mt-0.5 break-words font-mono"
                    style={{ color: "var(--ink-muted)" }}
                  >
                    {entry.output.length > 240 ? `${entry.output.slice(0, 240)}…` : entry.output}
                  </div>
                </div>
              ))}
            </div>
          </section>
        )}
      </aside>
    </div>
  );
}
