/**
 * Single-sidebar + Automations Hub Option B + Editorial Typography coverage.
 *
 * - Brand header navigates to OvO main chat and marks it read.
 * - Daily / Platform & Connections groups hold the expected nav items, with
 *   no standalone Chat row.
 * - Side quests and Channel messages are collapsible and default collapsed.
 * - The green unread dot appears on Automations when unread count > 0.
 * - Zero-jump geometry: h-14 brand header, h-7 group slots, h-9 px-3 rows.
 * - AutomationsPage exposes permission_mode selectors and expandable run
 *   history with markdown final_text + NO_ACTION badges.
 * - Option A editorial typography is bundled locally (zero Google Fonts CDN).
 */

import { existsSync, readFileSync } from "node:fs";
import { resolve } from "node:path";

import { fireEvent, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { beforeEach, expect, it } from "vitest";

import { Layout } from "../components/Layout";
import { AutomationsPage } from "../pages/AutomationsPage";
import { ChatProvider, useChat } from "../state/chat";
import {
  installFetchMock,
  jsonResponse,
  makeSse,
  renderWithProviders,
  TEAM_A,
  TEAM_PERSONAL,
  TEST_USER,
} from "./helpers";

beforeEach(() => {
  localStorage.clear();
});

const MAIN_CONVERSATION = {
  id: "main-ovo",
  team_id: TEAM_PERSONAL.id,
  team_name: "Personal Space",
  is_personal: true,
  is_group: false,
  channel_kind: null,
  kind: "main",
  title: "OvO",
  created_by: TEST_USER.id,
  created_at: "2026-12-22T00:00:00Z",
  updated_at: "2026-12-22T00:00:00Z",
  unread_count: 1,
};

const SIDE_QUEST = {
  ...MAIN_CONVERSATION,
  id: "sq-1",
  kind: "side_quest",
  title: "Quick weather check",
  unread_count: 0,
  updated_at: "2026-12-22T01:00:00Z",
};

const CHANNEL_CONVERSATION = {
  ...MAIN_CONVERSATION,
  id: "ch-wx",
  kind: "channel",
  channel_kind: "wechat",
  channel_name: "My WeChat",
  title: "o9cq805",
  unread_count: 0,
  updated_at: "2026-12-22T02:00:00Z",
};

function LocationProbe() {
  const location = useLocation();
  return <span data-testid="loc-probe">{location.pathname}</span>;
}

function ActiveSessionProbe() {
  const chat = useChat();
  return <span data-testid="active-session">{chat.activeSessionId ?? "none"}</span>;
}

it("unified sidebar: brand -> OvO, groups, default-collapsed sections, unread dot, zero-jump geometry", async () => {
  const mock = installFetchMock((url, init) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL, TEAM_A]);
    if (url.endsWith("/auth/oauth/providers")) {
      return jsonResponse({ providers: [], email_enabled: false });
    }
    if (url.endsWith("/conversations")) {
      return jsonResponse([MAIN_CONVERSATION, SIDE_QUEST, CHANNEL_CONVERSATION]);
    }
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/automations/unread-count`)) {
      return jsonResponse({ count: 2 });
    }
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/sessions`)) {
      return jsonResponse([MAIN_CONVERSATION]);
    }
    if (url.endsWith("/me/devices")) return jsonResponse([]);
    if (url.includes("/devices")) return jsonResponse([]);
    if (url.endsWith("/models/available")) return jsonResponse({ personal: [], org: [] });
    if (url.includes("/models/catalog")) return jsonResponse({ providers: [] });
    if (url.includes("/events")) return makeSse().response;
    if (url.includes("/messages")) return jsonResponse([]);
    if (url.includes("/pending")) return jsonResponse([]);
    if (url.includes("/read") && method === "POST") return new Response(null, { status: 204 });
    if (url.includes("/approvals")) {
      return jsonResponse({
        session_id: MAIN_CONVERSATION.id,
        pending: false,
        actions: [],
        allowed_decisions: [],
      });
    }
    return null;
  });

  renderWithProviders(
    <MemoryRouter initialEntries={["/devices"]}>
      <ChatProvider teamId={TEAM_PERSONAL.id}>
        <Layout>
          <LocationProbe />
          <ActiveSessionProbe />
        </Layout>
      </ChatProvider>
    </MemoryRouter>,
  );

  await waitFor(() =>
    expect(screen.getByTestId("automations-unread-dot")).toBeInTheDocument(),
  );

  // Groups and nav order — no standalone Chat row.
  expect(screen.getByText("Daily")).toBeInTheDocument();
  expect(screen.getByText("Platform & Connections")).toBeInTheDocument();
  const navLinks = Array.from(document.querySelectorAll("aside nav a"));
  expect(navLinks.map((link) => link.getAttribute("href"))).toEqual([
    "/devices",
    "/workspace",
    "/memory",
    "/automations",
    "/mcp",
    "/organizations",
    "/observability",
  ]);

  // Unread dot on the Automations icon.
  const dot = screen.getByTestId("automations-unread-dot");
  expect(dot.className).toContain("absolute");
  expect(dot.className).toContain("-right-1");
  expect(dot.className).toContain("-top-1");
  expect(dot.className).toContain("h-2");
  expect(dot.className).toContain("w-2");
  expect(dot.className).toContain("rounded-full");

  // Collapsible sections default collapsed with unread/count badges.
  const sideQuests = screen.getByTestId("side-quests-drawer") as HTMLDetailsElement;
  const channels = screen.getByTestId("channel-messages-drawer") as HTMLDetailsElement;
  expect(sideQuests.open).toBe(false);
  expect(channels.open).toBe(false);
  expect(screen.getByTestId("side-quests-summary").textContent).toContain("(1)");
  expect(screen.getByTestId("channel-messages-summary").textContent).toContain("(1)");

  // Zero-jump geometry in expanded state.
  const brandHeader = screen.getByTestId("conversation-main");
  expect(brandHeader.className).toContain("h-16");
  expect(brandHeader.className).toContain("px-2");
  expect(brandHeader.className).toContain("py-2");
  const brandBtn = screen.getByTestId("brand-home");
  expect(brandBtn.className).toContain("h-12");
  expect(brandBtn.className).toContain("px-1.5");
  const brandMark = brandBtn.querySelector("img");
  expect(brandMark?.className).toContain("h-7");
  expect(brandMark?.className).toContain("w-7");
  const headers = Array.from(
    document.querySelectorAll('[data-testid="sidebar-group-header"]'),
  );
  expect(headers).toHaveLength(2);
  for (const header of headers) expect(header.className).toContain("h-7");
  for (const link of navLinks) {
    expect(link.className).toContain("h-9");
    expect(link.className).toContain("px-3");
    const iconBox = link.querySelector("span");
    expect(iconBox?.className).toContain("h-4");
    expect(iconBox?.className).toContain("w-4");
  }
  const collapseToggle = screen.getByTestId("sidebar-collapse-toggle");
  expect(collapseToggle.getAttribute("aria-expanded")).toBe("true");
  expect(collapseToggle.className).toContain("hidden");
  expect(collapseToggle.className).toContain("md:inline-flex");
  const pageTitle = screen.getByTestId("page-title");
  expect(
    Boolean(
      collapseToggle.compareDocumentPosition(pageTitle) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ),
  ).toBe(true);

  // Brand button navigates to /chat and selects + marks read the OvO main thread.
  fireEvent.click(screen.getByTestId("brand-home"));
  await waitFor(() => expect(screen.getByTestId("loc-probe").textContent).toBe("/chat"));
  await waitFor(() =>
    expect(screen.getByTestId("active-session").textContent).toBe(MAIN_CONVERSATION.id),
  );
  await waitFor(() =>
    expect(
      mock.calls.some(
        (call) =>
          call.method === "POST" &&
          call.url.endsWith(`/teams/${TEAM_PERSONAL.id}/sessions/${MAIN_CONVERSATION.id}/read`),
      ),
    ).toBe(true),
  );

  // Collapsed state keeps identical slot classes (zero layout jump).
  fireEvent.click(collapseToggle);
  await waitFor(() => expect(screen.queryByText("Daily")).toBeNull());
  expect(screen.getByTestId("sidebar").className).toContain("w-14");
  expect(screen.getByTestId("conversation-main").className).toContain("h-16");
  const collapsedHeaders = Array.from(
    document.querySelectorAll('[data-testid="sidebar-group-header"]'),
  );
  expect(collapsedHeaders).toHaveLength(2);
  for (const header of collapsedHeaders) {
    expect(header.className).toContain("h-7");
    expect(header.querySelector("hr")).not.toBeNull();
  }
  for (const link of Array.from(document.querySelectorAll("aside nav a"))) {
    expect(link.className).toContain("h-9");
    expect(link.className).toContain("px-3");
  }
  expect(screen.queryByTestId("side-quests-drawer")).toBeNull();
  expect(screen.queryByTestId("channel-messages-drawer")).toBeNull();
});

