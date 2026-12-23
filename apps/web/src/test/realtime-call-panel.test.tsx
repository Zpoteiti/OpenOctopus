import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { RealtimeCallPanel } from "../components/RealtimeCallPanel";
import { I18nProvider } from "../lib/i18n";
import { startRealtimeCall, type StartRealtimeCallOptions } from "../lib/realtimeVoice";
import type { AvailableModelsResponse, Device, ModelConnection } from "../lib/types";
import { installFetchMock, jsonResponse } from "./helpers";

vi.mock("../lib/realtimeVoice", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../lib/realtimeVoice")>();
  return { ...actual, startRealtimeCall: vi.fn() };
});

function makeConnection(overrides: Partial<ModelConnection> = {}): ModelConnection {
  return {
    id: "c-chat",
    owner_type: "user",
    owner_id: "user-1",
    name: "ChatConn",
    provider: "openai",
    api_key_set: true,
    api_key_masked: "sk-****",
    base_url: null,
    default_model: "gpt-4o",
    default_variant: null,
    allowed_models: null,
    is_default: true,
    enabled: true,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    owner_name: "Test User",
    model_capabilities: ["chat"],
    ...overrides,
  };
}

const CHAT_ONLY: AvailableModelsResponse = {
  org: [],
  personal: [makeConnection()],
};

const REALTIME_AVAILABLE: AvailableModelsResponse = {
  org: [],
  personal: [
    makeConnection({
      id: "c-rt",
      name: "RealtimeConn",
      provider: "openai_compatible",
      default_model: "gpt-realtime",
      model_capabilities: ["voice_realtime"],
    }),
  ],
};

function makeDevice(overrides: Partial<Device> = {}): Device {
  return {
    id: "dev-1",
    team_id: "team-personal",
    user_id: "user-1",
    name: "Workstation",
    platform: "linux",
    allow_exec: true,
    allow_file_write: false,
    allow_web_fetch: true,
    allow_browser: false,
    allow_screen: true,
    allow_input: false,
    last_seen_at: null,
    online: true,
    ...overrides,
  };
}

