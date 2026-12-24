/**
 * v2.1 UX redesign regressions:
 * - Topbar Devices popover opens WITHOUT navigating away (Esc dismisses).
 * - Chat read-only banner hides the composer for `channel_kind` conversations.
 * - Chat composer: per-message permission mode selector + context-usage ring
 *   popover; the selected mode is passed through `send`.
 * - McpPage renders real `skill.content` (not empty!) + recursive `files` tree.
 * - WorkspacePage 3-pane tree (Personal / Shared with me / Org) + Excel
 *   markdown preview.
 * - OrganizationsPage permission groups tab + `share_org_models` toggle.
 * - ModelProviderPanel progressive disclosure (built-in vs custom) in BOTH
 *   Personal Settings and Org Models.
 * - AutomationsPage alarm-clock summary + Ask-OvO webhook CTA.
 * - SettingsPage: exactly ONE permission-mode control & ONE SearXNG toggle.
 */

import { fireEvent, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { beforeEach, expect, it } from "vitest";

import { ChatView } from "../components/ChatView";
import { Layout } from "../components/Layout";
import { AutomationsPage } from "../pages/AutomationsPage";
import { McpPage } from "../pages/McpPage";
import { OrganizationsPage } from "../pages/OrganizationsPage";
import { SettingsPage } from "../pages/SettingsPage";
import { WorkspacePage } from "../pages/WorkspacePage";
import { ChatProvider } from "../state/chat";
import type { SendMessageOptions } from "../lib/types";
import {
  installFetchMock,
  jsonResponse,
  renderWithProviders,
  TEAM_A,
  TEAM_PERSONAL,
  TEST_USER,
} from "./helpers";

const EMPTY_STREAM = { active: false, text: "" };

function LocationProbe() {
  const location = useLocation();
  return <span data-testid="loc-probe">{`${location.pathname}${location.search}`}</span>;
}

beforeEach(() => {
  localStorage.clear();
});

// ---------------------------------------------------------------------------
// 1. Topbar Devices popover — opens without navigating away
// ---------------------------------------------------------------------------

it("the topbar Devices pill opens a popover WITHOUT navigating away", async () => {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.endsWith("/me/devices")) {
      return jsonResponse([
        {
          id: "dev-1",
          team_id: TEAM_PERSONAL.id,
          user_id: TEST_USER.id,
          name: "Work Laptop",
          platform: "linux",
          allow_exec: true,
          allow_file_write: true,
          allow_web_fetch: true,
          allow_browser: false,
          last_seen_at: "2026-01-01T00:00:00Z",
          online: true,
          effective_role: "owner",
        },
      ]);
    }
    return null;
  });

  renderWithProviders(
    <MemoryRouter initialEntries={["/chat"]}>
      <LocationProbe />
      <ChatProvider teamId={null}>
        <Layout>
          <div data-testid="page-body">page</div>
        </Layout>
      </ChatProvider>
    </MemoryRouter>,
  );

  // The pill shows the online count.
  await waitFor(() => expect(screen.getByTestId("device-status")).toBeInTheDocument());
  expect(screen.getByTestId("device-status").textContent).toContain("0 devices online");

  // Clicking the pill opens the popover — the route must NOT change.
  fireEvent.click(screen.getByTestId("device-status"));
  await waitFor(() => expect(screen.getByTestId("devices-popover")).toBeInTheDocument());
  expect(screen.getByTestId("loc-probe").textContent).toBe("/chat");
  await waitFor(() =>
    expect(screen.getByTestId("devices-popover-row-dev-1").textContent).toContain("Work Laptop"),
  );
  expect(screen.getByTestId("devices-popover-manage")).toBeInTheDocument();
  expect(screen.getByTestId("devices-popover-connect").getAttribute("href")).toBe("/devices?add=1");

  // Escape dismisses the popover.
  fireEvent.keyDown(document, { key: "Escape" });
  await waitFor(() => expect(screen.queryByTestId("devices-popover")).toBeNull());
});

// ---------------------------------------------------------------------------
// 2. Chat read-only mirror for 3rd-party IM channels
// ---------------------------------------------------------------------------

it("a channel_kind conversation shows the read-only banner and hides the composer", () => {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    return null;
  });

  renderWithProviders(
    <ChatView
      messages={[]}
      streaming={EMPTY_STREAM}
      approval={null}
      onSend={async () => true}
      onDecision={() => undefined}
      channelKind="wechat"
    />,
  );

  const banner = screen.getByTestId("channel-readonly-banner");
  expect(banner).toBeInTheDocument();
  expect(banner.textContent).toContain("wechat");
  expect(banner.textContent).toContain("Read-only mirror");
  // The composer textarea and send button are hidden for mirrors.
  expect(screen.queryByTestId("chat-composer")).toBeNull();
  expect(screen.queryByTestId("chat-send")).toBeNull();
});

