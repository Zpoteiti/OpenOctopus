/**
 * QA P1-3 side-effect regression: switching teams must clear the previous
 * team's session state so the history/SSE effects never target the wrong
 * team (the transient 404 "session not found" banner is gone).
 */

import { screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it } from "vitest";

import { ChatProvider, useChat } from "../state/chat";
import {
  installFetchMock,
  jsonResponse,
  makeSse,
  renderWithProviders,
  TEAM_A,
  TEAM_B,
  TEST_USER,
} from "./helpers";

const SESSION_A = {
  id: "session-a",
  team_id: TEAM_A.id,
  title: "A session",
  created_by: TEST_USER.id,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  unread_count: 0,
  last_read_at: null,
};

const SESSION_B = {
  ...SESSION_A,
  id: "session-b",
  team_id: TEAM_B.id,
  title: "B session",
};

function ChatProbe() {
  const chat = useChat();
  return (
    <div>
      <span data-testid="probe-session">{chat.activeSessionId ?? "none"}</span>
      <span data-testid="probe-error">{chat.error ?? ""}</span>
    </div>
  );
}

beforeEach(() => {
  localStorage.clear();
});

it("a team switch never queries the previous team's session (no stale 404)", async () => {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_A, TEAM_B]);
    if (url.includes(`/teams/${TEAM_A.id}/sessions`) && !url.includes("/sessions/")) {
      return jsonResponse([SESSION_A]);
    }
    if (url.includes(`/teams/${TEAM_B.id}/sessions`) && !url.includes("/sessions/")) {
      return jsonResponse([SESSION_B]);
    }
    if (url.includes(`/teams/${TEAM_A.id}/devices`) || url.includes(`/teams/${TEAM_B.id}/devices`)) {
      return jsonResponse([]);
    }
    // Messages: only the matching (team, session) pair resolves — anything
    // else is the server's honest 404.
    if (url.includes(`/teams/${TEAM_A.id}/sessions/${SESSION_A.id}/messages`)) {
      return jsonResponse([]);
    }
    if (url.includes(`/teams/${TEAM_B.id}/sessions/${SESSION_B.id}/messages`)) {
      return jsonResponse([]);
    }
    if (url.includes("/messages")) return jsonResponse({ detail: "session not found" }, 404);
    if (url.includes("/events")) return makeSse().response;
    return null;
  });

  const view = renderWithProviders(
    <ChatProvider teamId={TEAM_A.id}>
      <ChatProbe />
    </ChatProvider>,
  );

  await waitFor(() => expect(screen.getByTestId("probe-session").textContent).toBe(SESSION_A.id));
  expect(screen.getByTestId("probe-error").textContent).toBe("");

  // Switch the team context (exactly what the TeamsProvider does on switch).
  view.rerenderWith(
    <ChatProvider teamId={TEAM_B.id}>
      <ChatProbe />
    </ChatProvider>,
  );

  // The new team's session becomes active WITHOUT a transient stale 404.
  await waitFor(() => expect(screen.getByTestId("probe-session").textContent).toBe(SESSION_B.id));
  // Give any stale lookup a chance to fire, then assert the error stayed clean.
  await new Promise((resolve) => setTimeout(resolve, 400));
  expect(screen.getByTestId("probe-error").textContent).not.toContain("session not found");
});