/**
 * Voice Step 1 — lazy-loaded WebAudio capture (16 kHz mono, 20 ms frames),
 * pluggable VAD (optional Silero WASM global hook + built-in energy/ZCR
 * fallback), WAV encoding, push-to-talk / hands-free utterance assembly and
 * optional TTS blob playback.
 *
 * This module is intentionally dependency-free: it is dynamically imported
 * only when the user activates the mic so the initial page bundle stays lean.
 */

export const TARGET_SAMPLE_RATE = 16000;
export const VOICE_FRAME_MS = 20;
export const VOICE_FRAME_SAMPLES = Math.round((TARGET_SAMPLE_RATE * VOICE_FRAME_MS) / 1000);

export type VoiceState = "idle" | "listening" | "speaking" | "transcribing" | "thinking" | "error";

export interface VadEngine {
  readonly name: string;
  isSpeech: (frame: Float32Array, sampleRate: number) => boolean | Promise<boolean>;
  reset?: () => void;
}

export interface EnergyVadOptions {
  rmsThreshold?: number;
  maxZeroCrossingRate?: number;
}

/**
 * Built-in energy + zero-crossing-rate VAD. Deterministic, tiny, works in
 * every browser and Vitest/jsdom without WASM.
 */
export class EnergyVad implements VadEngine {
  readonly name = "energy-zcr";
  private readonly rmsThreshold: number;
  private readonly maxZeroCrossingRate: number;

  constructor(options: EnergyVadOptions = {}) {
    this.rmsThreshold = options.rmsThreshold ?? 0.015;
    this.maxZeroCrossingRate = options.maxZeroCrossingRate ?? 0.4;
  }

  isSpeech(frame: Float32Array): boolean {
    if (!frame || frame.length === 0) return false;
    let sumSquares = 0;
    let crossings = 0;
    let previous = frame[0];
    for (let i = 0; i < frame.length; i += 1) {
      const sample = frame[i];
      sumSquares += sample * sample;
      if (i > 0 && ((sample >= 0 && previous < 0) || (sample < 0 && previous >= 0))) {
        crossings += 1;
      }
      previous = sample;
    }
    const rms = Math.sqrt(sumSquares / frame.length);
    const zcr = frame.length > 1 ? crossings / (frame.length - 1) : 0;
    return rms >= this.rmsThreshold && zcr <= this.maxZeroCrossingRate;
  }

  reset(): void {
    // Stateless.
  }
}

interface SileroHook {
  isSpeech?: (frame: Float32Array, sampleRate: number) => boolean | Promise<boolean>;
  process?: (
    frame: Float32Array,
    sampleRate: number,
  ) =>
    | boolean
    | Promise<boolean>
    | { speech?: boolean; probability?: number }
    | Promise<{ speech?: boolean; probability?: number }>;
  reset?: () => void;
}

function getSileroHook(): SileroHook | null {
  const root = globalThis as unknown as Record<string, unknown>;
  const candidates: unknown[] = [
    root.__OVO_SILERO_VAD__,
    root.ovoSileroVad,
    typeof window !== "undefined"
      ? (window as unknown as Record<string, unknown>).ovoSileroVad
      : undefined,
    typeof window !== "undefined"
      ? (window as unknown as Record<string, unknown>).__OVO_SILERO_VAD__
      : undefined,
  ];
  for (const candidate of candidates) {
    if (
      candidate &&
      typeof candidate === "object" &&
      (typeof (candidate as SileroHook).isSpeech === "function" ||
        typeof (candidate as SileroHook).process === "function")
    ) {
      return candidate as SileroHook;
    }
  }
  return null;
}

class SileroVadAdapter implements VadEngine {
  readonly name = "silero";
  private readonly hook: SileroHook;
  private readonly fallback: EnergyVad;

  constructor(hook: SileroHook, fallback: EnergyVad) {
    this.hook = hook;
    this.fallback = fallback;
  }