// ---------------------------------------------------------------------------
// 3. Chat composer — permission mode selector + context usage ring
// ---------------------------------------------------------------------------

it("the composer carries a per-message permission mode and a context-usage ring popover", async () => {
  const onSend = async (_content: string, _options?: SendMessageOptions) => true;
  const sendSpy = { calls: [] as Array<[string, SendMessageOptions | undefined]> };

  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/models/available")) {
      return jsonResponse({
        org: [
          {
            id: "conn-org",
            owner_type: "org",
            owner_id: TEAM_A.id,
            name: "Org GPT",
            provider: "openai",
            api_key_set: true,
            api_key_masked: "sk-***",
            base_url: null,
            default_model: "gpt-4o",
            default_variant: null,
            allowed_models: null,
            is_default: true,
            enabled: true,
            created_at: "2026-01-01T00:00:00Z",
            updated_at: "2026-01-01T00:00:00Z",
            owner_name: "Team Alpha",
          },
        ],
        personal: [],
      });
    }
    if (url.endsWith("/models/catalog")) return jsonResponse({ providers: [] });
    if (url.endsWith("/context-usage")) {
      return jsonResponse({
        used_tokens: 30_000,
        max_tokens: 100_000,
        percent: 30,
        auto_compact_threshold: 0.8,
      });
    }
    return null;
  });

  renderWithProviders(
    <ChatView
      teamId={TEAM_A.id}
      sessionId="s-1"
      messages={[]}
      streaming={EMPTY_STREAM}
      approval={null}
      onSend={(content, options) => {
        sendSpy.calls.push([content, options]);
        return onSend(content, options);
      }}
      onDecision={() => undefined}
    />,
  );

  // Per-message permission mode selector defaults to request_review.
  await waitFor(() => expect(screen.getByTestId("chat-permission-mode")).toBeInTheDocument());
  expect(
    (screen.getByTestId("chat-permission-mode") as HTMLSelectElement).value,
  ).toBe("request_review");

  // Unified model picker groups org connections with their owner label inside the popover.
  await waitFor(() => expect(screen.getByTestId("chat-model")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("chat-model"));
  await waitFor(() => expect(screen.getByTestId("chat-model-popover")).toBeInTheDocument());
  expect(screen.getByTestId("chat-model-popover").textContent).toContain("Team Alpha");

  // Context ring popover shows the live usage.
  fireEvent.click(screen.getByTestId("context-ring-button"));
  await waitFor(() => expect(screen.getByTestId("context-ring-popover")).toBeInTheDocument());
  expect(screen.getByTestId("context-usage-percent").textContent).toContain("30%");
  expect(screen.getByTestId("context-ring-popover").textContent).toContain("Auto-compacts silently at 80%");
  expect(screen.getByTestId("context-compact-now")).toBeInTheDocument();

  // Flipping the mode per message passes it through send().
  fireEvent.change(screen.getByTestId("chat-permission-mode"), {
    target: { value: "turbo" },
  });
  fireEvent.change(screen.getByTestId("chat-composer"), { target: { value: "go turbo" } });
  fireEvent.click(screen.getByTestId("chat-send"));
  await waitFor(() => expect(sendSpy.calls.length).toBe(1));
  expect(sendSpy.calls[0][0]).toBe("go turbo");
  expect(sendSpy.calls[0][1]?.permission_mode).toBe("turbo");
});

// ---------------------------------------------------------------------------
// 4. McpPage — real skill.content + recursive files tree
// ---------------------------------------------------------------------------

it("McpPage renders skill.content (not empty) and a recursive files tree", async () => {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/skills")) {
      return jsonResponse([
        {
          name: "built-in-skill",
          path: "skills/built-in",
          description: "A built-in skill.",
          read_only: true,
          content: "# Built-in skill\nAlways do the right thing.",
          files: [
            {
              relative_path: "SKILL.md",
              path: "skills/built-in/SKILL.md",
              content: "# Entry\nEntry instructions.",
              is_entry: true,
            },
            {
              relative_path: "references/guide.md",
              path: "skills/built-in/references/guide.md",
              content: "# Guide\nReference guide body.",
              is_entry: false,
            },
          ],
        },
      ]);
    }
    return null;
  });

  renderWithProviders(<McpPage />);

  fireEvent.click(screen.getByTestId("mcp-tab-skills"));
  await waitFor(() => expect(screen.getByTestId("skill-expand-built-in-skill")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("skill-expand-built-in-skill"));

  // Recursive tree with the SKILL.md entry + references/ file.
  await waitFor(() => expect(screen.getByTestId("skill-files-built-in-skill")).toBeInTheDocument());
  expect(
    screen.getByTestId("skill-file-node-skills/built-in/SKILL.md").textContent,
  ).toContain("SKILL.md");
  expect(
    screen.getByTestId("skill-file-node-skills/built-in/references/guide.md").textContent,
  ).toContain("guide.md");

  // Clicking the reference file lazy-loads its content into the viewer.
  fireEvent.click(screen.getByTestId("skill-file-node-skills/built-in/references/guide.md"));
  await waitFor(() =>
    expect(screen.getByTestId("skill-file-viewer-built-in-skill").textContent).toContain(
      "Reference guide body.",
    ),
  );
});

