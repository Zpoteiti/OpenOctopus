/**
 * Voice Step 2 — full-duplex realtime call transport (lazy-loaded on call).
 *
 * - `openai_realtime`: direct browser WebRTC (`RTCPeerConnection` + data
 *   channel) to OpenAI Realtime using an ephemeral `client_secret`. Audio never
 *   transits the VPS.
 * - `gemini_live`: direct browser WebSocket to Gemini Live with the ephemeral
 *   token.
 * - Bridges two thin tool calls locally in the browser:
 *     · `check_device_status` -> live `/teams/{teamId}/devices` summary
 *     · `ask_ovo_brain({ task })` -> submits into the active OvO session and
 *       forwards the answer text back to the Realtime channel.
 */

import { api } from "./api";
import type { Device, RealtimeTokenResponse } from "./types";

export type RealtimeCallState = "idle" | "connecting" | "active" | "ended" | "error";

export interface RealtimeTranscriptEntry {
  id: string;
  role: "user" | "assistant" | "system";
  text: string;
  at: number;
}

export interface RealtimeToolLogEntry {
  id: string;
  name: string;
  args: unknown;
  output: string;
  ok: boolean;
  at: number;
}

export interface RealtimeToolCall {
  callId: string;
  name: string;
  args: unknown;
}

export interface RealtimeToolResult {
  callId: string;
  name: string;
  output: string;
}

export type RealtimeToolDispatcher = (call: RealtimeToolCall) => Promise<RealtimeToolResult>;

export interface RealtimeToolBridgeOptions {
  teamId: string;
  sessionId?: string | null;
  listDevices?: (teamId: string) => Promise<Device[]>;
  askOvoBrain?: (task: string) => Promise<string>;
}

function parseToolArgs(args: unknown): Record<string, unknown> {
  if (!args) return {};
  if (typeof args === "string") {
    try {
      const parsed: unknown = JSON.parse(args);
      return parsed && typeof parsed === "object" ? (parsed as Record<string, unknown>) : {};
    } catch {
      return {};
    }
  }
  if (typeof args === "object") return args as Record<string, unknown>;
  return {};
}

/** Compact online/capability summary for `check_device_status`. */
export function summarizeDeviceStatus(devices: Device[]): string {
  const list = Array.isArray(devices) ? devices : [];
  const online = list.filter((device) => device.online).length;
  return JSON.stringify({
    online,
    total: list.length,
    devices: list.map((device) => ({
      id: device.id,
      name: device.display_name ?? device.name,
      platform: device.platform,
      online: Boolean(device.online),
      capabilities: {
        exec: Boolean(device.allow_exec),
        file_write: Boolean(device.allow_file_write),
        web_fetch: Boolean(device.allow_web_fetch),
        browser: Boolean(device.allow_browser),
        screen: Boolean(device.allow_screen),
        input: Boolean(device.allow_input),
      },
    })),
  });
}

export function createRealtimeToolDispatcher(
  options: RealtimeToolBridgeOptions,
): RealtimeToolDispatcher {
  const listDevices = options.listDevices ?? ((teamId: string) => api.listDevices(teamId));
  const askOvoBrain =
    options.askOvoBrain ??
    (async (task: string): Promise<string> => {
      if (!options.sessionId) {
        return JSON.stringify({ ok: false, error: "no active OvO session" });
      }
      await api.postMessage(options.teamId, options.sessionId, task);
      return JSON.stringify({
        ok: true,
        status: "submitted",
        message: "Task submitted to OvO; the answer is streaming in the active chat.",
      });
    });

  return async (call: RealtimeToolCall): Promise<RealtimeToolResult> => {
    const args = parseToolArgs(call.args);
    try {
      if (call.name === "check_device_status") {
        const devices = await listDevices(options.teamId);
        return {
          callId: call.callId,
          name: call.name,
          output: summarizeDeviceStatus(Array.isArray(devices) ? devices : []),
        };
      }
      if (call.name === "ask_ovo_brain") {
        const task = String(args.task ?? args.prompt ?? args.query ?? "").trim();
        if (!task) {
          return {
            callId: call.callId,
            name: call.name,
            output: JSON.stringify({ ok: false, error: "task is required" }),
          };
        }
        const result = await askOvoBrain(task);
        const output = typeof result === "string" ? result : JSON.stringify(result ?? "");
        return { callId: call.callId, name: call.name, output };
      }
      return {
        callId: call.callId,
        name: call.name,
        output: JSON.stringify({ ok: false, error: `unknown tool: ${call.name}` }),
      };
    } catch (error) {
      return {
        callId: call.callId,
        name: call.name,
        output: JSON.stringify({
          ok: false,
          error: error instanceof Error ? error.message : String(error),
        }),
      };
    }
  };
}

