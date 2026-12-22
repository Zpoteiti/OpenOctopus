import { fireEvent, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it } from "vitest";

import { UsageOverviewCard } from "../components/UsageOverviewCard";
import { AutomationsPage } from "../pages/AutomationsPage";
import { ObservabilityPage } from "../pages/ObservabilityPage";
import { OrganizationsPage } from "../pages/OrganizationsPage";
import {
  installFetchMock,
  jsonResponse,
  renderWithProviders,
  TEAM_A,
  TEAM_PERSONAL,
  TEST_USER,
} from "./helpers";

beforeEach(() => {
  localStorage.clear();
});

const SAMPLE_OVERVIEW = {
  scope: "me",
  org_id: null,
  range: "all",
  tz_offset_minutes: 480,
  sessions: 3,
  messages: 18,
  calls: 12,
  input_tokens: 1000,
  output_tokens: 500,
  total_tokens: 1500,
  estimated_cost_usd: 0.042,
  active_days: 2,
  peak_hour: 21,
  favorite_model: "glm-5.3-flash",
  models: [
    {
      provider: "openai_compatible",
      model_name: "glm-5.3-flash",
      calls: 12,
      input_tokens: 1000,
      output_tokens: 500,
      total_tokens: 1500,
      estimated_cost_usd: 0.042,
    },
  ],
  heatmap_start: "2026-06-24",
  heatmap_end: "2026-12-22",
  heatmap: Array.from({ length: 182 }, (_, idx) => ({
    date: `2026-07-${String((idx % 28) + 1).padStart(2, "0")}`,
    calls: idx === 180 ? 3 : 0,
    tokens: idx === 180 ? 1500 : 0,
  })),
};

it("UsageOverviewCard renders heatmap, metrics, range switch, and models tab", async () => {
  const mock = installFetchMock((url) => {
    if (url.includes("/me/usage/overview")) return jsonResponse(SAMPLE_OVERVIEW);
    return null;
  });

  renderWithProviders(<UsageOverviewCard scope="me" />);
  await waitFor(() => {
    expect(screen.getByTestId("usage-heatmap")).toBeInTheDocument();
    expect(screen.getByText("glm-5.3-flash")).toBeInTheDocument();
    expect(screen.getByText("9:00 PM")).toBeInTheDocument();
  });

  fireEvent.click(screen.getByTestId("usage-range-7d"));
  await waitFor(() => {
    expect(mock.calls.some((c) => c.url.includes("range=7d"))).toBe(true);
  });

  fireEvent.click(screen.getByTestId("usage-card-tab-models"));
  await waitFor(() => {
    expect(screen.getByTestId("usage-models-list")).toBeInTheDocument();
  });
});

it("ObservabilityPage supports org scope and peer member drilldown dialog", async () => {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL, TEAM_A]);
    if (url.includes(`/teams/${TEAM_A.id}/usage/overview`)) {
      return jsonResponse({
        ...SAMPLE_OVERVIEW,
        scope: "org",
        org_id: TEAM_A.id,
        members: [
          {
            user_id: "owner-1",
            display_name: "Alice Owner",
            email: "alice@example.com",
            role: "owner",
            calls: 4,
            total_tokens: 900,
            estimated_cost_usd: 0.02,
          },
        ],
      });
    }
    if (url.includes(`/teams/${TEAM_A.id}/usage`)) {
      return jsonResponse({
        org_id: TEAM_A.id,
        days: 30,
        total: { calls: 4, total_tokens: 900, estimated_cost_usd: 0.02 },
        recent: [],
      });
    }
    if (url.includes("/me/usage/overview")) return jsonResponse(SAMPLE_OVERVIEW);
    if (url.includes("/me/usage")) {
      return jsonResponse({
        self_funded: { calls: 0, total_tokens: 0, estimated_cost_usd: 0 },
        org_funded: { calls: 0, total_tokens: 0, estimated_cost_usd: 0 },
        trial: { calls: 0, total_tokens: 0, estimated_cost_usd: 0 },
        recent: [],
      });
    }
    return null;
  });

  renderWithProviders(<ObservabilityPage />);
  await waitFor(() => expect(screen.getByTestId(`usage-scope-org-${TEAM_A.id}`)).toBeInTheDocument());
  fireEvent.click(screen.getByTestId(`usage-scope-org-${TEAM_A.id}`));

  await waitFor(() => expect(screen.getByTestId("org-usage-member-owner-1")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("org-usage-member-owner-1"));

  await waitFor(() => expect(screen.getByTestId("org-member-usage-dialog")).toBeInTheDocument());
});