  async isSpeech(frame: Float32Array, sampleRate: number): Promise<boolean> {
    try {
      if (typeof this.hook.isSpeech === "function") {
        return Boolean(await this.hook.isSpeech(frame, sampleRate));
      }
      if (typeof this.hook.process === "function") {
        const result = await this.hook.process(frame, sampleRate);
        if (typeof result === "boolean") return result;
        if (result && typeof result === "object") {
          if (typeof result.speech === "boolean") return result.speech;
          if (typeof result.probability === "number") return result.probability >= 0.5;
        }
      }
    } catch {
      // Broken/partial hook: fall back to the built-in detector.
    }
    return this.fallback.isSpeech(frame);
  }

  reset(): void {
    try {
      this.hook.reset?.();
    } catch {
      // Ignore hook reset failures.
    }
    this.fallback.reset();
  }
}

/**
 * Attempts to pick up an optional Silero VAD WASM hook (provided globally or
 * via a lazy loader) and falls back cleanly to the built-in EnergyVad. Never
 * throws when the hook is absent.
 */
export async function loadVadEngine(): Promise<VadEngine> {
  const root = globalThis as unknown as Record<string, unknown>;
  const loader = root.__OVO_SILERO_VAD_LOADER__;
  if (typeof loader === "function") {
    try {
      const loaded = (await (loader as () => Promise<unknown> | unknown)()) as SileroHook | null;
      if (
        loaded &&
        typeof loaded === "object" &&
        (typeof loaded.isSpeech === "function" || typeof loaded.process === "function")
      ) {
        return new SileroVadAdapter(loaded, new EnergyVad());
      }
    } catch {
      // Optional WASM hook unavailable — continue with built-in VAD.
    }
  }
  const hook = getSileroHook();
  if (hook) return new SileroVadAdapter(hook, new EnergyVad());
  return new EnergyVad();
}

/** Concatenate 20 ms PCM frames into one Float32Array. */
export function concatFloat32(frames: Float32Array[]): Float32Array {
  let total = 0;
  for (const frame of frames) total += frame.length;
  const output = new Float32Array(total);
  let offset = 0;
  for (const frame of frames) {
    output.set(frame, offset);
    offset += frame.length;
  }
  return output;
}

/** Encode mono float PCM ([-1, 1]) as a valid 16-bit PCM WAV Blob. */
export function encodeWavPcm16(samples: Float32Array, sampleRate = TARGET_SAMPLE_RATE): Blob {
  const bytesPerSample = 2;
  const dataLength = samples.length * bytesPerSample;
  const buffer = new ArrayBuffer(44 + dataLength);
  const view = new DataView(buffer);

  const writeAscii = (offset: number, text: string) => {
    for (let i = 0; i < text.length; i += 1) {
      view.setUint8(offset + i, text.charCodeAt(i));
    }
  };

  writeAscii(0, "RIFF");
  view.setUint32(4, 36 + dataLength, true);
  writeAscii(8, "WAVE");
  writeAscii(12, "fmt ");
  view.setUint32(16, 16, true); // PCM chunk size
  view.setUint16(20, 1, true); // PCM format
  view.setUint16(22, 1, true); // mono
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * bytesPerSample, true); // byte rate
  view.setUint16(32, bytesPerSample, true); // block align
  view.setUint16(34, 16, true); // bits per sample
  writeAscii(36, "data");
  view.setUint32(40, dataLength, true);

  for (let i = 0; i < samples.length; i += 1) {
    const clamped = Math.max(-1, Math.min(1, samples[i]));
    const int16 = clamped < 0 ? Math.round(clamped * 0x8000) : Math.round(clamped * 0x7fff);
    view.setInt16(44 + i * bytesPerSample, int16, true);
  }
  return new Blob([buffer], { type: "audio/wav" });
}

/** Alias kept for callers that prefer the shorter name. */
export const encodeWav = encodeWavPcm16;

/** Simple linear resampler used to convert WebAudio output to 16 kHz mono. */
export function resampleLinear(
  input: Float32Array,
  inputRate: number,
  outputRate: number,
): Float32Array {
  if (input.length === 0) return new Float32Array(0);
  if (inputRate === outputRate) return input.slice();
  const ratio = inputRate / outputRate;
  const outputLength = Math.max(1, Math.round(input.length / ratio));
  const output = new Float32Array(outputLength);
  for (let i = 0; i < outputLength; i += 1) {
    const position = i * ratio;
    const index = Math.floor(position);
    const fraction = position - index;
    const a = input[Math.min(index, input.length - 1)] ?? 0;
    const b = input[Math.min(index + 1, input.length - 1)] ?? a;
    output[i] = a + (b - a) * fraction;
  }
  return output;
}

