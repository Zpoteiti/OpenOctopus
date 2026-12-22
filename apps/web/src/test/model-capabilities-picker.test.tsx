import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ModelPicker } from "../components/ModelPicker";
import { ModelProviderPanel } from "../components/ModelProviderPanel";
import { I18nProvider } from "../lib/i18n";
import { buildModelPickerGroups } from "../lib/modelPicker";
import type {
  AvailableModelsResponse,
  ModelCapability,
  ModelConnection,
} from "../lib/types";
import { installFetchMock, jsonResponse } from "./helpers";

function makeConnection(overrides: Partial<ModelConnection> = {}): ModelConnection {
  return {
    id: "c-default",
    owner_type: "user",
    owner_id: "user-1",
    name: "DefaultConn",
    provider: "openai",
    api_key_set: true,
    api_key_masked: "sk-****",
    base_url: null,
    default_model: "gpt-4o",
    default_variant: null,
    allowed_models: null,
    is_default: false,
    enabled: true,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    owner_name: "Test User",
    ...overrides,
  };
}

function makeAvailable(connections: ModelConnection[]): AvailableModelsResponse {
  return { org: [], personal: connections };
}

const LABELS = { orgFallback: "Org", personalFallback: "Personal" };

describe("model capabilities + 3-level ModelPicker", () => {
  beforeEach(() => {
    localStorage.setItem("ovo-locale", "en");
  });

  afterEach(() => {
    vi.restoreAllMocks();
    localStorage.clear();
  });

  it("treats missing/empty model_capabilities as ['chat']", () => {
    const available = makeAvailable([
      makeConnection({ id: "c-missing", name: "MissingCaps", default_model: "gpt-4o" }),
      makeConnection({
        id: "c-empty",
        name: "EmptyCaps",
        default_model: "gpt-4o-mini",
        model_capabilities: [],
      }),
      makeConnection({
        id: "c-stt",
        name: "SttConn",
        default_model: "whisper-1",
        model_capabilities: ["stt"],
      }),
      makeConnection({
        id: "c-rt",
        name: "RealtimeConn",
        default_model: "gpt-realtime",
        model_capabilities: ["voice_realtime", "chat"],
      }),
    ]);

    const chatGroups = buildModelPickerGroups(available, [], LABELS, { capability: "chat" });
    expect(chatGroups.map((group) => group.providerLabel)).toEqual([
      "MissingCaps",
      "EmptyCaps",
      "RealtimeConn",
    ]);

    const sttGroups = buildModelPickerGroups(available, [], LABELS, { capability: "stt" });
    expect(sttGroups.map((group) => group.providerLabel)).toEqual(["SttConn"]);

    const rtGroups = buildModelPickerGroups(available, [], LABELS, {
      capability: "voice_realtime",
    });
    expect(rtGroups.map((group) => group.providerLabel)).toEqual(["RealtimeConn"]);

    const ttsGroups = buildModelPickerGroups(available, [], LABELS, { capability: "tts" });
    expect(ttsGroups).toHaveLength(0);

    // Unfiltered groups still include every connection.
    expect(buildModelPickerGroups(available, [], LABELS)).toHaveLength(4);
  });

  it.each<[ModelCapability, string, string]>([
    ["stt", "SttConn", "whisper-1"],
    ["tts", "TtsConn", "tts-1"],
    ["voice_realtime", "RealtimeConn", "gpt-realtime"],
  ])(
    "ModelPicker filters by capability=%s while keeping Owner -> Provider -> Model",
    (capability, expectedProvider, expectedModel) => {
      const available = makeAvailable([
        makeConnection({ id: "c-chat", name: "ChatOnly", default_model: "gpt-4o" }),
        makeConnection({
          id: "c-stt",
          name: "SttConn",
          default_model: "whisper-1",
          model_capabilities: ["stt"],
        }),
        makeConnection({
          id: "c-tts",
          name: "TtsConn",
          default_model: "tts-1",
          model_capabilities: ["tts"],
        }),
        makeConnection({
          id: "c-rt",
          name: "RealtimeConn",
          default_model: "gpt-realtime",
          model_capabilities: ["voice_realtime"],
        }),
      ]);
      const groups = buildModelPickerGroups(available, [], LABELS);

      render(
        <I18nProvider>
          <ModelPicker
            groups={groups}
            value=""
            onChange={() => undefined}
            capability={capability}
            triggerTestId="filter-trigger"
            popoverTestId="filter-popover"
          />
        </I18nProvider>,
      );

      fireEvent.click(screen.getByTestId("filter-trigger"));
      const popover = screen.getByTestId("filter-popover");

      // Level 1: owner (Personal)
      expect(popover.textContent).toContain("Personal");
      // Level 2: provider
      expect(popover.textContent).toContain(expectedProvider);
      // Level 3: model
      expect(popover.textContent).toContain(expectedModel);
      // Connections without the capability are excluded.
      expect(popover.textContent).not.toContain("ChatOnly");
      expect(popover.textContent).not.toContain("gpt-4o");
    },
  );

  it("ModelProviderPanel submits toggled capability tags on create", async () => {
    let postBody: Record<string, unknown> | null = null;
    const mock = installFetchMock((url, init) => {
      const method = init?.method ?? "GET";
      if (url.endsWith("/api/v2/me/model-connections") && method === "GET") {
        return jsonResponse([]);
      }
      if (url.endsWith("/api/v2/me/model-connections") && method === "POST") {
        postBody = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        return jsonResponse({
          ...makeConnection({ id: "c-new", name: "OpenAI" }),
          model_capabilities: postBody.model_capabilities,
        });
      }
      if (url.endsWith("/api/v2/models/catalog")) return jsonResponse({ providers: [] });
      return jsonResponse({});
    });

    render(
      <I18nProvider>
        <ModelProviderPanel scope="user" base="mp" saveTestid="mp-save" />
      </I18nProvider>,
    );

    fireEvent.change(screen.getByTestId("mp-api-key"), { target: { value: "sk-test" } });
    fireEvent.click(screen.getByTestId("mp-capability-stt"));
    fireEvent.click(screen.getByTestId("mp-capability-voice_realtime"));
    expect(screen.getByTestId("mp-capability-chat")).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByTestId("mp-capability-stt")).toHaveAttribute("aria-pressed", "true");

    fireEvent.click(screen.getByTestId("mp-save"));
    await waitFor(() => expect(postBody).not.toBeNull());
    expect(postBody!.model_capabilities).toEqual(
      expect.arrayContaining(["chat", "stt", "voice_realtime"]),
    );
    expect(postBody!.model_capabilities).not.toContain("tts");
    expect(mock.callsTo("/api/v2/me/model-connections").length).toBeGreaterThanOrEqual(2);
  });

  it("ModelProviderPanel shows capability badges on rows (defaulting to chat)", async () => {
    installFetchMock((url) => {
      if (url.endsWith("/api/v2/me/model-connections")) {
        return jsonResponse([
          makeConnection({
            id: "c1",
            name: "VisionConn",
            model_capabilities: ["vision", "stt"],
          }),
          makeConnection({ id: "c2", name: "LegacyConn", model_capabilities: null }),
        ]);
      }
      if (url.endsWith("/api/v2/models/catalog")) return jsonResponse({ providers: [] });
      return jsonResponse({});
    });

    render(
      <I18nProvider>
        <ModelProviderPanel scope="user" base="mp" saveTestid="mp-save" />
      </I18nProvider>,
    );

    expect(await screen.findByTestId("user-connection-capability-c1-vision")).toBeInTheDocument();
    expect(screen.getByTestId("user-connection-capability-c1-stt")).toBeInTheDocument();
    expect(screen.getByTestId("user-connection-capability-c2-chat")).toBeInTheDocument();
  });
});
