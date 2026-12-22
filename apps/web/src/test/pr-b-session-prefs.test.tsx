import { fireEvent, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";

import { ChatView } from "../components/ChatView";
import { ChatPage } from "../pages/ChatPage";
import { ChatProvider } from "../state/chat";
import {
  installFetchMock,
  jsonResponse,
  renderWithProviders,
  TEAM_PERSONAL,
  TEST_USER,
} from "./helpers";

beforeEach(() => {
  localStorage.clear();
});

const CONN_A = {
  id: "conn-1",
  owner_type: "user",
  owner_id: TEST_USER.id,
  name: "OpenAI",
  provider: "openai",
  base_url: null,
  default_model: "gpt-4o-mini",
  allowed_models: ["gpt-4o-mini", "gpt-4o"],
  has_api_key: true,
  enabled: true,
  is_default: true,
};

const USER_WITH_LAST = {
  ...TEST_USER,
  default_permission_mode: "read_only" as const,
  last_model_connection_id: "conn-1",
  last_model_name: "gpt-4o",
  last_model_variant: "high",
  favorite_models: [] as string[],
};

it("ChatView restores per-session model & permission, falls back to last_model_* on new sessions, and syncs favorites", async () => {
  const prefCalls: unknown[] = [];

  installFetchMock((url, init) => {
    if (url.endsWith("/auth/me") && (!init?.method || init.method === "GET")) {
      return jsonResponse(USER_WITH_LAST);
    }
    if (url.endsWith("/auth/me/preferences") && init?.method === "PATCH") {
      prefCalls.push(JSON.parse(String(init.body ?? "{}")));
      return jsonResponse({
        ...USER_WITH_LAST,
        favorite_models: ["conn-1::gpt-4o-mini"],
      });
    }
    if (url.endsWith("/models/available")) {
      return jsonResponse({ personal: [CONN_A], org: [], system_fallback: false });
    }
    if (url.includes("/models/catalog")) {
      return jsonResponse({ providers: [] });
    }
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/sessions/s1`)) {
      return jsonResponse({
        id: "s1",
        team_id: TEAM_PERSONAL.id,
        title: "Session 1",
        created_by: TEST_USER.id,
        created_at: "2026-12-22T00:00:00Z",
        updated_at: "2026-12-22T00:00:00Z",
        unread_count: 0,
        last_read_at: null,
        permission_mode: "turbo",
        session_permission_mode: "turbo",
        model_connection_id: "conn-1",
        model_name: "gpt-4o-mini",
        model_variant: "medium",
      });
    }
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/sessions/s2`)) {
      return jsonResponse({
        id: "s2",
        team_id: TEAM_PERSONAL.id,
        title: "Session 2",
        created_by: TEST_USER.id,
        created_at: "2026-12-22T00:00:00Z",
        updated_at: "2026-12-22T00:00:00Z",
        unread_count: 0,
        last_read_at: null,
        permission_mode: "read_only",
        session_permission_mode: null,
        model_connection_id: null,
        model_name: null,
        model_variant: null,
      });
    }
    return null;
  });

  const onSend = vi.fn().mockResolvedValue(true);
  const { rerenderWith } = renderWithProviders(
    <ChatView
      teamId={TEAM_PERSONAL.id}
      sessionId="s1"
      isPersonalTeam
      messages={[]}
      streaming={{ active: false, text: "" }}
      approval={null}
      onSend={onSend}
      onDecision={vi.fn()}
    />,
  );

  // s1 hydrates gpt-4o-mini + turbo.
  await waitFor(() => {
    expect(screen.getByTestId("chat-model").textContent).toContain("gpt-4o-mini");
    expect(screen.getByTestId("chat-permission-mode")).toHaveValue("turbo");
  });

  // Toggle favorite star -> PATCH /auth/me/preferences.
  fireEvent.click(screen.getByTestId("chat-model"));
  fireEvent.click(screen.getByTestId("chat-model-fav-conn-1::gpt-4o-mini"));
  await waitFor(() => {
    expect(prefCalls).toEqual([{ favorite_models: ["conn-1::gpt-4o-mini"] }]);
  });

  // Switching to new session s2 resets permission to default read_only and picks last_model_name (gpt-4o).
  rerenderWith(
    <ChatView
      teamId={TEAM_PERSONAL.id}
      sessionId="s2"
      isPersonalTeam
      messages={[]}
      streaming={{ active: false, text: "" }}
      approval={null}
      onSend={onSend}
      onDecision={vi.fn()}
    />,
  );

  await waitFor(() => {
    expect(screen.getByTestId("chat-model").textContent).toContain("gpt-4o");
    expect(screen.getByTestId("chat-permission-mode")).toHaveValue("read_only");
  });
});

