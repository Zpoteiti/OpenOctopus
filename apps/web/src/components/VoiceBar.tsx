/**
 * Voice Step 1 — Push-to-Talk & Hands-Free voice input bar.
 *
 * - Dynamically imports `../lib/voice` ONLY when the user presses the mic (or
 *   enables hands-free) so WebAudio/VAD code never bloats initial load.
 * - Uploads utterances to `POST /api/v2/voice/stt` with a capability-filtered
 *   3-level ModelPicker (`capability="stt"`).
 * - Emits transcribed text straight into ChatView submission.
 * - Barge-in: starting speech while the agent is streaming or a TTS reply is
 *   playing immediately stops audio and calls `cancelSessionTurn`.
 * - Optional TTS reply playback with a capability-filtered picker (`tts`).
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import { buildModelPickerGroups } from "../lib/modelPicker";
import type {
  AvailableModelsResponse,
  ModelCatalogProvider,
} from "../lib/types";
import type { AudioPlaybackHandle, VoiceRecorder, VoiceState } from "../lib/voice";
import { ModelPicker } from "./ModelPicker";

export interface VoiceBarProps {
  teamId?: string | null;
  sessionId?: string | null;
  /** True while the active agent turn is streaming (drives barge-in). */
  agentStreaming?: boolean;
  availableModels?: AvailableModelsResponse | null;
  catalogProviders?: ModelCatalogProvider[];
  /** Submits the transcript into ChatView (same path as pressing Send). */
  onTranscript: (text: string) => Promise<boolean | void> | boolean | void;
  /** Optional callback fired when barge-in cancels the active turn. */
  onBargeIn?: () => void;
  /** Latest completed assistant reply — spoken when TTS playback is enabled. */
  lastAssistantReply?: string | null;
}

type VoiceMode = "ptt" | "hands-free";

function parseModelValue(value: string): { connectionId: string; modelId: string } {
  if (!value) return { connectionId: "", modelId: "" };
  const sep = value.indexOf("::");
  if (sep < 0) return { connectionId: value, modelId: "" };
  return { connectionId: value.slice(0, sep), modelId: value.slice(sep + 2) };
}

function firstOptionValue(groups: ReturnType<typeof buildModelPickerGroups>): string {
  for (const group of groups) {
    if (group.options.length > 0) return group.options[0].value;
  }
  return "";
}