/** Convenience wrapper for one-off tool dispatch. */
export function dispatchRealtimeToolCall(
  call: RealtimeToolCall,
  options: RealtimeToolBridgeOptions,
): Promise<RealtimeToolResult> {
  return createRealtimeToolDispatcher(options)(call);
}

export interface StartRealtimeCallOptions {
  token: RealtimeTokenResponse;
  teamId: string;
  sessionId?: string | null;
  voice?: string | null;
  askOvoBrain?: (task: string) => Promise<string>;
  listDevices?: (teamId: string) => Promise<Device[]>;
  dispatchToolCall?: RealtimeToolDispatcher;
  onState?: (state: RealtimeCallState) => void;
  onStatus?: (status: string) => void;
  onTranscript?: (entry: RealtimeTranscriptEntry) => void;
  onToolCall?: (entry: RealtimeToolLogEntry) => void;
  onError?: (message: string) => void;
}

export interface RealtimeCallHandle {
  provider: RealtimeTokenResponse["provider"];
  setMuted: (muted: boolean) => void;
  stop: () => void;
}

function normalizeOpenAiTool(tool: Record<string, unknown>): Record<string, unknown> {
  const nested =
    tool.function && typeof tool.function === "object"
      ? (tool.function as Record<string, unknown>)
      : null;
  const source = nested ?? tool;
  const name = typeof source.name === "string" ? source.name : "tool";
  const parameters =
    source.parameters && typeof source.parameters === "object"
      ? source.parameters
      : source.input_schema && typeof source.input_schema === "object"
        ? source.input_schema
        : { type: "object", properties: {} };
  return {
    type: "function",
    name,
    description: typeof source.description === "string" ? source.description : undefined,
    parameters,
  };
}

function normalizeGeminiTool(tool: Record<string, unknown>): Record<string, unknown> {
  const nested =
    tool.function && typeof tool.function === "object"
      ? (tool.function as Record<string, unknown>)
      : null;
  const source = nested ?? tool;
  const name = typeof source.name === "string" ? source.name : "tool";
  const parameters =
    source.parameters && typeof source.parameters === "object"
      ? source.parameters
      : source.input_schema && typeof source.input_schema === "object"
        ? source.input_schema
        : { type: "object", properties: {} };
  return {
    name,
    description: typeof source.description === "string" ? source.description : undefined,
    parameters,
  };
}

function encodePcm16Base64(samples: Float32Array): string {
  const buffer = new ArrayBuffer(samples.length * 2);
  const view = new DataView(buffer);
  for (let i = 0; i < samples.length; i += 1) {
    const clamped = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(i * 2, clamped < 0 ? Math.round(clamped * 0x8000) : Math.round(clamped * 0x7fff), true);
  }
  const bytes = new Uint8Array(buffer);
  let binary = "";
  const chunkSize = 0x8000;
  for (let i = 0; i < bytes.length; i += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunkSize));
  }
  return typeof btoa === "function" ? btoa(binary) : "";
}