it("McpPage renders single-file skill instructions from skill.content", async () => {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/skills")) {
      return jsonResponse([
        {
          name: "legacy-skill",
          path: "skills/legacy",
          description: "",
          // CRITICAL: content present WITHOUT the legacy `instructions` field.
          content: "Legacy instructions body.",
        },
      ]);
    }
    return null;
  });

  renderWithProviders(<McpPage />);
  fireEvent.click(screen.getByTestId("mcp-tab-skills"));
  await waitFor(() => expect(screen.getByTestId("skill-expand-legacy-skill")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("skill-expand-legacy-skill"));

  await waitFor(() =>
    expect(screen.getByTestId("skill-instructions-legacy-skill").textContent).toContain(
      "Legacy instructions body.",
    ),
  );
});

// ---------------------------------------------------------------------------
// 5. WorkspacePage — 3-pane tree + Excel markdown preview
// ---------------------------------------------------------------------------

it("the workspace tree groups Personal / Shared with me / Org and previews xlsx as markdown", async () => {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL, TEAM_A]);
    if (url.endsWith("/teams/teams-a/devices") || url.includes("/teams/team-a/devices")) {
      return jsonResponse([]);
    }
    if (url.endsWith("/workspaces")) {
      return jsonResponse([
        {
          id: "ws-personal",
          name: "My Brain",
          owner_user_id: TEST_USER.id,
          org_id: null,
          s3_prefix: "workspaces/ws-personal/",
          is_default: true,
          effective_role: "owner",
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
          owner_name: "Test User",
          category: "personal",
        },
        {
          id: "ws-shared",
          name: "Shared Notes",
          owner_user_id: "user-2",
          org_id: null,
          s3_prefix: "workspaces/ws-shared/",
          is_default: false,
          effective_role: "viewer",
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
          owner_name: "Zoe",
          category: "shared",
        },
        {
          id: "ws-org",
          name: "Org Docs",
          owner_user_id: "user-3",
          org_id: TEAM_A.id,
          s3_prefix: "workspaces/ws-org/",
          is_default: false,
          effective_role: "editor",
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
          owner_name: "Sam",
          org_name: "Team Alpha",
          category: "org",
        },
      ]);
    }
    if (url.includes("/workspaces/ws-personal/files/preview")) {
      return jsonResponse({
        kind: "markdown",
        filename: "budget.xlsx",
        content_type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        size_bytes: 2048,
        raw_url: "/api/v2/workspaces/ws-personal/files/raw?path=budget.xlsx",
        markdown: "# Budget summary\n\n| Quarter | Total |\n| --- | --- |\n| Q1 | 100 |",
      });
    }
    if (url.includes("/workspaces/ws-personal/files")) {
      return jsonResponse({
        workspace_id: "ws-personal",
        path: "",
        entries: [
          { path: "budget.xlsx", is_dir: false, size: 2048, modified_at: "2026-01-02T00:00:00Z" },
        ],
      });
    }
    return null;
  });

  renderWithProviders(<WorkspacePage />);

  // Pane 1 groups.
  await waitFor(() => expect(screen.getByTestId("workspace-tree")).toBeInTheDocument());
  expect(screen.getByText("Personal")).toBeInTheDocument();
  expect(screen.getByText("Shared with me")).toBeInTheDocument();
  expect(screen.getByText(/Org · Team Alpha/)).toBeInTheDocument();

  // Selecting a workspace drills into pane 2.
  fireEvent.click(screen.getByTestId("workspace-tree-item-My Brain"));
  await waitFor(() => expect(screen.getByTestId("workspace-entry-budget.xlsx")).toBeInTheDocument());

  // Selecting the xlsx file renders it as markdown in pane 3.
  fireEvent.click(screen.getByTestId("workspace-entry-budget.xlsx"));
  await waitFor(() => expect(screen.getByTestId("workspace-md-preview")).toBeInTheDocument());
  expect(screen.getByTestId("workspace-md-preview").textContent).toContain("Budget summary");
  expect(screen.getByTestId("workspace-md-preview").querySelector("table")).not.toBeNull();
  // Fullscreen affordance present.
  expect(screen.getByTestId("workspace-fullscreen-toggle")).toBeInTheDocument();
});

// ---------------------------------------------------------------------------
// 6. OrganizationsPage — permission groups + share_org_models toggle
// ---------------------------------------------------------------------------