it("clicking brand-home while OvO is active (or returning from /automations) preserves loaded messages", async () => {
  function MessagesProbe() {
    const chat = useChat();
    return (
      <div data-testid="msgs-probe">
        {chat.messages.map((m) => m.content).join("|")}
      </div>
    );
  }

  installFetchMock((url, init) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.endsWith("/auth/oauth/providers")) {
      return jsonResponse({ providers: [], email_enabled: false });
    }
    if (url.endsWith("/conversations")) return jsonResponse([MAIN_CONVERSATION]);
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/automations/unread-count`)) {
      return jsonResponse({ count: 0 });
    }
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/sessions`)) {
      return jsonResponse([MAIN_CONVERSATION]);
    }
    if (url.includes("/messages")) {
      return jsonResponse([
        {
          id: "m-1",
          session_id: MAIN_CONVERSATION.id,
          team_id: TEAM_PERSONAL.id,
          role: "user",
          kind: "message",
          content: "Keep my history",
          created_at: "2026-12-22T00:00:00Z",
        },
        {
          id: "m-2",
          session_id: MAIN_CONVERSATION.id,
          team_id: TEAM_PERSONAL.id,
          role: "assistant",
          kind: "message",
          content: "History preserved!",
          created_at: "2026-12-22T00:00:01Z",
        },
      ]);
    }
    if (url.endsWith("/me/devices")) return jsonResponse([]);
    if (url.includes("/devices")) return jsonResponse([]);
    if (url.includes("/events")) return makeSse().response;
    if (url.includes("/pending")) return jsonResponse([]);
    if (url.includes("/read") && method === "POST") return new Response(null, { status: 204 });
    if (url.includes("/approvals")) {
      return jsonResponse({
        session_id: MAIN_CONVERSATION.id,
        pending: false,
        actions: [],
        allowed_decisions: [],
      });
    }
    return null;
  });

  renderWithProviders(
    <MemoryRouter initialEntries={["/chat"]}>
      <ChatProvider teamId={TEAM_PERSONAL.id}>
        <Layout>
          <LocationProbe />
          <ActiveSessionProbe />
          <MessagesProbe />
        </Layout>
      </ChatProvider>
    </MemoryRouter>,
  );

  await waitFor(() =>
    expect(screen.getByTestId("msgs-probe").textContent).toBe("Keep my history|History preserved!"),
  );

  // Clicking the octopus brand button while already on OvO must NOT wipe messages.
  fireEvent.click(screen.getByTestId("brand-home"));
  await waitFor(() => expect(screen.getByTestId("loc-probe").textContent).toBe("/chat"));
  expect(screen.getByTestId("msgs-probe").textContent).toBe("Keep my history|History preserved!");

  // Navigating away to /automations and back via brand-home must also preserve messages.
  fireEvent.click(document.querySelector('aside nav a[href="/automations"]')!);
  await waitFor(() => expect(screen.getByTestId("loc-probe").textContent).toBe("/automations"));
  fireEvent.click(screen.getByTestId("brand-home"));
  await waitFor(() => expect(screen.getByTestId("loc-probe").textContent).toBe("/chat"));
  expect(screen.getByTestId("msgs-probe").textContent).toBe("Keep my history|History preserved!");
});