it("OrganizationsPage uses modal buttons for Join/Create and renders device/workspace ACL checkboxes", async () => {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL, TEAM_A]);
    if (url.endsWith(`/teams/${TEAM_A.id}`)) return jsonResponse(TEAM_A);
    if (url.endsWith(`/teams/${TEAM_A.id}/members`)) {
      return jsonResponse([
        { user_id: TEST_USER.id, email: TEST_USER.email, display_name: TEST_USER.display_name, role: "owner" },
      ]);
    }
    if (url.endsWith(`/teams/${TEAM_A.id}/invites`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_A.id}/model-connections`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_A.id}/channels/connections`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_A.id}/devices`)) {
      return jsonResponse([{ id: "dev-1", name: "gpu-box", platform: "linux", online: true }]);
    }
    if (url.endsWith("/workspaces")) {
      return jsonResponse([{ id: "ws-1", name: "org-docs", org_id: TEAM_A.id, category: "org" }]);
    }
    if (url.endsWith(`/teams/${TEAM_A.id}/groups`)) {
      return jsonResponse([
        {
          id: "grp-1",
          team_id: TEAM_A.id,
          name: "Ops",
          allowed_model_connection_ids: null,
          device_access: "viewer",
          allowed_device_ids: ["dev-1"],
          workspace_access: "editor",
          allowed_workspace_ids: ["ws-1"],
          member_user_ids: [],
        },
      ]);
    }
    if (url.includes("/usage/overview")) return jsonResponse(SAMPLE_OVERVIEW);
    return null;
  });

  renderWithProviders(<OrganizationsPage />);
  await waitFor(() => expect(screen.getByTestId("org-open-join")).toBeInTheDocument());
  expect(screen.queryByTestId("org-join-code")).not.toBeInTheDocument();

  fireEvent.click(screen.getByTestId("org-open-create"));
  await waitFor(() => expect(screen.getByTestId("org-create-dialog")).toBeInTheDocument());
  expect(screen.getByTestId("org-new-name")).toBeInTheDocument();

  expect(screen.getByTestId("org-group-device-item-grp-1-dev-1")).toBeChecked();
  expect(screen.getByTestId("org-group-workspace-item-grp-1-ws-1")).toBeChecked();

  fireEvent.click(screen.getByTestId(`member-usage-${TEST_USER.id}`));
  await waitFor(() => expect(screen.getByTestId("orgs-member-usage-dialog")).toBeInTheDocument());
});

it("AutomationsPage binds strictly to personal space and supports per-job model selection", async () => {
  localStorage.setItem("ovo-active-team", TEAM_A.id);
  const mock = installFetchMock((url, init) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL, TEAM_A]);
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/automations`) && (!init?.method || init.method === "GET")) {
      return jsonResponse([]);
    }
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/automations`) && init?.method === "POST") {
      return jsonResponse({ id: "job-new", team_id: TEAM_PERSONAL.id, kind: "dream", name: "Nightly", cron_expression: "0 3 * * *", scheduled_at: "2026-12-23T03:00:00Z", enabled: true, max_failures: 5, attempts: 0, consecutive_failures: 0, last_error: null, last_run_at: null, last_success_at: null, created_at: "2026-12-22T00:00:00Z" }, 201);
    }
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/webhooks`)) return jsonResponse([]);
    if (url.includes("/models/available")) {
      return jsonResponse({
        personal: [{ id: "conn-p", name: "My Key", provider: "openai", default_model: "gpt-4o-mini" }],
        org: [{ id: "conn-o", name: "Org Pool", owner_name: "Acme", provider: "openai", default_model: "gpt-4o" }],
      });
    }
    if (url.includes("/models/catalog")) {
      return jsonResponse({ providers: [] });
    }
    return null;
  });

  renderWithProviders(
    <MemoryRouter initialEntries={["/automations"]}>
      <AutomationsPage />
    </MemoryRouter>,
  );

  await waitFor(() => {
    expect(mock.calls.some((c) => c.url.includes(`/teams/${TEAM_PERSONAL.id}/automations`))).toBe(true);
    expect(mock.calls.some((c) => c.url.includes("/models/available"))).toBe(true);
  });
  expect(mock.calls.some((c) => c.url.includes(`/teams/${TEAM_A.id}/automations`))).toBe(false);

  // Open the reusable 3-level ModelPicker popover and verify Owner -> Provider -> Model + default row.
  fireEvent.click(screen.getByTestId("job-model"));
  await waitFor(() => expect(screen.getByTestId("job-model-popover")).toBeInTheDocument());
  expect(screen.getByTestId("job-model-option-default")).toBeInTheDocument();
  expect(screen.getByTestId("chat-model-owner-personal")).toBeInTheDocument();
  expect(screen.getByTestId("chat-model-owner-org::Acme")).toBeInTheDocument();
  expect(screen.getByTestId("job-model-popover").textContent).toContain("gpt-4o-mini");
  expect(screen.getByTestId("job-model-popover").textContent).toContain("gpt-4o");

  fireEvent.click(screen.getByTestId("chat-model-option-conn-o::gpt-4o"));
  await waitFor(() => expect(screen.getByTestId("job-model").textContent).toContain("gpt-4o"));
});

