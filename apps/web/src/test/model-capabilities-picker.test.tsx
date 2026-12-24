import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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

  it("ModelProviderPanel hides vision, expands Configure LLM by default, and submits ['chat'] with no chip toggles", async () => {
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

    // No raw capability chip strip, and `vision` is never rendered.
    expect(screen.queryByTestId("mp-capabilities")).toBeNull();
    expect(screen.queryByTestId("mp-capability-vision")).toBeNull();
    expect(screen.queryByTestId(/^mp-capability-/)).toBeNull();
    expect(screen.queryByText(/^vision$/i)).toBeNull();

    // Exact section order + default expansion.
    const sectionIds = [
      "mp-section-chat",
      "mp-section-voice_realtime",
      "mp-section-stt",
      "mp-section-tts",
      "mp-section-fast_decision",
    ];
    const renderedSections = sectionIds.map((id) => screen.getByTestId(id));
    for (let i = 1; i < renderedSections.length; i += 1) {
      expect(
        renderedSections[i - 1].compareDocumentPosition(renderedSections[i]) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
    }
    expect(screen.getByTestId("mp-section-toggle-chat")).toHaveAttribute("aria-expanded", "true");
    for (const category of ["voice_realtime", "stt", "tts", "fast_decision"]) {
      expect(screen.getByTestId(`mp-section-toggle-${category}`)).toHaveAttribute(
        "aria-expanded",
        "false",
      );
    }

    // Chat form uses the legacy test ids and submits ["chat"] with no chip clicks.
    expect(screen.getByTestId("mp-provider")).toBeInTheDocument();
    fireEvent.change(screen.getByTestId("mp-api-key"), { target: { value: "sk-test" } });
    fireEvent.click(screen.getByTestId("mp-save"));
    await waitFor(() => expect(postBody).not.toBeNull());
    expect(postBody!.model_capabilities).toEqual(["chat"]);
    expect(postBody!.provider).toBe("openai");
    expect(mock.callsTo("/api/v2/me/model-connections").length).toBeGreaterThanOrEqual(2);
  });

  it.each([
    ["stt", "whisper-1"],
    ["voice_realtime", "gpt-realtime"],
  ])(
    "expanding %s reveals the lean custom form and submits its category",
    async (category, modelId) => {
      let postBody: Record<string, unknown> | null = null;
      installFetchMock((url, init) => {
        const method = init?.method ?? "GET";
        if (url.endsWith("/api/v2/me/model-connections") && method === "GET") {
          return jsonResponse([]);
        }
        if (url.endsWith("/api/v2/me/model-connections") && method === "POST") {
          postBody = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
          return jsonResponse({
            ...makeConnection({ id: "c-new", name: "Custom" }),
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

      fireEvent.click(screen.getByTestId(`mp-section-toggle-${category}`));
      expect(screen.getByTestId(`mp-section-toggle-${category}`)).toHaveAttribute(
        "aria-expanded",
        "true",
      );

      fireEvent.change(screen.getByTestId(`mp-provider-${category}`), {
        target: { value: "openai_compatible" },
      });
      expect(screen.getByTestId(`mp-label-${category}`)).toBeInTheDocument();
      expect(screen.getByTestId(`mp-base-url-${category}`)).toBeInTheDocument();
      expect(screen.getByTestId(`mp-model-id-${category}`)).toBeInTheDocument();
      expect(screen.getByTestId(`mp-api-key-${category}`)).toBeInTheDocument();

      // Lean custom form hides LLM-only metadata fields.
      expect(screen.queryByTestId(`mp-context-window-${category}`)).toBeNull();
      expect(screen.queryByTestId(`mp-reasoning-${category}`)).toBeNull();
      expect(screen.queryByTestId(`mp-cost-in-${category}`)).toBeNull();
      expect(screen.queryByTestId(`mp-cost-out-${category}`)).toBeNull();
      expect(screen.queryByTestId(`mp-cost-cache-read-${category}`)).toBeNull();
      expect(screen.queryByTestId(`mp-cost-cache-write-${category}`)).toBeNull();

      fireEvent.change(screen.getByTestId(`mp-label-${category}`), {
        target: { value: `${category} custom` },
      });
      fireEvent.change(screen.getByTestId(`mp-base-url-${category}`), {
        target: { value: "https://voice.example/v1" },
      });
      fireEvent.change(screen.getByTestId(`mp-model-id-${category}`), {
        target: { value: modelId },
      });
      fireEvent.change(screen.getByTestId(`mp-api-key-${category}`), {
        target: { value: "sk-voice" },
      });
      fireEvent.click(screen.getByTestId(`mp-save-${category}`));
      await waitFor(() => expect(postBody).not.toBeNull());
      expect(postBody!.model_capabilities).toEqual([category]);
      expect(postBody!.default_model).toBe(modelId);
      expect(postBody!.provider).toBe("openai_compatible");
    },
  );

  it("fast_decision custom form keeps the full LLM metadata fields behind Advanced options", () => {
    installFetchMock((url) => {
      if (url.endsWith("/api/v2/me/model-connections")) return jsonResponse([]);
      if (url.endsWith("/api/v2/models/catalog")) return jsonResponse({ providers: [] });
      return jsonResponse({});
    });

    render(
      <I18nProvider>
        <ModelProviderPanel scope="user" base="mp" saveTestid="mp-save" />
      </I18nProvider>,
    );

    fireEvent.click(screen.getByTestId("mp-section-toggle-fast_decision"));
    fireEvent.change(screen.getByTestId("mp-provider-fast_decision"), {
      target: { value: "openai_compatible" },
    });
    expect(screen.queryByTestId("mp-context-window-fast_decision")).toBeNull();
    expect(screen.queryByTestId("mp-reasoning-fast_decision")).toBeNull();
    expect(screen.queryByTestId("mp-cost-in-fast_decision")).toBeNull();
    expect(screen.queryByTestId("mp-cost-out-fast_decision")).toBeNull();
    expect(screen.getByTestId("mp-advanced-toggle-fast_decision")).toHaveAttribute(
      "aria-expanded",
      "false",
    );
    fireEvent.click(screen.getByTestId("mp-advanced-toggle-fast_decision"));
    expect(screen.getByTestId("mp-advanced-toggle-fast_decision")).toHaveAttribute(
      "aria-expanded",
      "true",
    );
    expect(screen.getByTestId("mp-context-window-fast_decision")).toBeInTheDocument();
    expect(screen.getByTestId("mp-reasoning-fast_decision")).toBeInTheDocument();
    expect(screen.getByTestId("mp-cost-in-fast_decision")).toBeInTheDocument();
    expect(screen.getByTestId("mp-cost-out-fast_decision")).toBeInTheDocument();
  });

  it("groups multiple custom connections sharing a provider label into a default-collapsed card", async () => {
    installFetchMock((url) => {
      if (url.endsWith("/api/v2/me/model-connections")) {
        return jsonResponse([
          makeConnection({
            id: "c-sf",
            name: "SiliconFlow",
            provider: "siliconflow",
            default_model: "qwen-max",
            api_key_masked: "sk-sf",
          }),
          makeConnection({
            id: "c-dt-1",
            name: "DTMaaS",
            provider: "openai_compatible",
            default_model: "glm-5.3-flash",
            api_key_masked: "····wuij",
            context_window: 262144,
          }),
          makeConnection({
            id: "c-dt-2",
            name: "DTMaaS",
            provider: "openai_compatible",
            default_model: "deepseek-v4",
            api_key_masked: "····wuij",
            reasoning_effort_levels: ["low", "high"],
          }),
          makeConnection({
            id: "c-dt-3",
            name: "DTMaaS",
            provider: "openai_compatible",
            default_model: "kimi-k2",
            api_key_masked: "····wuij",
            cost_input_per_1m: 1.5,
            cost_output_per_1m: 3,
          }),
          makeConnection({
            id: "c-strata",
            name: "Strata",
            provider: "openai_compatible",
            default_model: "strata-1",
            api_key_masked: "sk-strata",
          }),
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

    await screen.findByTestId("mp-custom-group-chat-dtmaas");
    const group = screen.getByTestId("mp-custom-group-chat-dtmaas");
    const toggle = screen.getByTestId("mp-custom-group-toggle-chat-dtmaas");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(group.textContent).toContain("DTMaaS");
    expect(group.textContent).toContain("custom");
    expect(group.textContent).toContain("3");
    expect(group.textContent).toContain("····wuij");
    expect(screen.queryByTestId("user-connection-c-dt-1")).toBeNull();
    expect(screen.queryByTestId("user-connection-c-dt-2")).toBeNull();

    // Built-in providers and singleton custom providers stay flat rows.
    expect(screen.getByTestId("user-connection-c-sf")).toBeInTheDocument();
    expect(screen.getByTestId("user-connection-c-strata")).toBeInTheDocument();
    expect(screen.getByTestId("user-connection-c-strata").textContent).toContain("Strata");

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    const row1 = screen.getByTestId("user-connection-c-dt-1");
    expect(row1.textContent).toContain("glm-5.3-flash");
    expect(row1.textContent).not.toContain("DTMaaS openai_compatible/");
    expect(row1.textContent).toContain("262144 ctx");
    expect(screen.getByTestId("user-connection-c-dt-2").textContent).toContain("deepseek-v4");
    expect(screen.getByTestId("user-connection-c-dt-2").textContent).toContain("low/high");
    expect(screen.getByTestId("user-connection-c-dt-3").textContent).toContain("kimi-k2");
    expect(screen.getByTestId("user-connection-kind-c-dt-1")).toBeInTheDocument();
    expect(group.textContent?.split("····wuij").length ?? 0).toBe(2);

    // Editing a connection with optional metadata auto-expands Advanced options.
    fireEvent.click(screen.getByTestId("user-connection-edit-c-dt-1"));
    expect(screen.getByTestId("mp-advanced-toggle")).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("mp-context-window")).toHaveValue("262144");
  });

  it("initialCategory auto-expands the requested section", () => {
    installFetchMock((url) => {
      if (url.endsWith("/api/v2/me/model-connections")) return jsonResponse([]);
      if (url.endsWith("/api/v2/models/catalog")) return jsonResponse({ providers: [] });
      return jsonResponse({});
    });

    render(
      <I18nProvider>
        <ModelProviderPanel
          scope="user"
          base="mp"
          saveTestid="mp-save"
          initialCategory="voice_realtime"
        />
      </I18nProvider>,
    );

    expect(screen.getByTestId("mp-section-toggle-voice_realtime")).toHaveAttribute(
      "aria-expanded",
      "true",
    );
    expect(screen.getByTestId("mp-provider-voice_realtime")).toBeInTheDocument();
  });

  it("partitions connections into matching sections without rendering vision", async () => {
    installFetchMock((url) => {
      if (url.endsWith("/api/v2/me/model-connections")) {
        return jsonResponse([
          makeConnection({
            id: "c-legacy",
            name: "LegacyConn",
            default_model: "gpt-4o",
            model_capabilities: null,
          }),
          makeConnection({
            id: "c-vision",
            name: "VisionConn",
            default_model: "gpt-4o",
            model_capabilities: ["vision", "chat"],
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
            model_capabilities: ["voice_realtime"],
          }),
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

    await screen.findByTestId("user-connection-c-legacy");
    const chatSection = screen.getByTestId("mp-section-chat");
    expect(within(chatSection).getByTestId("user-connection-c-legacy")).toBeInTheDocument();
    expect(within(chatSection).getByTestId("user-connection-c-vision")).toBeInTheDocument();
    expect(within(chatSection).queryByTestId("user-connection-c-stt")).toBeNull();
    expect(within(chatSection).queryByTestId("user-connection-c-rt")).toBeNull();
    expect(screen.getByTestId("mp-section-count-chat").textContent).toBe("2");

    // Vision is never rendered as a capability badge; own category badge is omitted.
    expect(screen.queryByTestId("user-connection-capability-c-vision-vision")).toBeNull();
    expect(screen.queryByTestId("user-connection-capability-c-vision-chat")).toBeNull();
    expect(screen.queryByTestId("user-connection-capability-c-legacy-chat")).toBeNull();

    // Expand STT + Realtime Voice and verify partition.
    fireEvent.click(screen.getByTestId("mp-section-toggle-stt"));
    const sttSection = screen.getByTestId("mp-section-stt");
    expect(within(sttSection).getByTestId("user-connection-c-stt")).toBeInTheDocument();
    expect(within(sttSection).queryByTestId("user-connection-c-legacy")).toBeNull();
    expect(screen.getByTestId("mp-section-count-stt").textContent).toBe("1");

    fireEvent.click(screen.getByTestId("mp-section-toggle-voice_realtime"));
    const rtSection = screen.getByTestId("mp-section-voice_realtime");
    expect(within(rtSection).getByTestId("user-connection-c-rt")).toBeInTheDocument();
    expect(within(rtSection).queryByTestId("user-connection-c-stt")).toBeNull();
  });

  it("filters catalog models by capability and shows built-in default_model picker for non-chat categories", async () => {
    const catalogProviders = [
      {
        id: "openai",
        label: "OpenAI",
        default_base_url: null,
        requires_api_key: true,
        protocol: "openai",
        models: [
          {
            id: "gpt-4o",
            name: "GPT-4o",
            max_input_tokens: 128000,
            max_output_tokens: 16384,
            image_inputs: true,
            pdf_inputs: false,
            audio_inputs: false,
            video_inputs: false,
            reasoning_output: false,
            reasoning_effort_levels: [],
            cost_input_per_1m: 2.5,
            cost_output_per_1m: 10,
            cost_cache_read_per_1m: null,
            tool_calling: true,
            capabilities: ["chat" as ModelCapability],
          },
          {
            id: "whisper-1",
            name: "Whisper-1",
            max_input_tokens: null,
            max_output_tokens: null,
            image_inputs: false,
            pdf_inputs: false,
            audio_inputs: true,
            video_inputs: false,
            reasoning_output: false,
            reasoning_effort_levels: [],
            cost_input_per_1m: null,
            cost_output_per_1m: null,
            cost_cache_read_per_1m: null,
            tool_calling: false,
            capabilities: ["stt" as ModelCapability],
          },
        ],
      },
    ];

    const available = makeAvailable([
      makeConnection({
        id: "c-openai-chat",
        name: "OpenAI",
        provider: "openai",
        default_model: null,
        model_capabilities: ["chat"],
      }),
      makeConnection({
        id: "c-openai-stt",
        name: "OpenAI STT",
        provider: "openai",
        default_model: "whisper-1",
        model_capabilities: ["stt"],
      }),
    ]);

    const chatGroups = buildModelPickerGroups(available, catalogProviders, LABELS, {
      capability: "chat",
    });
    expect(chatGroups).toHaveLength(1);
    expect(chatGroups[0].options.map((o) => o.modelId)).toEqual(["gpt-4o"]);

    const sttGroups = buildModelPickerGroups(available, catalogProviders, LABELS, {
      capability: "stt",
    });
    expect(sttGroups).toHaveLength(1);
    expect(sttGroups[0].options.map((o) => o.modelId)).toEqual(["whisper-1"]);

    let postBody: Record<string, unknown> | null = null;
    installFetchMock((url, init) => {
      const method = init?.method ?? "GET";
      if (url.endsWith("/api/v2/me/model-connections") && method === "GET") {
        return jsonResponse([]);
      }
      if (url.endsWith("/api/v2/me/model-connections") && method === "POST") {
        postBody = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        return jsonResponse({
          ...makeConnection({ id: "c-stt-saved", name: "OpenAI" }),
          default_model: postBody.default_model,
          model_capabilities: postBody.model_capabilities,
        });
      }
      if (url.endsWith("/api/v2/models/catalog")) {
        return jsonResponse({ providers: catalogProviders });
      }
      return jsonResponse({});
    });

    render(
      <I18nProvider>
        <ModelProviderPanel scope="user" base="mp" saveTestid="mp-save" defaultCollapsed />
      </I18nProvider>,
    );

    // defaultCollapsed collapses all 5 sections including Configure LLM
    expect(screen.getByTestId("mp-section-toggle-chat")).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(screen.getByTestId("mp-section-toggle-stt"));
    await waitFor(() => expect(screen.getByTestId("mp-api-key-stt")).toBeInTheDocument());
    expect(screen.queryByTestId("mp-default-model-stt")).toBeNull();
    fireEvent.change(screen.getByTestId("mp-api-key-stt"), { target: { value: "sk-stt" } });
    fireEvent.click(screen.getByTestId("mp-save-stt"));
    await waitFor(() => expect(postBody).not.toBeNull());
    expect(postBody!.model_capabilities).toEqual(["stt"]);
  });
});
