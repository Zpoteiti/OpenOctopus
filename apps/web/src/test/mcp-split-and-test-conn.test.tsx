import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApprovalCard } from "../components/ApprovalCard";
import { ModelPicker, type ModelPickerGroup } from "../components/ModelPicker";
import { ModelProviderPanel } from "../components/ModelProviderPanel";
import { I18nProvider } from "../lib/i18n";
import { McpPage } from "../pages/McpPage";
import { OrganizationsPage } from "../pages/OrganizationsPage";
import { AuthProvider } from "../state/auth";
import { TeamsProvider } from "../state/teams";

function jsonResp(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function wrapProviders(node: React.ReactNode) {
  return (
    <I18nProvider>
      <AuthProvider>
        <TeamsProvider>
          <MemoryRouter>{node}</MemoryRouter>
        </TeamsProvider>
      </AuthProvider>
    </I18nProvider>
  );
}

const USER = { id: "u1", email: "alice@example.com", display_name: "Alice" };
const PERSONAL_TEAM = {
  id: "t-personal",
  name: "Personal",
  slug: "personal",
  is_personal: true,
  permission_mode: "request_review",
  native_search_enabled: true,
};
const ORG_TEAM = {
  id: "t-org",
  name: "ZhengQi",
  slug: "zhengqi",
  is_personal: false,
  permission_mode: "request_review",
  native_search_enabled: true,
};

describe("MCP split, Test Connection safety, HITL secret card, and 3-level ModelPicker", () => {
  beforeEach(() => {
    localStorage.setItem("ovo-token", "tok-test");
    localStorage.setItem("ovo-locale", "en");
  });

  afterEach(() => {
    vi.restoreAllMocks();
    localStorage.clear();
  });

  it("McpPage is personal/device only, hides OAuth controls on none/bearer, and shows bearer input", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/v2/auth/me")) return jsonResp(USER);
      if (url.endsWith("/api/v2/teams")) return jsonResp([PERSONAL_TEAM, ORG_TEAM]);
      if (url.endsWith("/api/v2/me/devices")) return jsonResp([]);
      if (url.endsWith(`/api/v2/teams/${PERSONAL_TEAM.id}/mcp/servers`)) {
        return jsonResp([
          {
            id: "s-none",
            team_id: PERSONAL_TEAM.id,
            user_id: USER.id,
            tier: "personal_remote",
            name: "PublicDocs",
            transport: "http",
            url: "https://docs.example.com/mcp",
            device_id: null,
            auth_mode: "none",
            credentials_set: false,
            credentials_masked: "",
            enabled: true,
            created_at: "2026-12-22T00:00:00Z",
          },
          {
            id: "s-bearer",
            team_id: PERSONAL_TEAM.id,
            user_id: USER.id,
            tier: "personal_remote",
            name: "PrivateApi",
            transport: "http",
            url: "https://api.example.com/mcp",
            device_id: null,
            auth_mode: "bearer",
            credentials_set: true,
            credentials_masked: "••••99",
            enabled: true,
            created_at: "2026-12-22T00:00:00Z",
          },
        ]);
      }
      return jsonResp({});
    });

    render(wrapProviders(<McpPage />));
    await waitFor(() => expect(screen.getByTestId("mcp-server-s-none")).toBeInTheDocument());
    expect(screen.queryByTestId("mcp-oauth-s-none")).toBeNull();
    expect(screen.queryByTestId("mcp-oauth-s-bearer")).toBeNull();

    fireEvent.click(screen.getByTestId("mcp-new-toggle"));
    const tierSelect = screen.getByTestId("mcp-tier") as HTMLSelectElement;
    const optionValues = [...tierSelect.options].map((opt) => opt.value);
    expect(optionValues).toEqual(["personal_remote", "device"]);
    expect(optionValues).not.toContain("server");

    fireEvent.change(screen.getByTestId("mcp-auth-mode"), { target: { value: "bearer" } });
    expect(screen.getByTestId("mcp-bearer-token")).toBeInTheDocument();
  });

  it("OrganizationsPage Shared MCP tab separates admin CRUD from member OAuth view", async () => {
    const createBodies: Array<Record<string, unknown>> = [];
    let role = "admin";
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.endsWith("/api/v2/auth/me")) return jsonResp(USER);
      if (url.endsWith("/api/v2/teams")) return jsonResp([PERSONAL_TEAM, ORG_TEAM]);
      if (url.endsWith(`/api/v2/teams/${ORG_TEAM.id}`)) return jsonResp(ORG_TEAM);
      if (url.endsWith(`/api/v2/teams/${ORG_TEAM.id}/members`)) {
        return jsonResp([{ user_id: USER.id, email: USER.email, display_name: "Alice", role }]);
      }
      if (url.endsWith(`/api/v2/teams/${ORG_TEAM.id}/invites`)) return jsonResp([]);
      if (url.endsWith(`/api/v2/teams/${ORG_TEAM.id}/groups`)) return jsonResp([]);
      if (url.endsWith(`/api/v2/teams/${ORG_TEAM.id}/model-connections`)) return jsonResp([]);
      if (url.endsWith(`/api/v2/teams/${ORG_TEAM.id}/channels/connections`)) return jsonResp([]);
      if (url.endsWith(`/api/v2/teams/${ORG_TEAM.id}/devices`)) return jsonResp([]);
      if (url.endsWith("/api/v2/workspaces")) return jsonResp([]);
      if (url.endsWith(`/api/v2/teams/${ORG_TEAM.id}/mcp/servers`) && method === "GET") {
        return jsonResp([
          {
            id: "org-s1",
            team_id: ORG_TEAM.id,
            user_id: null,
            tier: "server",
            name: "OrgOAuthMcp",
            transport: "http",
            url: "https://org.example.com/mcp",
            device_id: null,
            auth_mode: "oauth",
            credentials_set: false,
            credentials_masked: "",
            enabled: true,
            created_at: "2026-12-22T00:00:00Z",
          },
        ]);
      }
      if (url.endsWith(`/api/v2/teams/${ORG_TEAM.id}/mcp/servers`) && method === "POST") {
        createBodies.push(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>);
        return jsonResp({ id: "org-s2", team_id: ORG_TEAM.id, tier: "server" }, 201);
      }
      if (url.endsWith("/oauth/status")) return jsonResp({ authorized: false });
      return jsonResp({});
    });

    const view = render(wrapProviders(<OrganizationsPage />));
    await waitFor(() => expect(screen.getByTestId("orgs-tab-mcp")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("orgs-tab-mcp"));
    await waitFor(() => expect(screen.getByTestId("mcp-server-org-s1")).toBeInTheDocument());
    expect(screen.getByTestId("mcp-oauth-connect-org-s1")).toBeInTheDocument();
    expect(screen.getByTestId("org-mcp-new-toggle")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("org-mcp-new-toggle"));
    fireEvent.change(screen.getByTestId("mcp-name"), { target: { value: "SharedDocs" } });
    fireEvent.change(screen.getByTestId("mcp-auth-mode"), { target: { value: "none" } });
    fireEvent.change(screen.getByTestId("mcp-url"), { target: { value: "https://shared.example.com/mcp" } });
    fireEvent.click(screen.getByTestId("mcp-create-submit"));
    await waitFor(() => expect(createBodies).toHaveLength(1));
    expect(createBodies[0].tier).toBe("server");
    view.unmount();

    // Regular member: sees org shared MCP + OAuth button, NO admin create/delete buttons.
    role = "member";
    render(wrapProviders(<OrganizationsPage />));
    await waitFor(() => expect(screen.getByTestId("orgs-tab-mcp")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("orgs-tab-mcp"));
    await waitFor(() => expect(screen.getByTestId("mcp-server-org-s1")).toBeInTheDocument());
    expect(screen.getByTestId("mcp-oauth-connect-org-s1")).toBeInTheDocument();
    expect(screen.queryByTestId("org-mcp-new-toggle")).toBeNull();
    expect(screen.queryByTestId("mcp-delete-org-s1")).toBeNull();
  });

  it("ModelProviderPanel Test Connection is read-only, preserves fields on 200 & 502, and sends connection_id on edit", async () => {
    const writes: string[] = [];
    const testBodies: Array<Record<string, unknown>> = [];
    let probeStatus = 200;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.endsWith("/api/v2/auth/me")) return jsonResp(USER);
      if (url.endsWith("/api/v2/teams")) return jsonResp([ORG_TEAM]);
      if (url.endsWith("/api/v2/models/catalog")) return jsonResp({ providers: [] });
      if (url.endsWith(`/api/v2/teams/${ORG_TEAM.id}/model-connections`) && method === "GET") {
        return jsonResp([
          {
            id: "c-saved",
            owner_type: "org",
            owner_id: ORG_TEAM.id,
            name: "SavedCustom",
            provider: "openai_compatible",
            api_key_set: true,
            api_key_masked: "••••abcd",
            base_url: "https://saved.example/v1",
            default_model: "model-x",
            default_variant: null,
            allowed_models: null,
            is_default: false,
            enabled: true,
            created_at: "2026-12-22T00:00:00Z",
            updated_at: "2026-12-22T00:00:00Z",
          },
        ]);
      }
      if (url.endsWith("/api/v2/model-config/test") && method === "POST") {
        testBodies.push(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>);
        if (probeStatus === 502) {
          return jsonResp({ detail: { error: "provider_error", message: "boom" } }, 502);
        }
        return jsonResp({
          ok: true,
          provider: "openai_compatible",
          model_name: "deepseek-v4",
          latency_ms: 42,
          reply_preview: "pong",
        });
      }
      if (method === "POST" || method === "PATCH" || method === "DELETE") {
        writes.push(`${method} ${url}`);
      }
      return jsonResp({});
    });

    render(
      wrapProviders(
        <ModelProviderPanel
          scope="org"
          teamId={ORG_TEAM.id}
          base="orgmodel"
          saveTestid="orgmodel-save"
        />,
      ),
    );
    await waitFor(() => expect(screen.getByTestId("orgmodel-provider")).toBeInTheDocument());

    fireEvent.change(screen.getByTestId("orgmodel-provider"), {
      target: { value: "openai_compatible" },
    });
    fireEvent.change(screen.getByTestId("orgmodel-label"), { target: { value: "DTMaaS" } });
    fireEvent.change(screen.getByTestId("orgmodel-base-url"), {
      target: { value: "https://dt.example/v1" },
    });
    fireEvent.change(screen.getByTestId("orgmodel-model-id"), {
      target: { value: "deepseek-v4" },
    });
    fireEvent.change(screen.getByTestId("orgmodel-api-key"), {
      target: { value: "sk-keep-me" },
    });
    // Optional metadata fields are hidden until Advanced options is expanded.
    expect(screen.queryByTestId("orgmodel-context-window")).toBeNull();
    expect(screen.getByTestId("orgmodel-advanced-toggle")).toHaveAttribute(
      "aria-expanded",
      "false",
    );
    fireEvent.click(screen.getByTestId("orgmodel-advanced-toggle"));
    expect(screen.getByTestId("orgmodel-advanced-toggle")).toHaveAttribute(
      "aria-expanded",
      "true",
    );
    fireEvent.change(screen.getByTestId("orgmodel-context-window"), {
      target: { value: "262144" },
    });

    // 200 OK keeps every field and triggers zero writes.
    fireEvent.click(screen.getByTestId("orgmodel-test-connection"));
    await waitFor(() => expect(screen.getByTestId("orgmodel-test-result")).toBeInTheDocument());
    expect(screen.getByTestId("orgmodel-label")).toHaveValue("DTMaaS");
    expect(screen.getByTestId("orgmodel-base-url")).toHaveValue("https://dt.example/v1");
    expect(screen.getByTestId("orgmodel-model-id")).toHaveValue("deepseek-v4");
    expect(screen.getByTestId("orgmodel-api-key")).toHaveValue("sk-keep-me");
    expect(screen.getByTestId("orgmodel-context-window")).toHaveValue("262144");

    // 502 error also keeps every field and triggers zero writes.
    probeStatus = 502;
    fireEvent.click(screen.getByTestId("orgmodel-test-connection"));
    await waitFor(() => expect(screen.getByTestId("orgmodel-test-error")).toBeInTheDocument());
    expect(screen.getByTestId("orgmodel-label")).toHaveValue("DTMaaS");
    expect(screen.getByTestId("orgmodel-api-key")).toHaveValue("sk-keep-me");
    expect(writes).toEqual([]);

    // Edit mode with blank API key sends connection_id on Test Connection.
    probeStatus = 200;
    fireEvent.click(screen.getByTestId("org-connection-edit-c-saved"));
    fireEvent.click(screen.getByTestId("orgmodel-test-connection"));
    await waitFor(() => expect(testBodies).toHaveLength(3));
    expect(testBodies[2].connection_id).toBe("c-saved");
    expect(writes).toEqual([]);
  });

  it("ApprovalCard renders password inputs for secret tools and passes secrets on approve only", async () => {
    const onDecision = vi.fn(async () => undefined);
    const { rerender } = render(
      <I18nProvider>
        <ApprovalCard
          approval={{
            session_id: "s1",
            pending: true,
            allowed_decisions: ["approve", "reject"],
            actions: [
              {
                name: "ovo_configure_model",
                args: {
                  provider: "openai",
                  scope: "personal",
                  reasoning_effort_levels: ["low", "high"],
                },
              },
            ],
          }}
          onDecision={onDecision}
        />
      </I18nProvider>,
    );

    const apiKeyInput = screen.getByTestId("approval-secret-api_key") as HTMLInputElement;
    expect(apiKeyInput.type).toBe("password");
    // reasoning_effort_levels must NOT render as multi-select option chips.
    expect(screen.queryByTestId("approval-options")).toBeNull();

    fireEvent.change(apiKeyInput, { target: { value: "sk-from-hitl" } });
    fireEvent.click(screen.getByTestId("decision-approve"));
    await waitFor(() => expect(onDecision).toHaveBeenCalledTimes(1));
    expect(onDecision).toHaveBeenCalledWith("approve", undefined, { api_key: "sk-from-hitl" });
    expect(apiKeyInput.value).toBe("");

    onDecision.mockClear();
    rerender(
      <I18nProvider>
        <ApprovalCard
          approval={{
            session_id: "s1",
            pending: true,
            allowed_decisions: ["approve", "reject"],
            actions: [
              {
                name: "ovo_configure_mcp",
                args: { name: "PrivMcp", auth_mode: "bearer" },
              },
            ],
          }}
          onDecision={onDecision}
        />
      </I18nProvider>,
    );
    const bearerInput = screen.getByTestId("approval-secret-bearer_token") as HTMLInputElement;
    fireEvent.change(bearerInput, { target: { value: "tok-reject-me" } });
    fireEvent.click(screen.getByTestId("decision-reject"));
    await waitFor(() => expect(onDecision).toHaveBeenCalledTimes(1));
    expect(onDecision).toHaveBeenCalledWith("reject", undefined, undefined);
  });

  it("ModelPicker renders 3-level Owner -> Provider -> Model hierarchy with one-click owner collapse", async () => {
    const groups: ModelPickerGroup[] = [
      {
        id: "org-sf",
        providerLabel: "SiliconFlow",
        ownerLabel: "ZhengQi",
        scope: "org",
        options: [
          {
            value: "org-sf::qwen",
            modelId: "qwen",
            modelLabel: "Qwen 4",
            providerLabel: "SiliconFlow",
            ownerLabel: "ZhengQi",
            scope: "org",
          },
        ],
      },
      {
        id: "org-dt",
        providerLabel: "DTMaaS",
        ownerLabel: "ZhengQi",
        scope: "org",
        options: [
          {
            value: "org-dt::ds",
            modelId: "ds",
            modelLabel: "DeepSeek V4",
            providerLabel: "DTMaaS",
            ownerLabel: "ZhengQi",
            scope: "org",
          },
        ],
      },
      {
        id: "p-gemini",
        providerLabel: "Google Gemini",
        ownerLabel: "Personal",
        scope: "personal",
        options: [
          {
            value: "p-gemini::flash",
            modelId: "flash",
            modelLabel: "Gemini Flash",
            providerLabel: "Google Gemini",
            ownerLabel: "Personal",
            scope: "personal",
          },
        ],
      },
    ];

    render(
      <I18nProvider>
        <ModelPicker groups={groups} value="p-gemini::flash" onChange={() => undefined} />
      </I18nProvider>,
    );

    fireEvent.click(screen.getByTestId("chat-model"));
    await waitFor(() =>
      expect(screen.getByTestId("chat-model-owner-personal")).toBeInTheDocument(),
    );
    expect(screen.getByTestId("chat-model-owner-org::ZhengQi")).toBeInTheDocument();
    expect(screen.getByTestId("chat-model-group-org-sf")).toBeInTheDocument();
    expect(screen.getByTestId("chat-model-group-org-dt")).toBeInTheDocument();

    // One-click collapse of ZhengQi hides both providers while Personal remains visible.
    fireEvent.click(screen.getByTestId("chat-model-owner-org::ZhengQi"));
    expect(screen.queryByTestId("chat-model-group-org-sf")).toBeNull();
    expect(screen.queryByTestId("chat-model-group-org-dt")).toBeNull();
    expect(screen.getByTestId("chat-model-group-p-gemini")).toBeInTheDocument();

    // Searching auto-expands the collapsed owner and provider.
    fireEvent.change(screen.getByTestId("chat-model-search"), { target: { value: "deepseek" } });
    await waitFor(() =>
      expect(screen.getByTestId("chat-model-option-org-dt::ds")).toBeInTheDocument(),
    );
  });
});