export interface MicCaptureHandle {
  stop: () => void;
  setMuted?: (muted: boolean) => void;
}

export interface StartMicCaptureOptions {
  onFrame: (frame: Float32Array, sampleRate: number) => void;
  targetSampleRate?: number;
  frameMs?: number;
}

/**
 * Lazy WebAudio capture: getUserMedia -> ScriptProcessor -> downsample to
 * 16 kHz mono -> emit fixed 20 ms frames.
 */
export async function startMicCapture(
  options: StartMicCaptureOptions,
): Promise<MicCaptureHandle> {
  const targetRate = options.targetSampleRate ?? TARGET_SAMPLE_RATE;
  const frameSamples = Math.max(
    1,
    Math.round((targetRate * (options.frameMs ?? VOICE_FRAME_MS)) / 1000),
  );
  const mediaDevices = typeof navigator !== "undefined" ? navigator.mediaDevices : undefined;
  if (!mediaDevices || typeof mediaDevices.getUserMedia !== "function") {
    throw new Error("Microphone capture is not supported in this environment");
  }
  const stream = await mediaDevices.getUserMedia({
    audio: {
      channelCount: 1,
      echoCancellation: true,
      noiseSuppression: true,
      autoGainControl: true,
    },
  });

  const root = window as unknown as {
    AudioContext?: typeof AudioContext;
    webkitAudioContext?: typeof AudioContext;
  };
  const AudioCtor = root.AudioContext ?? root.webkitAudioContext;
  if (!AudioCtor) {
    stream.getTracks().forEach((track) => track.stop());
    throw new Error("WebAudio is not supported in this environment");
  }

  const context = new AudioCtor();
  let closed = false;
  const source = context.createMediaStreamSource(stream);
  const processor = context.createScriptProcessor(1024, 1, 1);
  const sink = context.createGain();
  sink.gain.value = 0;

  const pendingChunks: Float32Array[] = [];
  let pendingLength = 0;

  processor.onaudioprocess = (event: AudioProcessingEvent) => {
    if (closed) return;
    const input = event.inputBuffer.getChannelData(0);
    const resampled = resampleLinear(input, context.sampleRate || targetRate, targetRate);
    pendingChunks.push(resampled);
    pendingLength += resampled.length;
    while (pendingLength >= frameSamples) {
      const frame = new Float32Array(frameSamples);
      let filled = 0;
      while (filled < frameSamples) {
        const head = pendingChunks[0];
        const needed = frameSamples - filled;
        if (head.length <= needed) {
          frame.set(head, filled);
          filled += head.length;
          pendingChunks.shift();
          pendingLength -= head.length;
        } else {
          frame.set(head.subarray(0, needed), filled);
          pendingChunks[0] = head.slice(needed);
          pendingLength -= needed;
          filled += needed;
        }
      }
      options.onFrame(frame, targetRate);
    }
  };

  source.connect(processor);
  processor.connect(sink);
  sink.connect(context.destination);
  if (context.state === "suspended" && typeof context.resume === "function") {
    try {
      await context.resume();
    } catch {
      // Autoplay policy may keep the context suspended until a gesture; capture starts on gesture anyway.
    }
  }

  return {
    stop: () => {
      if (closed) return;
      closed = true;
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
      stream.getTracks().forEach((track) => {
        try {
          track.stop();
        } catch {
          // ignore
        }
      });
      if (typeof context.close === "function") {
        try {
          void Promise.resolve(context.close()).catch(() => undefined);
        } catch {
          // ignore
        }
      }
    },
    setMuted: (muted: boolean) => {
      stream.getAudioTracks().forEach((track) => {
        track.enabled = !muted;
      });
    },
  };
}

export type VoiceRecorderMode = "ptt" | "hands-free";

export interface VoiceRecorderCallbacks {
  onSpeechStart?: () => void;
  onSpeechEnd?: (wav: Blob, durationMs: number) => void;
  onLevel?: (level: number) => void;
  onError?: (error: Error) => void;
}

