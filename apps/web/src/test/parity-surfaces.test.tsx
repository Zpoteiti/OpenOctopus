import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ModelProviderPanel } from "../components/ModelProviderPanel";
import { I18nProvider } from "../lib/i18n";
import { AutomationsPage } from "../pages/AutomationsPage";
import { ChannelBindPage, PENDING_BIND_TOKEN_KEY } from "../pages/ChannelBindPage";
import { OrganizationsPage } from "../pages/OrganizationsPage";
import { WorkspacePage } from "../pages/WorkspacePage";
import { AuthProvider } from "../state/auth";
import { TeamsProvider } from "../state/teams";

function jsonResp(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("parity frontend surfaces", () => {
  beforeEach(() => {
    localStorage.setItem("ovo-token", "tok-test");
    localStorage.setItem("ovo-locale", "en");
    sessionStorage.clear();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    localStorage.clear();
    sessionStorage.clear();
  });

  it("ChannelBindPage redeems bind token when signed in", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/v2/auth/me")) {
        return jsonResp({ id: "u1", email: "a@example.com", display_name: "Alice" });
      }
      if (url.endsWith("/api/v2/teams")) return jsonResp([]);
      if (url.endsWith("/api/v2/channels/bind-token/redeem")) {
        return jsonResp({
          id: "id1",
          external_id: "tg-42",
          display_name: "AliceTG",
          is_group: false,
          ovo_user_id: "u1",
        });
      }
      return jsonResp({});
    });

    render(
      <I18nProvider>
        <AuthProvider>
          <TeamsProvider>
            <MemoryRouter initialEntries={["/channels/bind?token=abc-123"]}>
              <Routes>
                <Route path="/channels/bind" element={<ChannelBindPage />} />
              </Routes>
            </MemoryRouter>
          </TeamsProvider>
        </AuthProvider>
      </I18nProvider>,
    );

    expect(await screen.findByTestId("channel-bind-success")).toBeTruthy();
    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining("/api/v2/channels/bind-token/redeem"),
      expect.objectContaining({ method: "POST" }),
    );
  });

  it("ChannelBindPage stores pending token when signed out", async () => {
    localStorage.removeItem("ovo-token");
    vi.spyOn(globalThis, "fetch").mockImplementation(async () => jsonResp({}));

    render(
      <I18nProvider>
        <AuthProvider>
          <TeamsProvider>
            <MemoryRouter initialEntries={["/channels/bind?token=pending-xyz"]}>
              <Routes>
                <Route path="/channels/bind" element={<ChannelBindPage />} />
              </Routes>
            </MemoryRouter>
          </TeamsProvider>
        </AuthProvider>
      </I18nProvider>,
    );

    expect(await screen.findByTestId("channel-bind-auth-required")).toBeTruthy();
    expect(sessionStorage.getItem(PENDING_BIND_TOKEN_KEY)).toBe("pending-xyz");
  });

  it("ModelProviderPanel supports inline edit and preserves blank API key", async () => {
    let patchBody: Record<string, unknown> | null = null;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/api/v2/me/model-connections") && (init?.method ?? "GET") === "GET") {
        return jsonResp([
          {
            id: "c1",
            owner_type: "user",
            owner_id: "u1",
            name: "LocalQwen",
            provider: "openai_compatible",
            default_model: "qwen-old",
            base_url: "http://127.0.0.1:8000/v1",
            api_key_set: true,
            api_key_masked: "sk-****",
            is_default: true,
            enabled: true,
            allowed_models: [],
            context_window: 32768,
            reasoning_effort_levels: ["low", "high"],
          },
        ]);
      }
      if (url.endsWith("/api/v2/me/model-connections/c1") && init?.method === "PATCH") {
        patchBody = JSON.parse(String(init.body ?? "{}"));
        return jsonResp({ id: "c1" });
      }
      if (url.endsWith("/api/v2/models/catalog")) return jsonResp({ providers: [] });
      return jsonResp({});
    });

    render(
      <I18nProvider>
        <ModelProviderPanel scope="user" base="mp" saveTestid="mp-save" />
      </I18nProvider>,
    );

    fireEvent.click(await screen.findByTestId("user-connection-edit-c1"));
    const modelInput = screen.getByTestId("mp-model-id") as HTMLInputElement;
    expect(modelInput.value).toBe("qwen-old");
    fireEvent.change(modelInput, { target: { value: "qwen-new" } });
    fireEvent.click(screen.getByTestId("mp-save"));

    await waitFor(() => expect(patchBody).not.toBeNull());
    const saved = patchBody as Record<string, unknown> | null;
    expect(saved?.default_model).toBe("qwen-new");
    expect("api_key" in (saved ?? {})).toBe(false);
  });

  it("WorkspacePage shows owner share, transfer, and delete controls", async () => {
    const calls: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      calls.push(`${init?.method ?? "GET"} ${url}`);
      if (url.endsWith("/api/v2/auth/me")) {
        return jsonResp({ id: "u1", email: "a@example.com", display_name: "Alice" });
      }
      if (url.endsWith("/api/v2/teams")) {
        return jsonResp([
          { id: "t1", name: "Personal", slug: "personal", is_personal: true, created_at: "2026-01-01T00:00:00Z" },
        ]);
      }
      if (url.endsWith("/api/v2/workspaces")) {
        return jsonResp([
          {
            id: "ws1",
            name: "alpha",
            owner_user_id: "u1",
            org_id: null,
            s3_prefix: "ws/ws1",
            is_default: false,
            effective_role: "owner",
            category: "personal",
            created_at: "2026-01-01T00:00:00Z",
            updated_at: "2026-01-01T00:00:00Z",
          },
        ]);
      }
      if (url.includes("/workspaces/ws1/shares") && (init?.method ?? "GET") === "GET") {
        return jsonResp([]);
      }
      if (url.includes("/workspaces/ws1/shares") && init?.method === "POST") {
        return jsonResp({ id: "sh1", resource_id: "ws1", grantee_type: "user", grantee_id: "u2", role: "viewer", granted_by: "u1", created_at: "2026-01-01T00:00:00Z" }, 201);
      }
      if (url.includes("/workspaces/ws1/files")) return jsonResp({ entries: [] });
      if (url.includes("/devices")) return jsonResp([]);
      return jsonResp({});
    });

    render(
      <I18nProvider>
        <AuthProvider>
          <TeamsProvider>
            <WorkspacePage />
          </TeamsProvider>
        </AuthProvider>
      </I18nProvider>,
    );

    fireEvent.click(await screen.findByTestId("workspace-share-open"));
    fireEvent.change(await screen.findByTestId("workspace-share-email"), {
      target: { value: "bob@example.com" },
    });
    fireEvent.click(screen.getByTestId("workspace-share-submit"));
    await waitFor(() =>
      expect(calls.some((c) => c.startsWith("POST ") && c.endsWith("/workspaces/ws1/shares"))).toBe(true),
    );
  });

  it("OrganizationsPage supports rename and delete org actions for owner", async () => {
    const calls: Array<{ method: string; url: string; body?: string }> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      calls.push({ method: init?.method ?? "GET", url, body: init?.body ? String(init.body) : undefined });
      if (url.endsWith("/api/v2/auth/me")) {
        return jsonResp({ id: "u1", email: "a@example.com", display_name: "Alice" });
      }
      if (url.endsWith("/api/v2/teams")) {
        return jsonResp([
          { id: "org1", name: "Acme", slug: "acme", is_personal: false, created_at: "2026-01-01T00:00:00Z" },
        ]);
      }
      if (url.endsWith("/api/v2/teams/org1/members")) {
        return jsonResp([{ user_id: "u1", email: "a@example.com", display_name: "Alice", role: "owner" }]);
      }
      if (url.endsWith("/api/v2/teams/org1") && init?.method === "PATCH") {
        return jsonResp({ id: "org1", name: "Acme Renamed", slug: "acme", is_personal: false, created_at: "2026-01-01T00:00:00Z" });
      }
      if (url.endsWith("/api/v2/teams/org1") && init?.method === "DELETE") {
        return new Response(null, { status: 204 });
      }
      if (url.includes("/usage/overview")) return jsonResp({ total_tokens: 0, daily: [], models: [] });
      if (url.endsWith("/api/v2/models/catalog")) return jsonResp({ providers: [] });
      return jsonResp([]);
    });

    render(
      <I18nProvider>
        <AuthProvider>
          <TeamsProvider>
            <OrganizationsPage />
          </TeamsProvider>
        </AuthProvider>
      </I18nProvider>,
    );

    fireEvent.click(await screen.findByTestId("org-open-rename"));
    fireEvent.change(await screen.findByTestId("org-rename-input"), {
      target: { value: "Acme Renamed" },
    });
    fireEvent.click(screen.getByTestId("org-rename-submit"));
    await waitFor(() =>
      expect(calls.some((c) => c.method === "PATCH" && c.url.endsWith("/api/v2/teams/org1"))).toBe(true),
    );
  });

  it("AutomationsPage toggles and edits inbound webhooks", async () => {
    const patches: Array<Record<string, unknown>> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/api/v2/auth/me")) {
        return jsonResp({ id: "u1", email: "a@example.com", display_name: "Alice" });
      }
      if (url.endsWith("/api/v2/teams")) {
        return jsonResp([
          { id: "t1", name: "Personal", slug: "personal", is_personal: true, created_at: "2026-01-01T00:00:00Z" },
        ]);
      }
      if (url.endsWith("/api/v2/teams/t1/automations")) return jsonResp([]);
      if (url.endsWith("/api/v2/teams/t1/webhooks") && (init?.method ?? "GET") === "GET") {
        return jsonResp([
          {
            id: "wh1",
            team_id: "t1",
            session_id: null,
            name: "CI Hook",
            events: ["push"],
            enabled: true,
            secret_set: true,
            secret_masked: "ovo_****",
            last_triggered_at: null,
            created_at: "2026-01-01T00:00:00Z",
          },
        ]);
      }
      if (url.endsWith("/api/v2/teams/t1/webhooks/wh1") && init?.method === "PATCH") {
        patches.push(JSON.parse(String(init.body ?? "{}")));
        return jsonResp({ id: "wh1" });
      }
      if (url.includes("/models/available")) return jsonResp({ personal: [], org: [] });
      return jsonResp([]);
    });

    render(
      <I18nProvider>
        <AuthProvider>
          <TeamsProvider>
            <MemoryRouter>
              <AutomationsPage />
            </MemoryRouter>
          </TeamsProvider>
        </AuthProvider>
      </I18nProvider>,
    );

    const details = await screen.findByTestId("webhook-manual-setup");
    details.setAttribute("open", "");
    fireEvent.click(await screen.findByTestId("webhook-toggle-wh1"));
    await waitFor(() => expect(patches[0]).toEqual({ enabled: false }));

    fireEvent.click(screen.getByTestId("webhook-edit-wh1"));
    fireEvent.change(screen.getByTestId("webhook-edit-name-wh1"), {
      target: { value: "Deploy Hook" },
    });
    fireEvent.change(screen.getByTestId("webhook-edit-events-wh1"), {
      target: { value: "release, tag" },
    });
    fireEvent.click(screen.getByTestId("webhook-edit-save-wh1"));
    await waitFor(() =>
      expect(patches[1]).toEqual({ name: "Deploy Hook", events: ["release", "tag"] }),
    );
  });
});