it("ChatPage supports inline rename, single delete, and manage-mode batch delete", async () => {
  const calls: Array<{ method: string; url: string; body?: unknown }> = [];
  let sessions = [
    {
      id: "sess-1",
      team_id: TEAM_PERSONAL.id,
      title: "Alpha",
      created_by: TEST_USER.id,
      created_at: "2026-12-22T00:00:00Z",
      updated_at: "2026-12-22T00:00:00Z",
      unread_count: 0,
      last_read_at: null,
    },
    {
      id: "sess-2",
      team_id: TEAM_PERSONAL.id,
      title: "Beta",
      created_by: TEST_USER.id,
      created_at: "2026-12-22T00:00:00Z",
      updated_at: "2026-12-22T00:00:00Z",
      unread_count: 0,
      last_read_at: null,
    },
    {
      id: "sess-3",
      team_id: TEAM_PERSONAL.id,
      title: "Gamma",
      created_by: TEST_USER.id,
      created_at: "2026-12-22T00:00:00Z",
      updated_at: "2026-12-22T00:00:00Z",
      unread_count: 0,
      last_read_at: null,
    },
  ];

  installFetchMock((url, init) => {
    const method = init?.method ?? "GET";
    if (url.endsWith("/auth/me")) return jsonResponse(USER_WITH_LAST);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.endsWith("/me/conversations")) return jsonResponse([]);
    if (url.endsWith("/me/devices")) return jsonResponse([]);
    if (url.endsWith("/models/available")) {
      return jsonResponse({ personal: [], org: [], system_fallback: false });
    }
    if (url.includes("/models/catalog")) return jsonResponse({ providers: [] });
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/sessions`) && method === "GET") {
      return jsonResponse(sessions);
    }
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/sessions/batch-delete`) && method === "POST") {
      const body = JSON.parse(String(init?.body ?? "{}")) as { session_ids: string[] };
      calls.push({ method, url, body });
      sessions = sessions.filter((s) => !body.session_ids.includes(s.id));
      return jsonResponse({ deleted_ids: body.session_ids });
    }
    const patchMatch = url.match(/\/sessions\/([^/]+)$/);
    if (patchMatch && method === "PATCH") {
      const body = JSON.parse(String(init?.body ?? "{}")) as { title: string };
      calls.push({ method, url, body });
      sessions = sessions.map((s) => (s.id === patchMatch[1] ? { ...s, title: body.title } : s));
      return jsonResponse(sessions.find((s) => s.id === patchMatch[1]));
    }
    if (patchMatch && method === "DELETE") {
      calls.push({ method, url });
      sessions = sessions.filter((s) => s.id !== patchMatch[1]);
      return new Response(null, { status: 204 });
    }
    if (url.includes("/messages")) return jsonResponse([]);
    if (url.includes("/pending")) return jsonResponse([]);
    if (url.includes("/read")) return jsonResponse({ unread_count: 0 });
    if (patchMatch && method === "GET") {
      const found = sessions.find((s) => s.id === patchMatch[1]);
      return found ? jsonResponse(found) : jsonResponse({}, 404);
    }
    return null;
  });

  renderWithProviders(
    <MemoryRouter initialEntries={["/chat"]}>
      <ChatProvider teamId={TEAM_PERSONAL.id}>
        <ChatPage />
      </ChatProvider>
    </MemoryRouter>,
  );

  await waitFor(() => {
    expect(screen.getByTestId("session-sess-1")).toBeInTheDocument();
  });

  // Inline rename sess-1 -> "Alpha Renamed".
  fireEvent.click(screen.getByTestId("rename-session-sess-1"));
  const input = screen.getByTestId("rename-session-input-sess-1");
  fireEvent.change(input, { target: { value: "Alpha Renamed" } });
  fireEvent.keyDown(input, { key: "Enter" });
  await waitFor(() => {
    expect(screen.getByTestId("session-sess-1").textContent).toContain("Alpha Renamed");
  });
  expect(calls.some((c) => c.method === "PATCH" && c.url.endsWith("/sessions/sess-1"))).toBe(true);

  // Single inline confirm delete sess-1.
  fireEvent.click(screen.getByTestId("delete-session-sess-1"));
  fireEvent.click(screen.getByTestId("confirm-delete-session-sess-1"));
  await waitFor(() => {
    expect(screen.queryByTestId("session-sess-1")).not.toBeInTheDocument();
  });
  expect(calls.some((c) => c.method === "DELETE" && c.url.endsWith("/sessions/sess-1"))).toBe(true);

  // Manage mode batch delete sess-2 and sess-3.
  fireEvent.click(screen.getByTestId("sessions-manage-toggle"));
  fireEvent.click(screen.getByTestId("select-session-sess-2"));
  fireEvent.click(screen.getByTestId("select-session-sess-3"));
  fireEvent.click(screen.getByTestId("sessions-batch-delete"));

  await waitFor(() => {
    expect(screen.queryByTestId("session-sess-2")).not.toBeInTheDocument();
    expect(screen.queryByTestId("session-sess-3")).not.toBeInTheDocument();
  });
  expect(
    calls.some(
      (c) =>
        c.method === "POST" &&
        c.url.endsWith("/sessions/batch-delete") &&
        JSON.stringify(c.body).includes("sess-2") &&
        JSON.stringify(c.body).includes("sess-3"),
    ),
  ).toBe(true);
});