it("OrganizationsPage renders the permission-groups tab without share_org_models", async () => {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL, TEAM_A]);
    if (url.endsWith(`/teams/${TEAM_A.id}`)) {
      return jsonResponse(TEAM_A);
    }
    if (url.endsWith(`/teams/${TEAM_A.id}/members`)) {
      return jsonResponse([
        { user_id: TEST_USER.id, email: TEST_USER.email, display_name: TEST_USER.display_name, role: "owner" },
      ]);
    }
    if (url.endsWith(`/teams/${TEAM_A.id}/invites`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_A.id}/groups`)) {
      return jsonResponse([
        {
          id: "grp-1",
          team_id: TEAM_A.id,
          name: "Ops",
          allowed_model_connection_ids: ["conn-1"],
          device_access: "editor",
          allowed_device_ids: null,
          workspace_access: "viewer",
          allowed_workspace_ids: null,
          member_user_ids: [TEST_USER.id],
        },
      ]);
    }
    if (url.endsWith(`/teams/${TEAM_A.id}/model-connections`)) {
      return jsonResponse([
        {
          id: "conn-1",
          owner_type: "org",
          owner_id: TEAM_A.id,
          name: "Org GPT",
          provider: "openai",
          api_key_set: true,
          api_key_masked: "sk-***",
          base_url: null,
          default_model: "gpt-4o",
          default_variant: null,
          allowed_models: null,
          is_default: true,
          enabled: true,
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
        },
      ]);
    }
    if (url.endsWith(`/teams/${TEAM_A.id}/channels/connections`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_A.id}/devices`)) return jsonResponse([]);
    if (url.endsWith("/workspaces")) return jsonResponse([]);
    if (url.endsWith("/models/catalog")) return jsonResponse({ providers: [] });
    return null;
  });

  renderWithProviders(<OrganizationsPage />);

  // Members & Permission Groups is the default tab and renders the group.
  await waitFor(() => expect(screen.getByTestId("org-group-grp-1")).toBeInTheDocument());
  expect(
    (screen.getByTestId("org-group-rename-grp-1") as HTMLInputElement).value,
  ).toBe("Ops");
  expect(screen.getByTestId("org-group-model-grp-1-conn-1")).toBeInTheDocument();

  // Org Models tab no longer renders the removed share_org_models checkbox.
  fireEvent.click(screen.getByTestId("orgs-tab-models"));
  await waitFor(() => expect(screen.getByTestId("orgs-models-tab")).toBeInTheDocument());
  expect(screen.queryByTestId("org-share-models")).not.toBeInTheDocument();
});

// ---------------------------------------------------------------------------
// 7. ModelProviderPanel progressive disclosure (Personal + Org)
// ---------------------------------------------------------------------------

const HIDDEN_BUILT_IN = [
  "model-label",
  "model-base-url",
  "model-context-window",
  "model-reasoning",
  "model-cost-in",
  "model-cost-out",
] as const;

it("Personal Settings: built-in providers hide label/baseURL/context/reasoning/pricing; custom reveals them", async () => {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.endsWith("/me/model-connections")) return jsonResponse([]);
    if (url.endsWith("/models/catalog")) return jsonResponse({ providers: [] });
    if (url.endsWith("/tokens")) return jsonResponse([]);
    if (url.includes(`/teams/${TEAM_PERSONAL.id}/channels/connections`)) return jsonResponse([]);
    return null;
  });

  renderWithProviders(<SettingsPage />);
  await waitFor(() => expect(screen.getByTestId("model-section-toggle-chat")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("model-section-toggle-chat"));
  await waitFor(() => expect(screen.getByTestId("model-provider")).toBeInTheDocument());

  // Built-in (openai) default: ONLY api key (no default-model dropdown either).
  expect(screen.getByTestId("model-api-key")).toBeInTheDocument();
  expect(screen.queryByTestId("model-model-name")).toBeNull();
  for (const testid of HIDDEN_BUILT_IN) {
    expect(screen.queryByTestId(testid)).toBeNull();
  }

  // Switching to `openai_compatible` reveals the 4 essential fields first;
  // the optional metadata fields stay collapsed by default.
  fireEvent.change(screen.getByTestId("model-provider"), { target: { value: "openai_compatible" } });
  expect(screen.getByTestId("model-label")).toBeInTheDocument();
  expect(screen.getByTestId("model-base-url")).toBeInTheDocument();
  expect(screen.getByTestId("model-model-id")).toBeInTheDocument();
  expect(screen.getByTestId("model-advanced-toggle")).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByTestId("model-context-window")).toBeNull();
  expect(screen.queryByTestId("model-reasoning")).toBeNull();
  expect(screen.queryByTestId("model-cost-in")).toBeNull();
  expect(screen.queryByText(/models\.dev/i)).toBeNull();

  // Expanding Advanced options reveals context/reasoning/pricing controls,
  // including 8 clickable reasoning effort pills.
  fireEvent.click(screen.getByTestId("model-advanced-toggle"));
  expect(screen.getByTestId("model-advanced-toggle")).toHaveAttribute("aria-expanded", "true");
  expect(screen.getByTestId("model-context-window")).toBeInTheDocument();
  expect(screen.getByTestId("model-reasoning")).toBeInTheDocument();
  for (const level of ["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]) {
    expect(screen.getByTestId(`model-reasoning-${level}`)).toHaveAttribute("aria-pressed", "false");
  }
  fireEvent.click(screen.getByTestId("model-reasoning-low"));
  fireEvent.click(screen.getByTestId("model-reasoning-high"));
  fireEvent.click(screen.getByTestId("model-reasoning-max"));
  expect(screen.getByTestId("model-reasoning-low")).toHaveAttribute("aria-pressed", "true");
  expect(screen.getByTestId("model-reasoning-high")).toHaveAttribute("aria-pressed", "true");
  expect(screen.getByTestId("model-reasoning-max")).toHaveAttribute("aria-pressed", "true");
  expect(screen.getByTestId("model-cost-in")).toBeInTheDocument();
  expect(screen.getByTestId("model-cost-out")).toBeInTheDocument();
  expect(screen.getByTestId("model-cost-cache-read")).toBeInTheDocument();
  expect(screen.getByTestId("model-cost-cache-write")).toBeInTheDocument();
});