it("AutomationsPage renders built-in Daily Dream and Heartbeat cards and pure Cron form", async () => {
  let dreamJob = {
    id: "job-dream-1",
    team_id: TEAM_PERSONAL.id,
    kind: "dream",
    name: "Daily Dream",
    cron_expression: "0 3 * * *",
    scheduled_at: "2026-12-23T03:00:00Z",
    enabled: true,
    max_failures: 5,
    attempts: 1,
    consecutive_failures: 0,
    last_error: null,
    last_run_at: null,
    last_success_at: null,
    created_at: "2026-12-22T00:00:00Z",
    model_connection_id: null,
    model_name: null,
    model_variant: null,
    permission_mode: null,
  };
  let heartbeatJob = {
    id: "job-hb-1",
    team_id: TEAM_PERSONAL.id,
    kind: "heartbeat",
    name: "Integration Check-in",
    prompt: "Check devices",
    cron_expression: "0 */2 * * *",
    scheduled_at: "2026-12-23T02:00:00Z",
    enabled: true,
    max_failures: 5,
    attempts: 0,
    consecutive_failures: 0,
    last_error: null,
    last_run_at: null,
    last_success_at: null,
    created_at: "2026-12-22T00:00:00Z",
    model_connection_id: null,
    model_name: null,
    model_variant: null,
    permission_mode: null,
  };
  let postedBody: Record<string, unknown> | null = null;
  let patchedDreamBody: Record<string, unknown> | null = null;
  const hbPatches: Array<Record<string, unknown>> = [];
  installFetchMock((url, init) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/automations`) && method === "GET") {
      return jsonResponse([dreamJob, heartbeatJob]);
    }
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/automations/${dreamJob.id}`) && method === "PATCH") {
      patchedDreamBody = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      dreamJob = { ...dreamJob, ...patchedDreamBody };
      return jsonResponse(dreamJob);
    }
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/automations/${heartbeatJob.id}`) && method === "PATCH") {
      const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      hbPatches.push(body);
      heartbeatJob = { ...heartbeatJob, ...body };
      return jsonResponse(heartbeatJob);
    }
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/automations`) && method === "POST") {
      postedBody = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      return jsonResponse({ ...dreamJob, id: "job-cron-new", kind: "cron", ...postedBody }, 201);
    }
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/webhooks`)) return jsonResponse([]);
    if (url.includes("/models/available")) return jsonResponse({ personal: [], org: [] });
    if (url.includes("/models/catalog")) return jsonResponse({ providers: [] });
    return null;
  });

  renderWithProviders(
    <MemoryRouter initialEntries={["/automations"]}>
      <AutomationsPage />
    </MemoryRouter>,
  );

  // Built-in Dream card is rendered once, with NO duplicate generic row, NO prompt, NO permission mode, NO delete.
  await waitFor(() => expect(screen.getByTestId("dream-card")).toBeInTheDocument());
  expect(screen.queryByTestId(`job-${dreamJob.id}`)).not.toBeInTheDocument();
  const dreamCard = screen.getByTestId("dream-card");
  expect(dreamCard.textContent).not.toContain("Permission mode");
  expect(dreamCard.textContent).not.toContain("Delete");
  expect(screen.getByTestId("dream-model")).toBeInTheDocument();
  expect(screen.getByTestId("dream-variant")).toBeInTheDocument();
  expect(screen.getByTestId("dream-toggle")).toBeInTheDocument();
  expect(screen.getByTestId("dream-schedule-summary").textContent).toBe("Every day at 03:00");

  // Update Dream time and save schedule -> PATCH cron_expression "30 4 * * *".
  fireEvent.change(screen.getByTestId("dream-time"), { target: { value: "04:30" } });
  expect(screen.getByTestId("dream-schedule-summary").textContent).toBe("Every day at 04:30");
  fireEvent.click(screen.getByTestId("dream-save-schedule"));
  await waitFor(() => expect(patchedDreamBody).toEqual({ cron_expression: "30 4 * * *" }));

  // Built-in Heartbeat card renders once, with 5 frequency pills, large textarea, NO name input, NO delete, NO raw cron.
  const hbCard = screen.getByTestId("heartbeat-card");
  expect(screen.queryByTestId(`job-${heartbeatJob.id}`)).not.toBeInTheDocument();
  expect(hbCard.textContent).not.toContain("Delete");
  expect(hbCard.querySelector("input[type='text']")).toBeNull();
  for (const id of ["off", "30m", "1h", "2h", "6h"]) {
    expect(screen.getByTestId(`heartbeat-freq-${id}`)).toBeInTheDocument();
  }
  expect(screen.getByTestId("heartbeat-model")).toBeInTheDocument();
  expect(screen.getByTestId("heartbeat-variant")).toBeInTheDocument();
  expect(screen.getByTestId("heartbeat-permission-mode")).toBeInTheDocument();

  // Switch frequency to 6h then off.
  fireEvent.click(screen.getByTestId("heartbeat-freq-6h"));
  await waitFor(() =>
    expect(hbPatches).toContainEqual({ enabled: true, cron_expression: "0 */6 * * *" }),
  );
  fireEvent.click(screen.getByTestId("heartbeat-freq-off"));
  await waitFor(() => expect(hbPatches).toContainEqual({ enabled: false }));

  // Edit heartbeat instructions textarea and save.
  const hbPrompt = screen.getByTestId("heartbeat-prompt") as HTMLTextAreaElement;
  expect(hbPrompt.tagName).toBe("TEXTAREA");
  fireEvent.change(hbPrompt, { target: { value: "Check stars and keep repo moving." } });
  fireEvent.click(screen.getByTestId("heartbeat-save-prompt"));
  await waitFor(() =>
    expect(hbPatches).toContainEqual({ prompt: "Check stars and keep repo moving." }),
  );

  // Creation form has NO job-kind selector and creates pure cron jobs cleanly.
  expect(screen.queryByTestId("job-kind")).not.toBeInTheDocument();
  expect(screen.getByTestId("job-cron").closest("details")?.open).toBe(false);
  fireEvent.change(screen.getByTestId("job-name"), { target: { value: "Morning Digest" } });
  fireEvent.change(screen.getByTestId("job-prompt"), { target: { value: "Summarize news" } });
  fireEvent.click(screen.getByTestId("job-create"));
  await waitFor(() =>
    expect(postedBody).toMatchObject({
      kind: "cron",
      name: "Morning Digest",
      prompt: "Summarize news",
    }),
  );
});