export function VoiceBar({
  teamId,
  sessionId,
  agentStreaming = false,
  availableModels,
  catalogProviders = [],
  onTranscript,
  onBargeIn,
  lastAssistantReply,
}: VoiceBarProps) {
  const { t } = useI18n();
  const [mode, setMode] = useState<VoiceMode>("ptt");
  const [state, setState] = useState<VoiceState>("idle");
  const [error, setError] = useState<string | null>(null);
  const [listeningActive, setListeningActive] = useState(false);
  const [sttValue, setSttValue] = useState("");
  const [ttsValue, setTtsValue] = useState("");
  const [ttsEnabled, setTtsEnabled] = useState(false);

  const recorderRef = useRef<VoiceRecorder | null>(null);
  const playbackRef = useRef<AudioPlaybackHandle | null>(null);
  const mountedRef = useRef(true);
  const pttHeldRef = useRef(false);
  const listeningRef = useRef(false);
  const modeRef = useRef<VoiceMode>("ptt");
  const agentStreamingRef = useRef(agentStreaming);
  const onTranscriptRef = useRef(onTranscript);
  const onBargeInRef = useRef(onBargeIn);
  const bargeInFiredRef = useRef(false);
  const sttValueRef = useRef(sttValue);
  const ttsValueRef = useRef(ttsValue);
  const lastSpokenRef = useRef<string | null>(null);
  const handleSpeechStartRef = useRef<() => void>(() => undefined);
  const handleSpeechEndRef = useRef<(wav: Blob) => Promise<void>>(async () => undefined);

  agentStreamingRef.current = agentStreaming;
  onTranscriptRef.current = onTranscript;
  onBargeInRef.current = onBargeIn;
  modeRef.current = mode;
  listeningRef.current = listeningActive;
  sttValueRef.current = sttValue;
  ttsValueRef.current = ttsValue;

  const labels = useMemo(
    () => ({
      orgFallback: t("chat.orgConnections"),
      personalFallback: t("chat.myConnections"),
    }),
    [t],
  );

  const sttGroups = useMemo(
    () =>
      buildModelPickerGroups(availableModels ?? null, catalogProviders, labels, {
        capability: "stt",
      }),
    [availableModels, catalogProviders, labels],
  );
  const ttsGroups = useMemo(
    () =>
      buildModelPickerGroups(availableModels ?? null, catalogProviders, labels, {
        capability: "tts",
      }),
    [availableModels, catalogProviders, labels],
  );

  // Keep selections on an available option when models load/change.
  useEffect(() => {
    const valid = new Set(sttGroups.flatMap((group) => group.options.map((opt) => opt.value)));
    if (!sttValue || !valid.has(sttValue)) {
      const next = firstOptionValue(sttGroups);
      if (next) setSttValue(next);
    }
  }, [sttGroups, sttValue]);

  useEffect(() => {
    const valid = new Set(ttsGroups.flatMap((group) => group.options.map((opt) => opt.value)));
    if (!ttsValue || !valid.has(ttsValue)) {
      const next = firstOptionValue(ttsGroups);
      if (next) setTtsValue(next);
    }
  }, [ttsGroups, ttsValue]);

  const stopPlayback = useCallback(() => {
    if (playbackRef.current) {
      playbackRef.current.stop();
      playbackRef.current = null;
    }
  }, []);

  const triggerBargeIn = useCallback(() => {
    if (bargeInFiredRef.current) return;
    bargeInFiredRef.current = true;
    stopPlayback();
    if (teamId && sessionId) {
      void api.cancelSessionTurn(teamId, sessionId).catch(() => undefined);
    }
    onBargeInRef.current?.();
  }, [sessionId, stopPlayback, teamId]);

  const handleSpeechStart = useCallback(() => {
    setState("speaking");
    if (agentStreamingRef.current || playbackRef.current) {
      triggerBargeIn();
    }
  }, [triggerBargeIn]);

  const handleSpeechEnd = useCallback(
    async (wav: Blob) => {
      bargeInFiredRef.current = false;
      setState("transcribing");
      setError(null);
      try {
        const { connectionId, modelId } = parseModelValue(sttValueRef.current);
        const result = await api.transcribeAudio(wav, {
          model_connection_id: connectionId || undefined,
          model: modelId || undefined,
        });
        const text = (result?.text ?? "").trim();
        if (!text) {
          setError(t("voice.emptyTranscript"));
          setState(
            modeRef.current === "hands-free" && listeningRef.current ? "listening" : "idle",
          );
          return;
        }
        setState("thinking");
        await onTranscriptRef.current(text);
        if (agentStreamingRef.current) return;
        setState(
          modeRef.current === "hands-free" && listeningRef.current ? "listening" : "idle",
        );
      } catch (err) {
        if (!mountedRef.current) return;
        setError(err instanceof Error ? err.message : String(err));
        setState("error");
      }
    },
    [t],
  );

  handleSpeechStartRef.current = handleSpeechStart;
  handleSpeechEndRef.current = handleSpeechEnd;

  const ensureRecorder = useCallback(async (targetMode: VoiceMode): Promise<VoiceRecorder | null> => {
    if (recorderRef.current) return recorderRef.current;
    setError(null);
    try {
      const voiceModule = await import("../lib/voice");
      if (!mountedRef.current) return null;
      const recorder = new voiceModule.VoiceRecorder({
        mode: targetMode,
        callbacks: {
          onSpeechStart: () => handleSpeechStartRef.current(),
          onSpeechEnd: (wav) => void handleSpeechEndRef.current(wav),
          onError: (err) => {
            if (!mountedRef.current) return;
            setError(err.message);
            setState("error");
          },
        },
        startCapture: voiceModule.startMicCapture,
      });
      await recorder.start();
      if (!mountedRef.current) {
        recorder.destroy();
        return null;
      }
      recorderRef.current = recorder;
      return recorder;
    } catch (err) {
      if (mountedRef.current) {
        setError(err instanceof Error ? err.message : t("voice.micDenied"));
        setState("error");
      }
      return null;
    }
  }, [t]);

  const teardownRecorder = useCallback(() => {
    recorderRef.current?.destroy();
    recorderRef.current = null;
    pttHeldRef.current = false;
    setListeningActive(false);
  }, []);

  const selectMode = useCallback(
    (next: VoiceMode) => {
      if (next === modeRef.current) return;
      teardownRecorder();
      setMode(next);
      setState("idle");
      setError(null);
    },
    [teardownRecorder],
  );

  const toggleHandsFree = useCallback(async () => {
    if (listeningActive) {
      teardownRecorder();
      setState("idle");
      return;
    }
    setListeningActive(true);
    bargeInFiredRef.current = false;
    const recorder = await ensureRecorder("hands-free");
    if (!recorder) {
      setListeningActive(false);
      return;
    }
    setState("listening");
  }, [ensureRecorder, listeningActive, teardownRecorder]);

  const beginPtt = useCallback(async () => {
    if (pttHeldRef.current) return;
    pttHeldRef.current = true;
    bargeInFiredRef.current = false;
    setError(null);
    const recorder = await ensureRecorder("ptt");
    if (!recorder) {
      pttHeldRef.current = false;
      return;
    }
    if (!pttHeldRef.current) return;
    recorder.beginPtt();
    setState("speaking");
  }, [ensureRecorder]);

  const endPtt = useCallback(() => {
    if (!pttHeldRef.current) return;
    pttHeldRef.current = false;
    const recorder = recorderRef.current;
    if (!recorder) {
      setState("idle");
      return;
    }
    const emitted = recorder.endPtt();
    if (!emitted) setState("idle");
  }, []);

  // When the agent finishes streaming, leave the "thinking" state.
  useEffect(() => {
    if (agentStreaming) return;
    setState((current) => {
      if (current !== "thinking") return current;
      return modeRef.current === "hands-free" && listeningRef.current ? "listening" : "idle";
    });
  }, [agentStreaming]);

  // Optional TTS reply playback (lazy-loads the voice lib on demand).
  useEffect(() => {
    if (!ttsEnabled) return undefined;
    const reply = lastAssistantReply?.trim() ?? "";
    if (!reply || lastSpokenRef.current === reply) return undefined;
    lastSpokenRef.current = reply;
    let cancelled = false;
    const speak = async () => {
      try {
        const { connectionId, modelId } = parseModelValue(ttsValueRef.current);
        const blob = await api.synthesizeSpeech({
          text: reply,
          model_connection_id: connectionId || undefined,
          model: modelId || undefined,
        });
        if (cancelled || !mountedRef.current) return;
        const voiceModule = await import("../lib/voice");
        if (cancelled || !mountedRef.current) return;
        const playback = voiceModule.playAudioBlob(blob);
        playbackRef.current = playback;
        setState("speaking");
        void playback.ended.then(() => {
          if (playbackRef.current === playback) playbackRef.current = null;
          if (!mountedRef.current) return;
          setState((current) =>
            current === "speaking"
              ? modeRef.current === "hands-free" && listeningRef.current
                ? "listening"
                : "idle"
              : current,
          );
        });
      } catch (err) {
        if (!cancelled && mountedRef.current) {
          setError(err instanceof Error ? err.message : String(err));
          setState("error");
        }
      }
    };
    void speak();
    return () => {
      cancelled = true;
    };
  }, [lastAssistantReply, ttsEnabled]);

  // Clean teardown on unmount.
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      recorderRef.current?.destroy();
      recorderRef.current = null;
      playbackRef.current?.stop();
      playbackRef.current = null;
    };
  }, []);

  const statusKey =
    state === "listening"
      ? "voice.listening"
      : state === "speaking"
        ? "voice.speaking"
        : state === "transcribing"
          ? "voice.transcribing"
          : state === "thinking"
            ? "voice.thinking"
            : state === "error"
              ? "voice.error"
              : "voice.idle";

  const micActive = mode === "hands-free" ? listeningActive : state === "speaking";
  const hasSttModel = sttGroups.length > 0;

  return (
    <div
      data-testid="voice-bar"
      className="ovo-panel mb-2 flex flex-wrap items-center gap-2 px-3 py-2"
      style={{ borderLeft: "3px solid var(--accent)" }}
    >
      <span className="text-xs font-semibold" style={{ color: "var(--ink-primary)" }}>
        {t("voice.title")}
      </span>

      <div className="flex items-center gap-1" role="group" aria-label={t("voice.title")}>
        <button
          type="button"
          data-testid="voice-mode-ptt"
          aria-pressed={mode === "ptt"}
          onClick={() => selectMode("ptt")}
          className="ovo-btn text-[11px]"
          style={
            mode === "ptt"
              ? { padding: "0.1rem 0.45rem", borderColor: "var(--accent)", color: "var(--accent-ink)" }
              : { padding: "0.1rem 0.45rem" }
          }
        >
          {t("voice.modePtt")}
        </button>
        <button
          type="button"
          data-testid="voice-mode-hands-free"
          aria-pressed={mode === "hands-free"}
          onClick={() => selectMode("hands-free")}
          className="ovo-btn text-[11px]"
          style={
            mode === "hands-free"
              ? { padding: "0.1rem 0.45rem", borderColor: "var(--accent)", color: "var(--accent-ink)" }
              : { padding: "0.1rem 0.45rem" }
          }
        >
          {t("voice.modeHandsFree")}
        </button>
      </div>

      {mode === "hands-free" ? (
        <button
          type="button"
          data-testid="voice-mic-button"
          aria-label={listeningActive ? t("voice.stop") : t("voice.start")}
          title={hasSttModel ? t("voice.handsFreeHint") : t("voice.noSttModel")}
          aria-pressed={listeningActive}
          disabled={!hasSttModel}
          onClick={() => void toggleHandsFree()}
          className={`flex h-11 min-w-11 items-center justify-center rounded-full px-4 text-xs font-semibold transition-colors${hasSttModel ? "" : " cursor-not-allowed opacity-50"}`}
          style={{
            backgroundColor: listeningActive ? "var(--accent)" : "var(--bg-subtle)",
            color: listeningActive ? "#fff" : "var(--ink-primary)",
            border: "1px solid var(--border-strong)",
          }}
        >
          {listeningActive ? t("voice.stop") : t("voice.start")}
        </button>
      ) : (
        <button
          type="button"
          data-testid="voice-mic-button"
          aria-label={t("voice.holdToTalk")}
          title={hasSttModel ? t("voice.pttHint") : t("voice.noSttModel")}
          aria-pressed={micActive}
          disabled={!hasSttModel}
          onPointerDown={(event) => {
            event.preventDefault();
            if (!hasSttModel) return;
            void beginPtt();
          }}
          onPointerUp={(event) => {
            event.preventDefault();
            endPtt();
          }}
          onPointerCancel={() => endPtt()}
          onPointerLeave={() => endPtt()}
          onKeyDown={(event) => {
            if ((event.key === " " || event.key === "Enter") && !event.repeat) {
              event.preventDefault();
              if (!hasSttModel) return;
              void beginPtt();
            }
          }}
          onKeyUp={(event) => {
            if (event.key === " " || event.key === "Enter") {
              event.preventDefault();
              endPtt();
            }
          }}
          className={`flex h-11 min-w-11 items-center justify-center rounded-full px-4 text-xs font-semibold transition-colors${hasSttModel ? "" : " cursor-not-allowed opacity-50"}`}
          style={{
            backgroundColor: micActive ? "var(--accent)" : "var(--bg-subtle)",
            color: micActive ? "#fff" : "var(--ink-primary)",
            border: "1px solid var(--border-strong)",
          }}
        >
          {micActive ? t("voice.speaking") : t("voice.holdToTalk")}
        </button>
      )}

      <span
        data-testid="voice-status"
        data-state={state}
        className="ovo-badge"
        style={
          state === "error"
            ? { backgroundColor: "var(--danger-soft)", color: "var(--danger)" }
            : state === "listening" || state === "speaking"
              ? { backgroundColor: "var(--accent-soft)", color: "var(--accent-ink)" }
              : undefined
        }
      >
        {t(statusKey)}
      </span>

      <div className="flex min-w-0 flex-wrap items-center gap-1.5">
        <span className="text-[11px]" style={{ color: "var(--ink-muted)" }}>
          {t("voice.sttModel")}:
        </span>
        {sttGroups.length > 0 ? (
          <ModelPicker
            groups={sttGroups}
            value={sttValue}
            onChange={setSttValue}
            capability="stt"
            compact
            triggerTestId="voice-stt-model"
            popoverTestId="voice-stt-model-popover"
            ariaLabel={t("voice.sttModel")}
          />
        ) : (
          <span
            data-testid="voice-no-stt"
            className="flex items-center gap-1.5 text-[11px]"
            style={{ color: "var(--ink-muted)" }}
          >
            <span>{t("voice.noSttModel")}</span>
            <a
              href="#/settings?modelCategory=stt"
              data-testid="voice-configure-stt"
              className="no-underline"
              style={{ color: "var(--accent-ink)" }}
            >
              {t("voice.configure")}
            </a>
          </span>
        )}
      </div>

      <label
        className="flex items-center gap-1.5 text-[11px]"
        style={{ color: "var(--ink-secondary)" }}
        title={ttsGroups.length === 0 ? t("voice.noTtsModel") : undefined}
      >
        <input
          type="checkbox"
          data-testid="voice-tts-toggle"
          checked={ttsEnabled}
          disabled={ttsGroups.length === 0}
          onChange={(event) => setTtsEnabled(event.target.checked)}
        />
        {t("voice.ttsToggle")}
      </label>

      {ttsEnabled && ttsGroups.length > 0 && (
        <ModelPicker
          groups={ttsGroups}
          value={ttsValue}
          onChange={setTtsValue}
          capability="tts"
          compact
          triggerTestId="voice-tts-model"
          popoverTestId="voice-tts-model-popover"
          ariaLabel={t("voice.ttsModel")}
        />
      )}

      <span className="w-full text-[11px]" style={{ color: "var(--ink-muted)" }}>
        {mode === "ptt" ? t("voice.pttHint") : t("voice.handsFreeHint")}
      </span>

      {error && (
        <div
          data-testid="voice-error"
          className="w-full text-xs"
          style={{ color: "var(--danger)" }}
        >
          {error}
        </div>
      )}
    </div>
  );
}
