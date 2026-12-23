import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { VoiceBar } from "../components/VoiceBar";
import { I18nProvider } from "../lib/i18n";
import { EnergyVad, encodeWavPcm16, startMicCapture } from "../lib/voice";
import type { AvailableModelsResponse, ModelConnection } from "../lib/types";
import { installFetchMock, jsonResponse } from "./helpers";

vi.mock("../lib/voice", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../lib/voice")>();
  return { ...actual, startMicCapture: vi.fn() };
});

function makeConnection(overrides: Partial<ModelConnection> = {}): ModelConnection {
  return {
    id: "c-stt",
    owner_type: "user",
    owner_id: "user-1",
    name: "Whisper",
    provider: "openai_compatible",
    api_key_set: true,
    api_key_masked: "sk-****",
    base_url: "http://127.0.0.1:8000/v1",
    default_model: "whisper-1",
    default_variant: null,
    allowed_models: null,
    is_default: true,
    enabled: true,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    owner_name: "Test User",
    model_capabilities: ["stt"],
    ...overrides,
  };
}

const AVAILABLE: AvailableModelsResponse = {
  org: [],
  personal: [makeConnection()],
};

function speechFrame(amplitude = 0.25): Float32Array {
  return new Float32Array(320).fill(amplitude);
}

function silenceFrame(): Float32Array {
  return new Float32Array(320);
}

describe("Voice Step 1 (voice lib + VoiceBar)", () => {
  let onFrame: ((frame: Float32Array, sampleRate: number) => void) | null = null;

  beforeEach(() => {
    localStorage.setItem("ovo-locale", "en");
    onFrame = null;
    vi.mocked(startMicCapture).mockReset();
    vi.mocked(startMicCapture).mockImplementation(async (options) => {
      onFrame = options.onFrame;
      return { stop: vi.fn(), setMuted: vi.fn() };
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
    localStorage.clear();
  });

  it("encodes PCM16 mono WAV blobs with a valid RIFF/WAVE header", async () => {
    const samples = new Float32Array([0, 0.5, -0.5, 1, -1]);
    const blob = encodeWavPcm16(samples, 16000);
    expect(blob.type).toBe("audio/wav");
    const buffer = await new Promise<ArrayBuffer>((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result as ArrayBuffer);
      reader.onerror = () => reject(reader.error);
      reader.readAsArrayBuffer(blob);
    });
    expect(buffer.byteLength).toBe(44 + samples.length * 2);
    const view = new DataView(buffer);
    const ascii = (offset: number, length: number) =>
      String.fromCharCode(...new Uint8Array(buffer, offset, length));
    expect(ascii(0, 4)).toBe("RIFF");
    expect(ascii(8, 4)).toBe("WAVE");
    expect(ascii(12, 4)).toBe("fmt ");
    expect(ascii(36, 4)).toBe("data");
    expect(view.getUint16(20, true)).toBe(1); // PCM
    expect(view.getUint16(22, true)).toBe(1); // mono
    expect(view.getUint32(24, true)).toBe(16000);
    expect(view.getUint32(28, true)).toBe(32000);
    expect(view.getUint16(34, true)).toBe(16);
    expect(view.getUint32(40, true)).toBe(samples.length * 2);
    expect(view.getInt16(44, true)).toBe(0);
    expect(view.getInt16(46, true)).toBeGreaterThan(16000);

    const vad = new EnergyVad();
    expect(vad.isSpeech(silenceFrame())).toBe(false);
    expect(vad.isSpeech(speechFrame())).toBe(true);
  });

  it("VAD speech start/end uploads WAV to /voice/stt and submits transcript", async () => {
    let sttBody: FormData | null = null;
    const mock = installFetchMock((url, init) => {
      if (url.endsWith("/api/v2/voice/stt") && init?.method === "POST") {
        sttBody = init.body as FormData;
        return jsonResponse({ text: "hello from voice", language: "en" });
      }
      return null;
    });
    const onTranscript = vi.fn(async () => true);

    render(
      <I18nProvider>
        <VoiceBar
          teamId="team-personal"
          sessionId="sess-1"
          availableModels={AVAILABLE}
          catalogProviders={[]}
          onTranscript={onTranscript}
        />
      </I18nProvider>,
    );

    // Wait for the STT model default to settle.
    await waitFor(() => expect(screen.getByTestId("voice-stt-model")).toBeInTheDocument());

    fireEvent.click(screen.getByTestId("voice-mode-hands-free"));
    fireEvent.click(screen.getByTestId("voice-mic-button"));
    await waitFor(() => expect(onFrame).not.toBeNull());

    // Two speech frames trigger speech start; 12 silence frames (240ms) end it.
    await act(async () => {
      for (let i = 0; i < 2; i += 1) onFrame?.(speechFrame(), 16000);
      for (let i = 0; i < 12; i += 1) onFrame?.(silenceFrame(), 16000);
      await Promise.resolve();
    });

    await waitFor(() => expect(onTranscript).toHaveBeenCalledWith("hello from voice"));
    expect(mock.callsTo("/api/v2/voice/stt").some((call) => call.method === "POST")).toBe(true);
    const body = sttBody as unknown as FormData | null;
    expect(body).toBeInstanceOf(FormData);
    expect(body?.get("file")).toBeTruthy();
    expect(body?.get("model_connection_id")).toBe("c-stt");
    expect(body?.get("model")).toBe("whisper-1");
  });

  it("barge-in cancels the active session turn when the user starts speaking", async () => {
    const mock = installFetchMock((url, init) => {
      if (
        url.endsWith("/api/v2/teams/team-personal/sessions/sess-1/cancel") &&
        init?.method === "POST"
      ) {
        return jsonResponse({ cancelled: true, session_id: "sess-1" });
      }
      return null;
    });
    const onBargeIn = vi.fn();

    render(
      <I18nProvider>
        <VoiceBar
          teamId="team-personal"
          sessionId="sess-1"
          agentStreaming
          availableModels={AVAILABLE}
          catalogProviders={[]}
          onTranscript={vi.fn(async () => true)}
          onBargeIn={onBargeIn}
        />
      </I18nProvider>,
    );

    await waitFor(() => expect(screen.getByTestId("voice-stt-model")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("voice-mode-hands-free"));
    fireEvent.click(screen.getByTestId("voice-mic-button"));
    await waitFor(() => expect(onFrame).not.toBeNull());

    await act(async () => {
      for (let i = 0; i < 2; i += 1) onFrame?.(speechFrame(), 16000);
      await Promise.resolve();
    });

    await waitFor(() =>
      expect(
        mock.callsTo("/api/v2/teams/team-personal/sessions/sess-1/cancel").some(
          (call) => call.method === "POST",
        ),
      ).toBe(true),
    );
    expect(onBargeIn).toHaveBeenCalled();
    expect(screen.getByTestId("voice-status")).toHaveAttribute("data-state", "speaking");
  });

  it("disables the mic button and links to STT config when no STT model exists", () => {
    const available: AvailableModelsResponse = {
      org: [],
      personal: [makeConnection({ id: "c-chat", model_capabilities: ["chat"] })],
    };
    render(
      <I18nProvider>
        <VoiceBar
          teamId="team-personal"
          sessionId="sess-1"
          availableModels={available}
          catalogProviders={[]}
          onTranscript={vi.fn(async () => true)}
        />
      </I18nProvider>,
    );

    expect(screen.getByTestId("voice-mic-button")).toBeDisabled();
    const link = screen.getByTestId("voice-configure-stt");
    expect(link).toHaveAttribute("href", "#/settings?modelCategory=stt");
    expect(link.textContent).toContain("Configure →");
  });
});