it("AutomationsPage exposes permission_mode selectors and expandable run history", async () => {
  let jobPermission: string | null = "read_only";
  const mock = installFetchMock((url, init) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.endsWith("/auth/oauth/providers")) {
      return jsonResponse({ providers: [], email_enabled: false });
    }
    const job = {
      id: "job-1",
      team_id: TEAM_PERSONAL.id,
      kind: "cron",
      name: "Daily digest",
      prompt: "Summarize yesterday",
      cron_expression: "0 9 * * *",
      scheduled_at: "2026-12-23T09:00:00Z",
      enabled: true,
      max_failures: 5,
      attempts: 2,
      consecutive_failures: 0,
      last_error: null,
      last_run_at: "2026-12-22T09:00:00Z",
      last_success_at: "2026-12-22T09:00:00Z",
      created_at: "2026-12-20T00:00:00Z",
      model_connection_id: null,
      model_name: null,
      model_variant: null,
      permission_mode: jobPermission,
    };
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/automations`) && method === "GET") {
      return jsonResponse([job]);
    }
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/automations/job-1`) && method === "PATCH") {
      const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      if (body.permission_mode !== undefined) {
        jobPermission = (body.permission_mode as string | null) ?? null;
      }
      return jsonResponse({ ...job, permission_mode: jobPermission });
    }
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/automations/unread-count`)) {
      return jsonResponse({ count: 1 });
    }
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/automations/mark-read`) && method === "POST") {
      return jsonResponse({ count: 0 });
    }
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/automations/job-1/runs`)) {
      return jsonResponse([
        {
          id: "run-old",
          job_id: "job-1",
          team_id: TEAM_PERSONAL.id,
          kind: "cron",
          status: "succeeded",
          attempt: 1,
          error: null,
          queued_at: "2026-12-21T09:00:00Z",
          started_at: "2026-12-21T09:00:00Z",
          finished_at: "2026-12-21T09:00:05Z",
          detail: {
            thread_id: "thr-old",
            session_id: "sess-old",
            final_text: "NO_ACTION",
            work_trace: [],
            timeline: [],
            interrupted: false,
            pending_actions: [],
            allowed_decisions: [],
            no_action: true,
            read_at: "2026-12-21T10:00:00Z",
          },
        },
        {
          id: "run-new",
          job_id: "job-1",
          team_id: TEAM_PERSONAL.id,
          kind: "cron",
          status: "succeeded",
          attempt: 2,
          error: null,
          queued_at: "2026-12-22T09:00:00Z",
          started_at: "2026-12-22T09:00:00Z",
          finished_at: "2026-12-22T09:00:07Z",
          detail: {
            thread_id: "thr-new",
            session_id: "sess-new",
            final_text: "## Weekly report\n\nAll systems nominal.",
            work_trace: [],
            timeline: [],
            interrupted: false,
            pending_actions: [],
            allowed_decisions: [],
            no_action: false,
            read_at: null,
          },
        },
      ]);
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

  await waitFor(() => expect(screen.getByTestId("job-job-1")).toBeInTheDocument());

  // Create selector: Account default + the 3 explicit modes, plus turbo hint.
  const createMode = screen.getByTestId("job-permission-mode") as HTMLSelectElement;
  expect(Array.from(createMode.options).map((option) => option.value)).toEqual([
    "",
    "read_only",
    "request_review",
    "turbo",
  ]);
  fireEvent.change(createMode, { target: { value: "turbo" } });
  await waitFor(() =>
    expect(screen.getByTestId("job-permission-turbo-hint")).toBeInTheDocument(),
  );

  // Per-job selector reflects the job value and PATCHes updates.
  const rowMode = screen.getByTestId("job-permission-mode-job-1") as HTMLSelectElement;
  expect(rowMode.value).toBe("read_only");
  fireEvent.change(rowMode, { target: { value: "request_review" } });
  await waitFor(() =>
    expect(
      mock.calls.some(
        (call) =>
          call.method === "PATCH" &&
          call.url.endsWith(`/teams/${TEAM_PERSONAL.id}/automations/job-1`),
      ),
    ).toBe(true),
  );

  // Expand runs: newest first, NO_ACTION badge, markdown final_text.
  fireEvent.click(screen.getByTestId("job-runs-job-1"));
  await waitFor(() => expect(screen.getByTestId("run-run-new")).toBeInTheDocument());
  const runNew = screen.getByTestId("run-run-new");
  const runOld = screen.getByTestId("run-run-old");
  expect(
    Boolean(runNew.compareDocumentPosition(runOld) & Node.DOCUMENT_POSITION_FOLLOWING),
  ).toBe(true);
  expect(screen.getByTestId("run-no-action-run-old").textContent).toContain("NO_ACTION");
  const finalText = screen.getByTestId("run-final-text-run-new");
  expect(finalText.textContent).toContain("All systems nominal.");
  expect(finalText.querySelector("h2")).not.toBeNull();
  expect(finalText.className).toContain("ovo-md");
  await waitFor(() =>
    expect(
      mock.calls.some(
        (call) =>
          call.method === "POST" &&
          call.url.endsWith(`/teams/${TEAM_PERSONAL.id}/automations/mark-read`),
      ),
    ).toBe(true),
  );
});

it("Option A editorial typography is self-hosted and applied to assistant prose", () => {
  const webRoot = existsSync(resolve(process.cwd(), "src/index.css"))
    ? process.cwd()
    : resolve(process.cwd(), "apps/web");
  const indexCss = readFileSync(resolve(webRoot, "src/index.css"), "utf8");
  const mainSource = readFileSync(resolve(webRoot, "src/main.tsx"), "utf8");
  expect(mainSource).toContain('import "@fontsource-variable/source-serif-4";');
  expect(mainSource).toContain('import "@fontsource-variable/dm-sans";');
  expect(mainSource).toContain('import "@fontsource-variable/jetbrains-mono";');
  expect(mainSource).toContain('import "@fontsource-variable/noto-serif-sc";');
  expect(mainSource.indexOf("@fontsource-variable/")).toBeLessThan(
    mainSource.indexOf('import "./index.css"'),
  );
  expect(indexCss).toContain('--font-sans: "DM Sans Variable"');
  expect(indexCss).toContain('--font-serif: "Source Serif 4 Variable"');
  expect(indexCss).toContain('--font-mono: "JetBrains Mono Variable"');
  expect(indexCss).toContain("font-family: var(--font-serif)");
  expect(indexCss).toContain("font-weight: 430");
  expect(indexCss).not.toContain("fonts.googleapis.com");
  expect(indexCss).not.toContain("fonts.gstatic.com");
});