export interface VoiceRecorderOptions {
  mode: VoiceRecorderMode;
  vad?: VadEngine;
  sampleRate?: number;
  frameMs?: number;
  callbacks?: VoiceRecorderCallbacks;
  startThresholdFrames?: number;
  endSilenceFrames?: number;
  minSpeechFrames?: number;
  maxSpeechFrames?: number;
  preRollFrames?: number;
  /** Injected capture factory (tests); defaults to startMicCapture. */
  startCapture?: typeof startMicCapture;
}

/**
 * Assembles utterances from 20 ms frames:
 * - hands-free: VAD detects speech start/end with pre-roll + silence hangover;
 * - push-to-talk: collects frames between beginPtt() / endPtt().
 * Emits a valid WAV Blob on utterance end.
 */
export class VoiceRecorder {
  private readonly mode: VoiceRecorderMode;
  private readonly sampleRate: number;
  private readonly frameMs: number;
  private readonly callbacks: VoiceRecorderCallbacks;
  private readonly startThresholdFrames: number;
  private readonly endSilenceFrames: number;
  private readonly minSpeechFrames: number;
  private readonly maxSpeechFrames: number;
  private readonly preRollFrames: number;
  private readonly startCapture: typeof startMicCapture;

  private vad: VadEngine | null;
  private capture: MicCaptureHandle | null = null;
  private active = false;
  private destroyed = false;
  private pttPressed = false;
  private inSpeech = false;
  private consecutiveSpeech = 0;
  private silenceFrames = 0;
  private preRoll: Float32Array[] = [];
  private speechFrames: Float32Array[] = [];
  private queue: Promise<void> = Promise.resolve();

  constructor(options: VoiceRecorderOptions) {
    this.mode = options.mode;
    this.sampleRate = options.sampleRate ?? TARGET_SAMPLE_RATE;
    this.frameMs = options.frameMs ?? VOICE_FRAME_MS;
    this.callbacks = options.callbacks ?? {};
    this.vad = options.vad ?? null;
    this.startThresholdFrames = options.startThresholdFrames ?? 2;
    this.endSilenceFrames = options.endSilenceFrames ?? 12;
    this.minSpeechFrames = options.minSpeechFrames ?? 2;
    this.maxSpeechFrames = options.maxSpeechFrames ?? 1500;
    this.preRollFrames = options.preRollFrames ?? 8;
    this.startCapture = options.startCapture ?? startMicCapture;
  }

  get isActive(): boolean {
    return this.active;
  }

  get vadName(): string {
    return this.vad?.name ?? "pending";
  }

  async start(): Promise<void> {
    if (this.active || this.destroyed) return;
    if (!this.vad) this.vad = await loadVadEngine();
    if (this.destroyed) return;
    try {
      this.capture = await this.startCapture({
        onFrame: (frame, rate) => this.feedFrame(frame, rate),
        targetSampleRate: this.sampleRate,
        frameMs: this.frameMs,
      });
      this.active = true;
    } catch (error) {
      const err = error instanceof Error ? error : new Error(String(error));
      this.callbacks.onError?.(err);
      throw err;
    }
  }

  stop(): void {
    this.capture?.stop();
    this.capture = null;
    this.active = false;
    this.pttPressed = false;
    this.resetUtterance();
  }

  destroy(): void {
    this.destroyed = true;
    this.stop();
  }

  setVad(vad: VadEngine): void {
    this.vad = vad;
  }

  /** Push-to-talk: begin collecting frames (and immediately signal speech). */
  beginPtt(): void {
    if (this.destroyed || this.mode !== "ptt") return;
    this.pttPressed = true;
    this.resetUtterance();
    this.callbacks.onSpeechStart?.();
  }

  /** Push-to-talk: release -> finalize the utterance. Returns true if emitted. */
  endPtt(): boolean {
    if (this.mode !== "ptt" || !this.pttPressed) return false;
    this.pttPressed = false;
    if (this.speechFrames.length >= this.minSpeechFrames) {
      this.finalizeUtterance();
      return true;
    }
    this.resetUtterance();
    return false;
  }