it("ChatView expands catalog providers without default_model and honors custom reasoning efforts", async () => {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/models/available")) {
      return jsonResponse({
        org: [],
        personal: [
          {
            id: "conn-gemini",
            owner_type: "user",
            owner_id: TEST_USER.id,
            name: "Google Gemini",
            provider: "google_genai",
            api_key_set: true,
            api_key_masked: "aq-***",
            base_url: null,
            default_model: null,
            default_variant: null,
            allowed_models: null,
            is_default: true,
            enabled: true,
            created_at: "2026-01-01T00:00:00Z",
            updated_at: "2026-01-01T00:00:00Z",
            owner_name: "Personal",
          },
          {
            id: "conn-custom",
            owner_type: "user",
            owner_id: TEST_USER.id,
            name: "DTMaaS",
            provider: "openai_compatible",
            api_key_set: true,
            api_key_masked: "sk-***",
            base_url: "https://maas.example/v1",
            default_model: "glm-5.3-flash",
            default_variant: null,
            allowed_models: null,
            is_default: false,
            enabled: true,
            reasoning_effort_levels: ["low", "high", "max"],
            created_at: "2026-01-01T00:00:00Z",
            updated_at: "2026-01-01T00:00:00Z",
            owner_name: "Personal",
          },
        ],
      });
    }
    if (url.endsWith("/models/catalog")) {
      return jsonResponse({
        providers: [
          {
            id: "google_genai",
            label: "Google Gemini",
            default_base_url: null,
            requires_api_key: true,
            models: [
              { id: "gemini-2.5-pro", name: "Gemini 2.5 Pro", reasoning_output: true },
              { id: "gemini-2.5-flash", name: "Gemini 2.5 Flash", reasoning_output: false },
            ],
          },
        ],
      });
    }
    if (url.endsWith("/context-usage")) {
      return jsonResponse({
        used_tokens: 100,
        max_tokens: 100_000,
        percent: 0,
        auto_compact_threshold: 0.8,
      });
    }
    return null;
  });

  renderWithProviders(
    <ChatView
      teamId={TEAM_A.id}
      sessionId="s-expand"
      messages={[]}
      streaming={EMPTY_STREAM}
      approval={null}
      onSend={async () => true}
      onDecision={() => undefined}
    />,
  );

  await waitFor(() => expect(screen.getByTestId("chat-model")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("chat-model"));
  await waitFor(() => expect(screen.getByTestId("chat-model-popover")).toBeInTheDocument());
  expect(screen.getByTestId("chat-model-popover").textContent).toContain("Google Gemini");
  expect(screen.getByTestId("chat-model-popover").textContent).toContain("Gemini 2.5 Flash");

  fireEvent.click(screen.getByTestId("chat-model-option-conn-custom::glm-5.3-flash"));
  await waitFor(() => expect(screen.getByTestId("chat-variant")).toBeInTheDocument());
  const variants = Array.from(
    screen.getByTestId("chat-variant").querySelectorAll("option"),
  ).map((opt) => (opt as HTMLOptionElement).value);
  expect(variants).toEqual(["", "low", "high", "max"]);
});

