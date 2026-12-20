/**
 * QA P1-4 regression: chat failures are RENDERED, not silent.
 * - POST /messages -> 422  => dismissible error banner with the server message.
 * - SSE run.failed          => same banner, streaming stops (never stuck thinking).
 * - Dismiss button clears it.
 */

import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it } from "vitest";

import { ChatView } from "../components/ChatView";
import { ChatProvider, useChat } from "../state/chat";
import {
  installFetchMock,
  jsonResponse,
  makeSse,
  renderWithProviders,
  TEAM_A,
  TEST_USER,
  type SseHandle,
} from "./helpers";

const SESSION = {
  id: "session-1",
  team_id: TEAM_A.id,
  title: "Error chat",
  created_by: TEST_USER.id,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  unread_count: 0,
  last_read_at: null,
};

function ChatViewProbe() {
  const chat = useChat();
  return (
    <div>
      <span data-testid="probe-session">{chat.activeSessionId ?? "none"}</span>
      <ChatView
        messages={chat.messages.map((message) => ({
          id: message.id,
          role: message.role,
          kind: message.kind,
          content: message.content,
          detail: message.detail,
        }))}
        streaming={chat.streaming}
        approval={chat.approval}
        error={chat.error}
        onDismissError={chat.clearError}
        onSend={(content) => chat.send(content)}
        onDecision={() => undefined}
      />
    </div>
  );
}

beforeEach(() => {
  localStorage.clear();
});

it("renders a dismissible banner when posting fails with 422 (QA P1-4)", async () => {
  installFetchMock((url, init) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_A]);
    if (url.endsWith(`/teams/${TEAM_A.id}/sessions`)) return jsonResponse([SESSION]);
    if (url.endsWith(`/teams/${TEAM_A.id}/devices`)) return jsonResponse([]);
    if (url.endsWith("/messages") && init?.method === "POST") {
      return jsonResponse({ detail: "no model configured for this team" }, 422);
    }
    if (url.endsWith("/messages")) return jsonResponse([]);
    if (url.endsWith("/events")) return makeSse().response;
    return null;
  });

  renderWithProviders(
    <ChatProvider teamId={TEAM_A.id}>
      <ChatViewProbe />
    </ChatProvider>,
  );

  // Wait until the session list loads and the active session opens its stream.
  await waitFor(() =>
    expect(screen.getByTestId("probe-session").textContent).toBe(SESSION.id),
  );

  fireEvent.change(screen.getByTestId("chat-composer"), { target: { value: "hello" } });
  fireEvent.click(screen.getByTestId("chat-send"));

  // The banner appears with the human-readable server message.
  await waitFor(() => expect(screen.getByTestId("chat-error-banner")).toBeInTheDocument());
  expect(screen.getByTestId("chat-error-banner").textContent).toContain(
    "no model configured for this team",
  );

  // Dismiss clears it.
  fireEvent.click(screen.getByTestId("chat-error-dismiss"));
  await waitFor(() => expect(screen.queryByTestId("chat-error-banner")).toBeNull());
});

it("renders the SSE run.failed error and stops the thinking state (QA P0-1/P1-4)", async () => {
  let sse: SseHandle | null = null;

  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_A]);
    if (url.endsWith(`/teams/${TEAM_A.id}/sessions`)) return jsonResponse([SESSION]);
    if (url.endsWith(`/teams/${TEAM_A.id}/devices`)) return jsonResponse([]);
    if (url.endsWith("/messages")) return jsonResponse([]);
    if (url.endsWith("/events")) {
      sse = makeSse();
      return sse.response;
    }
    return null;
  });

  renderWithProviders(
    <ChatProvider teamId={TEAM_A.id}>
      <ChatViewProbe />
    </ChatProvider>,
  );

  // Wait until the session list loads and the active session opens its stream.
  await waitFor(() =>
    expect(screen.getByTestId("probe-session").textContent).toBe(SESSION.id),
  );

  // Start a run, then fail it — the UI must never stay stuck on "thinking".
  await act(async () => {
    sse?.push({ type: "run.started", team_id: TEAM_A.id, session_id: SESSION.id });
  });
  await waitFor(() => expect(screen.getByTestId("chat-thinking")).toBeInTheDocument());

  await act(async () => {
    sse?.push({
      type: "run.failed",
      team_id: TEAM_A.id,
      session_id: SESSION.id,
      error: "provider 'gemini' is not installed on this server",
    });
  });

  await waitFor(() => expect(screen.getByTestId("chat-error-banner")).toBeInTheDocument());
  expect(screen.getByTestId("chat-error-banner").textContent).toContain(
    "provider 'gemini' is not installed",
  );
  // Thinking indicator gone.
  await waitFor(() => expect(screen.queryByTestId("chat-thinking")).toBeNull());
});