function decodeBase64ToPcm16(base64: string): Float32Array {
  if (typeof atob !== "function") return new Float32Array(0);
  const binary = atob(base64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  const view = new DataView(bytes.buffer);
  const samples = new Float32Array(Math.floor(bytes.length / 2));
  for (let i = 0; i < samples.length; i += 1) {
    const value = view.getInt16(i * 2, true);
    samples[i] = value < 0 ? value / 0x8000 : value / 0x7fff;
  }
  return samples;
}

function buildGeminiWsUrl(endpointUrl: string, clientSecret: string): string {
  try {
    const url = new URL(endpointUrl);
    if (!url.searchParams.has("access_token") && !url.searchParams.has("key")) {
      url.searchParams.set("access_token", clientSecret);
    }
    return url.toString();
  } catch {
    const sep = endpointUrl.includes("?") ? "&" : "?";
    return `${endpointUrl}${sep}access_token=${encodeURIComponent(clientSecret)}`;
  }
}

interface GeminiPcmPlayer {
  push: (base64: string, mimeType?: string) => void;
  stop: () => void;
}

function createGeminiPcmPlayer(): GeminiPcmPlayer {
  const root = typeof window !== "undefined" ? (window as unknown as { AudioContext?: typeof AudioContext; webkitAudioContext?: typeof AudioContext }) : null;
  const AudioCtor = root?.AudioContext ?? root?.webkitAudioContext;
  let context: AudioContext | null = null;
  const sources = new Set<AudioBufferSourceNode>();
  const stop = () => {
    for (const source of sources) {
      try {
        source.stop();
      } catch {
        // ignore
      }
    }
    sources.clear();
    if (context && typeof context.close === "function") {
      try {
        void Promise.resolve(context.close()).catch(() => undefined);
      } catch {
        // ignore
      }
    }
    context = null;
  };
  return {
    push: (base64, mimeType) => {
      if (!AudioCtor) return;
      try {
        if (!context) context = new AudioCtor();
        const samples = decodeBase64ToPcm16(base64);
        if (samples.length === 0) return;
        const rateMatch = /rate=(\d+)/.exec(mimeType ?? "");
        const sampleRate = rateMatch ? Number(rateMatch[1]) : 24000;
        const buffer = context.createBuffer(1, samples.length, sampleRate);
        buffer.copyToChannel(samples, 0);
        const source = context.createBufferSource();
        source.buffer = buffer;
        source.connect(context.destination);
        source.onended = () => sources.delete(source);
        sources.add(source);
        source.start();
      } catch {
        // Audio playback is best-effort; tool bridging still works.
      }
    },
    stop,
  };
}

async function startGeminiMicStreamer(
  ws: WebSocket,
  isMuted: () => boolean,
): Promise<{ stop: () => void }> {
  const stopNoop = { stop: () => undefined };
  if (
    typeof navigator === "undefined" ||
    !navigator.mediaDevices ||
    typeof navigator.mediaDevices.getUserMedia !== "function"
  ) {
    return stopNoop;
  }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    const root = window as unknown as { AudioContext?: typeof AudioContext; webkitAudioContext?: typeof AudioContext };
    const AudioCtor = root.AudioContext ?? root.webkitAudioContext;
    if (!AudioCtor) {
      stream.getTracks().forEach((track) => track.stop());
      return stopNoop;
    }
    const context = new AudioCtor();
    const source = context.createMediaStreamSource(stream);
    const processor = context.createScriptProcessor(4096, 1, 1);
    const sink = context.createGain();
    sink.gain.value = 0;
    processor.onaudioprocess = (event: AudioProcessingEvent) => {
      if (isMuted()) return;
      if (ws.readyState !== 1) return;
      const input = event.inputBuffer.getChannelData(0);
      const pcm16 = encodePcm16Base64(input);
      if (!pcm16) return;
      try {
        ws.send(
          JSON.stringify({
            realtimeInput: {
              mediaChunks: [
                {
                  mimeType: `audio/pcm;rate=${context.sampleRate || 16000}`,
                  data: pcm16,
                },
              ],
            },
          }),
        );
      } catch {
        // Ignore send failures on a closing socket.
      }
    };
    source.connect(processor);
    processor.connect(sink);
    sink.connect(context.destination);
    return {
      stop: () => {
        processor.onaudioprocess = null;
        try {
          source.disconnect();
        } catch {
          // ignore
        }
        try {
          processor.disconnect();
        } catch {
          // ignore
        }
        try {
          sink.disconnect();
        } catch {
          // ignore
        }
        stream.getTracks().forEach((track) => track.stop());
        if (typeof context.close === "function") {
          try {
            void Promise.resolve(context.close()).catch(() => undefined);
          } catch {
            // ignore
          }
        }
      },
    };
  } catch {
    return stopNoop;
  }
}