it("ModelPicker supports search, 15-item initial slice expansion, and persisted favorites", async () => {
  localStorage.removeItem("ovo.favorite_models.v1");
  const manyModels = Array.from({ length: 30 }, (_, i) => ({
    id: `sf-model-${i + 1}`,
    name: `SF Model ${String(i + 1).padStart(2, "0")}`,
    reasoning_output: false,
  }));

  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/models/available")) {
      return jsonResponse({
        org: [],
        personal: [
          {
            id: "conn-sf",
            owner_type: "user",
            owner_id: TEST_USER.id,
            name: "SiliconFlow",
            provider: "siliconflow",
            api_key_set: true,
            api_key_masked: "sk-***",
            base_url: null,
            default_model: "sf-model-1",
            default_variant: null,
            allowed_models: null,
            is_default: true,
            enabled: true,
            created_at: "2026-01-01T00:00:00Z",
            updated_at: "2026-01-01T00:00:00Z",
            owner_name: "Personal",
          },
        ],
      });
    }
    if (url.endsWith("/models/catalog")) {
      return jsonResponse({
        providers: [
          {
            id: "siliconflow",
            label: "SiliconFlow",
            default_base_url: null,
            requires_api_key: true,
            models: manyModels,
          },
        ],
      });
    }
    if (url.endsWith("/context-usage")) {
      return jsonResponse({
        used_tokens: 100,
        max_tokens: 100_000,
        percent: 0,
        auto_compact_threshold: 0.8,
      });
    }
    return null;
  });

  const view = renderWithProviders(
    <ChatView
      teamId={TEAM_A.id}
      sessionId="s-picker"
      messages={[]}
      streaming={EMPTY_STREAM}
      approval={null}
      onSend={async () => true}
      onDecision={() => undefined}
    />,
  );

  await waitFor(() => expect(screen.getByTestId("chat-model")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("chat-model"));
  await waitFor(() => expect(screen.getByTestId("chat-model-popover")).toBeInTheDocument());

  // Initial slice shows 15 rows + "Show all 30 models" toggle.
  const initialOptions = screen
    .getByTestId("chat-model-popover")
    .querySelectorAll('[data-testid^="chat-model-option-conn-sf::"]');
  expect(initialOptions).toHaveLength(15);
  expect(screen.getByTestId("chat-model-more-conn-sf")).toBeInTheDocument();

  // Search finds a model past the 15-item slice.
  fireEvent.change(screen.getByTestId("chat-model-search"), { target: { value: "27" } });
  await waitFor(() =>
    expect(screen.getByTestId("chat-model-option-conn-sf::sf-model-27")).toBeInTheDocument(),
  );

  // Starring pins it to Favorites at top and persists to localStorage.
  fireEvent.click(screen.getByTestId("chat-model-fav-conn-sf::sf-model-27"));
  await waitFor(() =>
    expect(screen.getByTestId("chat-model-favorites-group")).toBeInTheDocument(),
  );
  expect(JSON.parse(localStorage.getItem("ovo.favorite_models.v1") ?? "[]")).toEqual([
    "conn-sf::sf-model-27",
  ]);

  // Clear search and expand all 30 models inside the SiliconFlow provider section
  // (the starred item also appears in Favorites at the top, totaling 31 rows overall).
  fireEvent.change(screen.getByTestId("chat-model-search"), { target: { value: "" } });
  fireEvent.click(screen.getByTestId("chat-model-more-conn-sf"));
  await waitFor(() => {
    const sfSection = screen.getByTestId("chat-model-group-conn-sf").closest("section");
    expect(
      sfSection?.querySelectorAll('[data-testid^="chat-model-option-conn-sf::"]'),
    ).toHaveLength(30);
  });

  // Remount preserves the favorite section from localStorage.
  view.unmount();
  renderWithProviders(
    <ChatView
      teamId={TEAM_A.id}
      sessionId="s-picker-2"
      messages={[]}
      streaming={EMPTY_STREAM}
      approval={null}
      onSend={async () => true}
      onDecision={() => undefined}
    />,
  );
  await waitFor(() => expect(screen.getByTestId("chat-model")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("chat-model"));
  await waitFor(() =>
    expect(screen.getByTestId("chat-model-favorites-group")).toBeInTheDocument(),
  );
});

