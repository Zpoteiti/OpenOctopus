/** Zero-polling SSE stream: token deltas accumulate, run lifecycle finalizes. */

import { screen } from "@testing-library/react";
import { act, waitFor } from "@testing-library/react";
import { beforeEach, expect, it } from "vitest";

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
  title: "Live chat",
  created_by: TEST_USER.id,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  unread_count: 0,
  last_read_at: null,
};

function ChatProbe() {
  const chat = useChat();
  return (
    <div>
      <span data-testid="probe-streaming">{chat.streaming.text}</span>
      <span data-testid="probe-streaming-active">{String(chat.streaming.active)}</span>
      <span data-testid="probe-messages">{chat.messages.map((m) => m.content).join("|")}</span>
      <span data-testid="probe-active-session">{chat.activeSessionId ?? "none"}</span>
    </div>
  );
}

const probe = (id: string) => screen.getByTestId(id).textContent ?? "";

beforeEach(() => {
  localStorage.clear();
});

it("streams token deltas with ONE connection and finalizes on run.completed", async () => {
  let sse: SseHandle | null = null;
  let messageLoads = 0;

  const mock = installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_A]);
    if (url.endsWith(`/teams/${TEAM_A.id}/sessions`)) return jsonResponse([SESSION]);
    if (url.endsWith(`/teams/${TEAM_A.id}/devices`)) return jsonResponse([]);
    if (url.endsWith("/messages")) {
      messageLoads += 1;
      return jsonResponse(
        messageLoads >= 2
          ? [
              {
                id: "msg-1",
                session_id: SESSION.id,
                author_id: null,
                role: "assistant",
                kind: "message",
                content: "Hello!",
                tool_name: null,
                tool_call_id: null,
                detail: null,
                created_at: "2026-01-01T00:00:01Z",
              },
            ]
          : [],
      );
    }
    if (url.endsWith("/events")) {
      sse = makeSse();
      return sse.response;
    }
    return null;
  });

  renderWithProviders(
    <ChatProvider teamId={TEAM_A.id}>
      <ChatProbe />
    </ChatProvider>,
  );

  // The session list loads and the active session opens its stream.
  await waitFor(() => expect(probe("probe-active-session")).toBe(SESSION.id));

  // IRON RULE: exactly ONE event-stream connection (zero polling).
  await waitFor(() => expect(mock.callsTo("/events").length).toBe(1));

  // Stream a turn: run.started -> token deltas -> run.completed.
  await act(async () => {
    sse?.push({ type: "run.started", team_id: TEAM_A.id, session_id: SESSION.id });
  });
  await waitFor(() => expect(probe("probe-streaming-active")).toBe("true"));

  await act(async () => {
    sse?.push({ type: "token_delta", team_id: TEAM_A.id, session_id: SESSION.id, text: "Hel" });
  });
  await act(async () => {
    sse?.push({ type: "token_delta", team_id: TEAM_A.id, session_id: SESSION.id, text: "lo" });
  });
  await waitFor(() => expect(probe("probe-streaming")).toBe("Hello"));

  await act(async () => {
    sse?.push({ type: "token_delta", team_id: TEAM_A.id, session_id: SESSION.id, text: "!" });
  });
  await waitFor(() => expect(probe("probe-streaming")).toBe("Hello!"));

  await act(async () => {
    sse?.push({ type: "run.completed", team_id: TEAM_A.id, session_id: SESSION.id });
  });

  // Finalization: streaming cleared + durable history reloaded (event-driven).
  await waitFor(() => expect(probe("probe-streaming-active")).toBe("false"));
  await waitFor(() => expect(probe("probe-messages")).toBe("Hello!"));

  // Still exactly ONE stream connection for the whole session (zero polling).
  expect(mock.callsTo("/events").length).toBe(1);
});