function parseRealtimeJson(data: unknown): Record<string, unknown> | null {
  try {
    if (typeof data === "string") return JSON.parse(data) as Record<string, unknown>;
    if (data instanceof ArrayBuffer) {
      return JSON.parse(new TextDecoder().decode(data)) as Record<string, unknown>;
    }
    if (typeof Blob !== "undefined" && data instanceof Blob) return null; // handled async elsewhere
    return null;
  } catch {
    return null;
  }
}

/**
 * Start a direct-to-provider realtime call. Resolves once the transport is
 * created; teardown is fully handled by `handle.stop()`.
 */
export async function startRealtimeCall(
  options: StartRealtimeCallOptions,
): Promise<RealtimeCallHandle> {
  const { token } = options;
  const dispatchToolCall =
    options.dispatchToolCall ??
    createRealtimeToolDispatcher({
      teamId: options.teamId,
      sessionId: options.sessionId,
      askOvoBrain: options.askOvoBrain,
      listDevices: options.listDevices,
    });

  let stopped = false;
  let muted = false;
  let entryCounter = 0;
  const nextId = (prefix: string) => `${prefix}-${Date.now()}-${(entryCounter += 1)}`;

  const emitState = (state: RealtimeCallState) => {
    if (!stopped || state === "ended") options.onState?.(state);
  };
  const emitTranscript = (role: RealtimeTranscriptEntry["role"], text: string) => {
    const trimmed = text.trim();
    if (!trimmed) return;
    options.onTranscript?.({ id: nextId("t"), role, text: trimmed, at: Date.now() });
  };
  const runToolCall = async (
    call: RealtimeToolCall,
    sendOutput: (result: RealtimeToolResult) => void | Promise<void>,
  ) => {
    const result = await dispatchToolCall(call);
    const ok = !/"ok"\s*:\s*false/.test(result.output);
    options.onToolCall?.({
      id: nextId("tool"),
      name: result.name,
      args: parseToolArgs(call.args),
      output: result.output,
      ok,
      at: Date.now(),
    });
    try {
      await sendOutput(result);
    } catch {
      // Channel may have closed while the tool was running.
    }
  };

  emitState("connecting");
  options.onStatus?.(
    token.provider === "openai_realtime"
      ? "Connecting directly to OpenAI Realtime (WebRTC)…"
      : "Connecting directly to Gemini Live (WebSocket)…",
  );

  if (token.provider === "openai_realtime") {
    if (typeof RTCPeerConnection === "undefined") {
      const message = "WebRTC is not available in this environment";
      options.onError?.(message);
      emitState("error");
      throw new Error(message);
    }
    const pc = new RTCPeerConnection();
    const dataChannel = pc.createDataChannel("oai-events");
    let localStream: MediaStream | null = null;
    let audioEl: HTMLAudioElement | null = null;

    const sendOpenAi = (payload: Record<string, unknown>) => {
      if (dataChannel.readyState === "open") {
        dataChannel.send(JSON.stringify(payload));
      }
    };

    const sendToolOutput = (result: RealtimeToolResult) => {
      sendOpenAi({
        type: "conversation.item.create",
        item: {
          type: "function_call_output",
          call_id: result.callId,
          output: result.output,
        },
      });
      sendOpenAi({ type: "response.create" });
    };

    const handleOpenAiEvent = (payload: Record<string, unknown>) => {
      const type = typeof payload.type === "string" ? payload.type : "";
      if (type === "conversation.item.input_audio_transcription.completed") {
        emitTranscript("user", String(payload.transcript ?? ""));
        return;
      }
      if (
        type === "response.audio_transcript.done" ||
        type === "response.output_audio_transcript.done"
      ) {
        emitTranscript("assistant", String(payload.transcript ?? ""));
        return;
      }
      if (type === "response.output_text.done") {
        emitTranscript("assistant", String(payload.text ?? ""));
        return;
      }
      if (type === "response.function_call_arguments.done") {
        const callId = String(payload.call_id ?? payload.item_id ?? nextId("call"));
        const name = String(payload.name ?? "");
        if (!name) return;
        void runToolCall({ callId, name, args: payload.arguments }, sendToolOutput);
        return;
      }
      if (type === "error") {
        const error = payload.error as Record<string, unknown> | undefined;
        options.onError?.(String(error?.message ?? "realtime error"));
      }
    };

    dataChannel.onopen = () => {
      if (stopped) return;
      emitState("active");
      options.onStatus?.("Connected to OpenAI Realtime (direct WebRTC)");
      const tools = (token.tools_schema ?? []).map((tool) =>
        normalizeOpenAiTool(tool as Record<string, unknown>),
      );
      sendOpenAi({
        type: "session.update",
        session: {
          modalities: ["audio", "text"],
          voice: options.voice ?? undefined,
          instructions:
            "You are OvO voice assistant. Use check_device_status for device questions and ask_ovo_brain for anything that needs the user's OvO agent, memory, or tools. Speak answers naturally and concisely.",
          tools,
          tool_choice: "auto",
        },
      });
    };
    dataChannel.onmessage = (event: MessageEvent) => {
      if (stopped) return;
      const payload = parseRealtimeJson(event.data);
      if (payload) handleOpenAiEvent(payload);
    };
    dataChannel.onerror = () => {
      options.onError?.("Realtime data channel error");
    };

    pc.ontrack = (event: RTCTrackEvent) => {
      try {
        const stream = event.streams[0] ?? new MediaStream([event.track]);
        audioEl = new Audio();
        audioEl.autoplay = true;
        audioEl.srcObject = stream;
        void audioEl.play?.().catch(() => undefined);
      } catch {
        // Best-effort playback.
      }
    };

    try {
      if (
        typeof navigator !== "undefined" &&
        navigator.mediaDevices &&
        typeof navigator.mediaDevices.getUserMedia === "function"
      ) {
        localStream = await navigator.mediaDevices.getUserMedia({
          audio: { echoCancellation: true, noiseSuppression: true },
        });
        for (const track of localStream.getAudioTracks()) {
          pc.addTrack(track, localStream);
        }
      }
      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);
      const response = await fetch(token.endpoint_url, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${token.client_secret}`,
          "Content-Type": "application/sdp",
        },
        body: offer.sdp ?? "",
      });
      if (!response.ok) {
        const detail = await response.text().catch(() => "");
        throw new Error(`OpenAI Realtime SDP exchange failed (${response.status})${detail ? `: ${detail}` : ""}`);
      }
      const answerSdp = await response.text();
      await pc.setRemoteDescription({ type: "answer", sdp: answerSdp });
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      options.onError?.(message);
      emitState("error");
      try {
        dataChannel.close();
        pc.close();
      } catch {
        // ignore
      }
      localStream?.getTracks().forEach((track) => track.stop());
      throw error;
    }

    return {
      provider: token.provider,
      setMuted: (nextMuted: boolean) => {
        muted = nextMuted;
        localStream?.getAudioTracks().forEach((track) => {
          track.enabled = !muted;
        });
      },
      stop: () => {
        if (stopped) return;
        stopped = true;
        try {
          dataChannel.close();
        } catch {
          // ignore
        }
        try {
          pc.close();
        } catch {
          // ignore
        }
        localStream?.getTracks().forEach((track) => track.stop());
        if (audioEl) {
          try {
            audioEl.pause();
            audioEl.srcObject = null;
          } catch {
            // ignore
          }
        }
        options.onState?.("ended");
        options.onStatus?.("Call ended");
      },
    };
  }

  // -- Gemini Live (direct WebSocket) ------------------------------------------
  if (typeof WebSocket === "undefined") {
    const message = "WebSocket is not available in this environment";
    options.onError?.(message);
    emitState("error");
    throw new Error(message);
  }
  const wsUrl = buildGeminiWsUrl(token.endpoint_url, token.client_secret);
  const ws = new WebSocket(wsUrl);
  ws.binaryType = "arraybuffer";
  let micHandle: { stop: () => void } | null = null;
  const pcmPlayer = createGeminiPcmPlayer();

  const sendGemini = (payload: Record<string, unknown>) => {
    if (ws.readyState === 1) {
      try {
        ws.send(JSON.stringify(payload));
      } catch {
        // ignore
      }
    }
  };

  const sendGeminiToolResponse = (result: RealtimeToolResult) => {
    sendGemini({
      toolResponse: {
        functionResponses: [
          {
            id: result.callId,
            name: result.name,
            response: { result: result.output },
          },
        ],
      },
    });
  };

  const handleGeminiPayload = (payload: Record<string, unknown>) => {
    if (payload.setupComplete) {
      options.onStatus?.("Connected to Gemini Live (direct WebSocket)");
      return;
    }
    const serverContent = payload.serverContent as Record<string, unknown> | undefined;
    if (serverContent) {
      const inputTranscription = serverContent.inputTranscription as
        | Record<string, unknown>
        | undefined;
      if (typeof inputTranscription?.text === "string") {
        emitTranscript("user", inputTranscription.text);
      }
      const outputTranscription = serverContent.outputTranscription as
        | Record<string, unknown>
        | undefined;
      if (typeof outputTranscription?.text === "string") {
        emitTranscript("assistant", outputTranscription.text);
      }
      const modelTurn = serverContent.modelTurn as Record<string, unknown> | undefined;
      const parts = Array.isArray(modelTurn?.parts) ? (modelTurn.parts as Array<Record<string, unknown>>) : [];
      for (const part of parts) {
        const inlineData = part.inlineData as Record<string, unknown> | undefined;
        if (inlineData && typeof inlineData.data === "string") {
          pcmPlayer.push(inlineData.data, String(inlineData.mimeType ?? ""));
        } else if (typeof part.text === "string" && part.text.trim()) {
          emitTranscript("assistant", part.text);
        }
      }
    }
    const toolCall = payload.toolCall as Record<string, unknown> | undefined;
    const functionCalls = Array.isArray(toolCall?.functionCalls)
      ? (toolCall.functionCalls as Array<Record<string, unknown>>)
      : [];
    for (const fnCall of functionCalls) {
      const callId = String(fnCall.id ?? nextId("call"));
      const name = String(fnCall.name ?? "");
      if (!name) continue;
      void runToolCall(
        { callId, name, args: fnCall.args },
        sendGeminiToolResponse,
      );
    }
    const goAway = payload.goAway as Record<string, unknown> | undefined;
    if (goAway) {
      options.onStatus?.("Gemini Live session is ending soon");
    }
  };

  ws.onopen = () => {
    if (stopped) return;
    emitState("active");
    const model = token.model.startsWith("models/") ? token.model : `models/${token.model}`;
    sendGemini({
      setup: {
        model,
        generationConfig: { responseModalities: ["AUDIO"] },
        systemInstruction: {
          parts: [
            {
              text: "You are OvO voice assistant. Use check_device_status for device questions and ask_ovo_brain for anything that needs the user's OvO agent, memory, or tools. Speak answers naturally and concisely.",
            },
          ],
        },
        tools: [
          {
            functionDeclarations: (token.tools_schema ?? []).map((tool) =>
              normalizeGeminiTool(tool as Record<string, unknown>),
            ),
          },
        ],
      },
    });
    void startGeminiMicStreamer(ws, () => muted).then((handle) => {
      if (stopped) handle.stop();
      else micHandle = handle;
    });
  };
  ws.onmessage = (event: MessageEvent) => {
    if (stopped) return;
    const handleData = (data: unknown) => {
      const payload = parseRealtimeJson(data);
      if (payload) handleGeminiPayload(payload);
    };
    if (typeof Blob !== "undefined" && event.data instanceof Blob) {
      void event.data.text().then((text) => handleData(text));
    } else {
      handleData(event.data);
    }
  };
  ws.onerror = () => {
    if (stopped) return;
    options.onError?.("Gemini Live WebSocket error");
    emitState("error");
  };
  ws.onclose = () => {
    if (stopped) return;
    stopped = true;
    micHandle?.stop();
    micHandle = null;
    pcmPlayer.stop();
    options.onState?.("ended");
    options.onStatus?.("Call ended");
  };

  return {
    provider: token.provider,
    setMuted: (nextMuted: boolean) => {
      muted = nextMuted;
    },
    stop: () => {
      if (stopped) return;
      stopped = true;
      micHandle?.stop();
      micHandle = null;
      pcmPlayer.stop();
      try {
        ws.close();
      } catch {
        // ignore
      }
      options.onState?.("ended");
      options.onStatus?.("Call ended");
    },
  };
}