it("Org Models: the same disclosure rule applies to the org panel", async () => {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL, TEAM_A]);
    if (url.endsWith(`/teams/${TEAM_A.id}`)) return jsonResponse(TEAM_A);
    if (url.endsWith(`/teams/${TEAM_A.id}/members`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_A.id}/invites`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_A.id}/groups`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_A.id}/model-connections`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_A.id}/channels/connections`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_A.id}/devices`)) return jsonResponse([]);
    if (url.endsWith("/workspaces")) return jsonResponse([]);
    if (url.endsWith("/models/catalog")) return jsonResponse({ providers: [] });
    return null;
  });

  renderWithProviders(<OrganizationsPage />);
  await waitFor(() => expect(screen.getByTestId("orgs-tab-models")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("orgs-tab-models"));
  await waitFor(() => expect(screen.getByTestId("orgmodel-section-toggle-chat")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("orgmodel-section-toggle-chat"));
  await waitFor(() => expect(screen.getByTestId("orgmodel-provider")).toBeInTheDocument());

  const orgHidden = [
    "orgmodel-label",
    "orgmodel-base-url",
    "orgmodel-context-window",
    "orgmodel-reasoning",
    "orgmodel-cost-in",
    "orgmodel-cost-out",
  ] as const;
  for (const testid of orgHidden) {
    expect(screen.queryByTestId(testid)).toBeNull();
  }

  fireEvent.change(screen.getByTestId("orgmodel-provider"), { target: { value: "openai_compatible" } });
  expect(screen.getByTestId("orgmodel-label")).toBeInTheDocument();
  expect(screen.getByTestId("orgmodel-base-url")).toBeInTheDocument();
  expect(screen.getByTestId("orgmodel-model-id")).toBeInTheDocument();
  expect(screen.getByTestId("orgmodel-advanced-toggle")).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByTestId("orgmodel-context-window")).toBeNull();
  fireEvent.click(screen.getByTestId("orgmodel-advanced-toggle"));
  expect(screen.getByTestId("orgmodel-context-window")).toBeInTheDocument();
});

// ---------------------------------------------------------------------------
// 8. AutomationsPage — alarm-clock summary + Ask-OvO CTA
// ---------------------------------------------------------------------------

it("the alarm-clock builder summarizes schedules and the webhook CTA routes to Chat", async () => {
  // Even when activeTeam points at an org, AutomationsPage MUST bind to TEAM_PERSONAL.
  localStorage.setItem("ovo-active-team", TEAM_A.id);
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL, TEAM_A]);
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/automations`)) {
      return jsonResponse([
        {
          id: "job-1",
          team_id: TEAM_PERSONAL.id,
          kind: "cron",
          name: "Morning brief",
          cron_expression: "0 9 * * 1-5",
          scheduled_at: "2026-01-01T09:00:00Z",
          enabled: true,
          max_failures: 3,
          attempts: 0,
          consecutive_failures: 0,
          last_error: null,
          last_run_at: null,
          last_success_at: null,
          created_at: "2026-01-01T00:00:00Z",
        },
      ]);
    }
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/webhooks`)) return jsonResponse([]);
    if (url.includes("/models/available")) {
      return jsonResponse({ personal: [], org: [], system_fallback: false });
    }
    return null;
  });

  renderWithProviders(
    <MemoryRouter initialEntries={["/automations"]}>
      <LocationProbe />
      <AutomationsPage />
    </MemoryRouter>,
  );

  // Live builder summary (Mon–Fri @ 09:00 by default).
  await waitFor(() => expect(screen.getByTestId("job-schedule-summary")).toBeInTheDocument());
  expect(screen.getByTestId("job-schedule-summary").textContent).toBe("Every Mon–Fri at 09:00");

  // Toggling Saturday updates the summary live.
  fireEvent.click(screen.getByTestId("job-day-sat"));
  expect(screen.getByTestId("job-schedule-summary").textContent).toBe(
    "Every Mon, Tue, Wed, Thu, Fri, Sat at 09:00",
  );

  // Existing job: human-readable summary + raw cron badge (async load).
  await waitFor(() => expect(screen.getByTestId("job-schedule-job-1")).toBeInTheDocument());
  expect(screen.getByTestId("job-schedule-job-1").textContent).toBe("Every Mon–Fri at 09:00");
  expect(screen.getByTestId("job-cron-badge-job-1").textContent).toBe("0 9 * * 1-5");

  // Ask-OvO CTA navigates to /chat with a prefilled prompt.
  fireEvent.click(screen.getByTestId("webhook-ask-ovo"));
  await waitFor(() =>
    expect(screen.getByTestId("loc-probe").textContent).toContain("/chat?prompt="),
  );
  expect(decodeURIComponent(screen.getByTestId("loc-probe").textContent ?? "")).toContain(
    "Help me set up an inbound webhook",
  );
});

// ---------------------------------------------------------------------------
// 9. SettingsPage — exactly one permission-mode control & one SearXNG toggle
// ---------------------------------------------------------------------------

it("SettingsPage exposes exactly ONE permission-mode control and ONE SearXNG toggle", async () => {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.endsWith("/me/model-connections")) return jsonResponse([]);
    if (url.endsWith("/models/catalog")) return jsonResponse({ providers: [] });
    if (url.endsWith("/tokens")) return jsonResponse([]);
    if (url.includes(`/teams/${TEAM_PERSONAL.id}/channels/connections`)) return jsonResponse([]);
    return null;
  });

  renderWithProviders(<SettingsPage />);
  await waitFor(() => expect(screen.getByTestId("pref-native-search")).toBeInTheDocument());

  // Exactly one SearXNG checkbox (getByTestId would throw on duplicates).
  expect(screen.getByTestId("pref-native-search")).toBeInTheDocument();
  // Exactly one permission-mode radio group: three radios, no duplicate select.
  expect(screen.getByTestId("perm-card-read_only")).toBeInTheDocument();
  expect(screen.getByTestId("perm-card-request_review")).toBeInTheDocument();
  expect(screen.getByTestId("perm-card-turbo")).toBeInTheDocument();
  expect(screen.queryByTestId("team-permission-mode")).toBeNull();
  const radios = document.querySelectorAll('input[type="radio"][name="default-permission-mode"]');
  expect(radios).toHaveLength(3);
  expect(screen.getByTestId("pref-native-search").closest("label")?.textContent).not.toContain(
    "SearXNG",
  );
});

// ---------------------------------------------------------------------------
// 10. WorkTraceCard — persisted & live collapsible reasoning / tool traces
// ---------------------------------------------------------------------------

it("MessageBubble renders persisted work_trace and ChatView renders live trace", async () => {
  const { MessageBubble } = await import("../components/MessageBubble");
  renderWithProviders(
    <MessageBubble
      message={{
        id: "m-trace",
        session_id: "s-1",
        author_id: null,
        role: "assistant",
        kind: "message",
        content: "All done.",
        tool_name: null,
        tool_call_id: null,
        detail: {
          work_trace: [
            { kind: "reasoning", text: "Need to look up docs." },
            {
              kind: "tool_call",
              id: "tc-1",
              name: "web_search",
              args: { query: "ovo" },
              result: "Search hit",
              status: "done",
            },
          ],
        },
        created_at: "2026-01-01T00:00:00Z",
      }}
    />,
  );

  const savedCard = screen.getByTestId("work-trace-saved") as HTMLDetailsElement;
  expect(savedCard).toBeInTheDocument();
  expect(savedCard.open).toBe(false);
  expect(savedCard.textContent).toContain("Need to look up docs.");
  expect(savedCard.textContent).toContain("web_search");
  expect(savedCard.textContent).toContain("Search hit");

  renderWithProviders(
    <ChatView
      messages={[]}
      streaming={{
        active: true,
        text: "",
        trace: [{ kind: "tool_call", id: "tc-2", name: "read_file", status: "running" }],
      }}
      approval={null}
      onSend={async () => true}
      onDecision={() => undefined}
    />,
  );

  expect(screen.getByTestId("work-trace-live").textContent).toContain("read_file");
});

it("ChatPage clears unread count in allConversations immediately when clicked", async () => {
  const { ChatPage } = await import("../pages/ChatPage");
  const { ChatProvider } = await import("../state/chat");
  const { TeamsProvider } = await import("../state/teams");

  installFetchMock((url, init) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.endsWith("/conversations")) {
      return jsonResponse([
        {
          id: "conv-wx-1",
          team_id: TEAM_PERSONAL.id,
          team_name: "Personal",
          is_personal: true,
          is_group: false,
          channel_kind: "wechat",
          title: "Personal WeChat",
          unread_count: 3,
          updated_at: "2026-01-01T00:00:00Z",
        },
        {
          id: "conv-web-1",
          team_id: TEAM_PERSONAL.id,
          team_name: "Personal",
          is_personal: true,
          is_group: false,
          channel_kind: null,
          title: "New session",
          unread_count: 0,
          updated_at: "2026-01-01T00:00:00Z",
        },
      ]);
    }
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/sessions`)) return jsonResponse([]);
    if (url.includes("/sessions/conv-wx-1/read") && method === "POST") {
      return new Response(null, { status: 204 });
    }
    if (url.includes("/messages")) return jsonResponse([]);
    if (url.includes("/approvals")) return jsonResponse({ session_id: "conv-wx-1", pending: false, actions: [], allowed_decisions: [] });
    if (url.includes("/pending")) return jsonResponse([]);
    if (url.includes("/devices")) return jsonResponse([]);
    if (url.endsWith("/models/available")) return jsonResponse({ org: [], personal: [] });
    if (url.endsWith("/models/catalog")) return jsonResponse({ providers: [] });
    return null;
  });

  renderWithProviders(
    <MemoryRouter initialEntries={["/chat"]}>
      <TeamsProvider>
        <ChatProvider teamId={TEAM_PERSONAL.id}>
          <Layout>
            <ChatPage />
          </Layout>
        </ChatProvider>
      </TeamsProvider>
    </MemoryRouter>,
  );

  await waitFor(() => expect(screen.getByTestId("conversation-conv-wx-1")).toBeInTheDocument());
  expect(screen.getByTestId("conversation-conv-wx-1").textContent).toContain("3");
  expect(screen.getByTestId("conversation-conv-wx-1").textContent).toContain("WX");

  fireEvent.click(screen.getByTestId("conversation-conv-wx-1"));
  await waitFor(() =>
    expect(screen.getByTestId("conversation-conv-wx-1").textContent).not.toContain("3"),
  );
});