describe("Voice Step 2 (RealtimeCallPanel)", () => {
  let capturedOptions: StartRealtimeCallOptions | null = null;
  let setMutedSpy: ReturnType<typeof vi.fn>;
  let stopSpy: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    localStorage.setItem("ovo-locale", "en");
    capturedOptions = null;
    setMutedSpy = vi.fn();
    stopSpy = vi.fn();
    vi.mocked(startRealtimeCall).mockReset();
    vi.mocked(startRealtimeCall).mockImplementation(async (options) => {
      capturedOptions = options;
      options.onState?.("active");
      return {
        provider: options.token.provider,
        setMuted: setMutedSpy,
        stop: stopSpy,
      };
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
    localStorage.clear();
  });

  it("shows a friendly fallback notice when no voice_realtime model is configured", () => {
    const onUseStep1 = vi.fn();
    const onClose = vi.fn();
    render(
      <I18nProvider>
        <RealtimeCallPanel
          teamId="team-personal"
          sessionId="sess-1"
          availableModels={CHAT_ONLY}
          catalogProviders={[]}
          onClose={onClose}
          onUseStep1={onUseStep1}
        />
      </I18nProvider>,
    );

    const notice = screen.getByTestId("realtime-no-model-notice");
    expect(notice.textContent).toContain("voice_realtime");
    expect(screen.queryByTestId("realtime-start-call")).not.toBeInTheDocument();

    const configure = screen.getByTestId("realtime-configure-model");
    expect(configure).toHaveAttribute("href", "#/settings?modelCategory=voice_realtime");
    expect(configure.textContent).toContain("Configure Realtime Voice model →");

    fireEvent.click(screen.getByTestId("realtime-use-step1"));
    expect(onUseStep1).toHaveBeenCalledTimes(1);
    fireEvent.click(configure);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("mints an ephemeral token and bridges check_device_status + ask_ovo_brain tool calls", async () => {
    let mintBody: Record<string, unknown> | null = null;
    const mock = installFetchMock((url, init) => {
      if (url.endsWith("/api/v2/voice/realtime-token") && init?.method === "POST") {
        mintBody = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        return jsonResponse({
          provider: "openai_realtime",
          client_secret: "ek_test_secret",
          expires_at: null,
          endpoint_url: "https://api.openai.com/v1/realtime",
          model: "gpt-realtime",
          tools_schema: [
            {
              name: "check_device_status",
              description: "List online devices",
              parameters: { type: "object", properties: {} },
            },
            {
              name: "ask_ovo_brain",
              description: "Ask the OvO agent",
              parameters: {
                type: "object",
                properties: { task: { type: "string" } },
                required: ["task"],
              },
            },
          ],
        });
      }
      if (url.endsWith("/api/v2/teams/team-personal/devices") && (init?.method ?? "GET") === "GET") {
        return jsonResponse([makeDevice()]);
      }
      return jsonResponse({});
    });
    const onAskBrain = vi.fn(async (task: string) => `OvO says: ${task}`);

    render(
      <I18nProvider>
        <RealtimeCallPanel
          teamId="team-personal"
          sessionId="sess-1"
          availableModels={REALTIME_AVAILABLE}
          catalogProviders={[]}
          onClose={vi.fn()}
          onAskBrain={onAskBrain}
        />
      </I18nProvider>,
    );

    await waitFor(() => expect(screen.getByTestId("realtime-model")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("realtime-start-call"));

    await waitFor(() => expect(capturedOptions).not.toBeNull());
    expect(mintBody).toEqual(
      expect.objectContaining({
        model_connection_id: "c-rt",
        model: "gpt-realtime",
        team_id: "team-personal",
        session_id: "sess-1",
      }),
    );
    await waitFor(() =>
      expect(screen.getByTestId("realtime-status-badge").textContent).toContain("In call"),
    );

    let deviceResult: { callId: string; name: string; output: string } | undefined;
    await act(async () => {
      deviceResult = await capturedOptions!.dispatchToolCall!({
        callId: "call-1",
        name: "check_device_status",
        args: {},
      });
    });
    expect(deviceResult?.callId).toBe("call-1");
    const devicePayload = JSON.parse(deviceResult?.output ?? "{}") as {
      online: number;
      total: number;
      devices: Array<{ name: string; online: boolean; capabilities: Record<string, boolean> }>;
    };
    expect(devicePayload.online).toBe(1);
    expect(devicePayload.total).toBe(1);
    expect(devicePayload.devices[0].name).toBe("Workstation");
    expect(devicePayload.devices[0].capabilities.screen).toBe(true);
    expect(
      mock.callsTo("/api/v2/teams/team-personal/devices").some((call) => call.method === "GET"),
    ).toBe(true);

    let brainResult: { callId: string; name: string; output: string } | undefined;
    await act(async () => {
      brainResult = await capturedOptions!.dispatchToolCall!({
        callId: "call-2",
        name: "ask_ovo_brain",
        args: { task: "summarize my inbox" },
      });
    });
    expect(onAskBrain).toHaveBeenCalledWith("summarize my inbox");
    expect(brainResult?.output).toBe("OvO says: summarize my inbox");

    // Callbacks populate the live transcript and tool logs.
    act(() => {
      capturedOptions!.onTranscript?.({
        id: "t1",
        role: "user",
        text: "what devices are online?",
        at: Date.now(),
      });
      capturedOptions!.onToolCall?.({
        id: "tl1",
        name: "check_device_status",
        args: {},
        output: deviceResult?.output ?? "",
        ok: true,
        at: Date.now(),
      });
    });
    expect(screen.getByTestId("realtime-transcript-log").textContent).toContain(
      "what devices are online?",
    );
    expect(screen.getByTestId("realtime-tool-log").textContent).toContain("check_device_status");

    // Mute and Hang Up cleanly control the active handle.
    fireEvent.click(screen.getByTestId("realtime-mute"));
    expect(setMutedSpy).toHaveBeenCalledWith(true);
    fireEvent.click(screen.getByTestId("realtime-hangup"));
    expect(stopSpy).toHaveBeenCalledTimes(1);
  });
});