  /** Feed one PCM frame (used by mic capture and directly in tests). */
  feedFrame(frame: Float32Array, sampleRate = this.sampleRate): void {
    if (this.destroyed) return;
    const copy = frame.slice();
    this.queue = this.queue
      .then(() => this.processFrame(copy, sampleRate))
      .catch((error) => {
        const err = error instanceof Error ? error : new Error(String(error));
        this.callbacks.onError?.(err);
      });
  }

  /** Await pending frame processing (useful for deterministic tests). */
  async flush(): Promise<void> {
    await this.queue;
  }

  private async processFrame(frame: Float32Array, sampleRate: number): Promise<void> {
    if (this.destroyed) return;
    let sumSquares = 0;
    for (let i = 0; i < frame.length; i += 1) sumSquares += frame[i] * frame[i];
    const level = frame.length > 0 ? Math.sqrt(sumSquares / frame.length) : 0;
    this.callbacks.onLevel?.(level);

    if (this.mode === "ptt") {
      if (!this.pttPressed) return;
      this.speechFrames.push(frame);
      if (this.speechFrames.length >= this.maxSpeechFrames) {
        this.pttPressed = false;
        this.finalizeUtterance();
      }
      return;
    }

    if (!this.inSpeech) {
      this.preRoll.push(frame);
      if (this.preRoll.length > this.preRollFrames) this.preRoll.shift();
      let speech = false;
      try {
        speech = await (this.vad ?? new EnergyVad()).isSpeech(frame, sampleRate);
      } catch {
        speech = false;
      }
      if (speech) {
        this.consecutiveSpeech += 1;
        if (this.consecutiveSpeech >= this.startThresholdFrames) {
          this.inSpeech = true;
          this.silenceFrames = 0;
          this.speechFrames = [...this.preRoll];
          this.preRoll = [];
          this.consecutiveSpeech = 0;
          this.callbacks.onSpeechStart?.();
        }
      } else {
        this.consecutiveSpeech = 0;
      }
      return;
    }

    this.speechFrames.push(frame);
    let speech = false;
    try {
      speech = await (this.vad ?? new EnergyVad()).isSpeech(frame, sampleRate);
    } catch {
      speech = false;
    }
    if (speech) this.silenceFrames = 0;
    else this.silenceFrames += 1;
    if (
      this.silenceFrames >= this.endSilenceFrames ||
      this.speechFrames.length >= this.maxSpeechFrames
    ) {
      this.finalizeUtterance();
    }
  }

  private finalizeUtterance(): void {
    const frames = this.speechFrames;
    this.resetUtterance();
    if (frames.length < this.minSpeechFrames) return;
    const pcm = concatFloat32(frames);
    const wav = encodeWavPcm16(pcm, this.sampleRate);
    const durationMs = Math.round((pcm.length / this.sampleRate) * 1000);
    this.callbacks.onSpeechEnd?.(wav, durationMs);
  }

  private resetUtterance(): void {
    this.inSpeech = false;
    this.consecutiveSpeech = 0;
    this.silenceFrames = 0;
    this.preRoll = [];
    this.speechFrames = [];
    try {
      this.vad?.reset?.();
    } catch {
      // ignore
    }
  }
}

export interface AudioPlaybackHandle {
  stop: () => void;
  ended: Promise<void>;
}

/** Play an audio Blob (e.g. TTS reply) with a clean stop handle for barge-in. */
export function playAudioBlob(blob: Blob): AudioPlaybackHandle {
  const url = URL.createObjectURL(blob);
  const audio = new Audio(url);
  let stopped = false;
  let resolveEnded: (() => void) | null = null;
  const ended = new Promise<void>((resolve) => {
    resolveEnded = resolve;
  });
  const cleanup = () => {
    if (stopped) return;
    stopped = true;
    try {
      audio.pause();
    } catch {
      // ignore
    }
    try {
      URL.revokeObjectURL(url);
    } catch {
      // ignore
    }
    resolveEnded?.();
  };
  audio.onended = cleanup;
  audio.onerror = cleanup;
  try {
    const playResult = audio.play();
    if (playResult && typeof playResult.catch === "function") {
      playResult.catch(() => cleanup());
    }
  } catch {
    cleanup();
  }
  return {
    stop: cleanup,
    ended,
  };
}
