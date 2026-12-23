/**
 * PR #154: main-chat empty-state loading (zero heatmap flash) and the
 * first-time onboarding flow (staged greetings, SOUL card, starter chips).
 */

import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { ChatView } from "../components/ChatView";
import { ChatProvider, useChat } from "../state/chat";
import {
  installFetchMock,
  jsonResponse,
  makeSse,
  renderWithProviders,
  TEAM_A,
  TEST_USER,
} from "./helpers";

const EMPTY_STREAM = { active: false, text: "" };

const GREETING_1 = {
  id: "greeting-1",
  session_id: "main-1",
  author_id: null,
  role: "assistant",
  kind: "message",
  content: "Hey there! I'm your personal assistant.",
  tool_name: null,
  tool_call_id: null,
  detail: { onboarding: true, stage: "greeting_1" },
  created_at: "2026-01-01T00:00:00Z",
};

const GREETING_2 = {
  id: "greeting-2",
  session_id: "main-1",
  author_id: null,
  role: "assistant",
  kind: "message",
  content: "What would you like to call me?",
  tool_name: null,
  tool_call_id: null,
  detail: { onboarding: true, stage: "greeting_2", awaiting_soul: true },
  created_at: "2026-01-01T00:00:01Z",
};

function mockBaseApi(
  extra?: (url: string, init?: RequestInit) => Response | null,
) {
  return installFetchMock((url, init) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/skills")) return jsonResponse([]);
    if (url.endsWith("/models/available")) return jsonResponse({ personal: [], org: [] });
    if (url.includes("/models/catalog")) return jsonResponse({ providers: [] });
    if (url.includes("/context-usage")) {
      return jsonResponse({ used_tokens: 0, max_tokens: 10000, percent: 0 });
    }
    return extra?.(url, init) ?? null;
  });
}

beforeEach(() => {
  localStorage.clear();
  vi.restoreAllMocks();
});

it("shows chat-loading instead of the heatmap or empty state while messages load", () => {
  mockBaseApi();
  renderWithProviders(
    <ChatView
      messages={[]}
      messagesLoading
      streaming={EMPTY_STREAM}
      approval={null}
      onSend={vi.fn(async () => true)}
      onDecision={vi.fn()}
    />,
  );

  expect(screen.getByTestId("chat-loading")).toBeInTheDocument();
  expect(screen.queryByTestId("usage-heatmap")).toBeNull();
  expect(screen.queryByTestId("chat-empty")).toBeNull();
  expect(screen.queryByTestId("chat-no-model")).toBeNull();
});

function ChatSurfaceProbe() {
  const chat = useChat();
  return (
    <div>
      <span data-testid="probe-session">{chat.activeSessionId ?? "none"}</span>
      <button
        type="button"
        data-testid="switch-session"
        onClick={() => chat.selectSession("session-2")}
      >
        switch
      </button>
      <ChatView
        teamId={TEAM_A.id}
        sessionId={chat.activeSessionId}
        isPersonalTeam
        isMainSession
        messages={chat.messages.map((message) => ({
          id: message.id,
          role: message.role,
          kind: message.kind,
          content: message.content,
          detail: message.detail,
        }))}
        messagesLoading={
          chat.messagesLoading ||
          (chat.activeSessionId !== null &&
            chat.messagesLoadedSessionId !== chat.activeSessionId)
        }
        onReloadMessages={chat.reloadActiveMessages}
        onOnboardingTurnStarted={chat.markStreamingActive}
        streaming={chat.streaming}
        approval={null}
        onSend={vi.fn(async () => true)}
        onDecision={vi.fn()}
      />
    </div>
  );
}

it("opening or switching to a session never flashes the heatmap before messages arrive", async () => {
  const resolvers: Record<string, (response: Response) => void> = {};
  const deferred = new Map<string, Promise<Response>>();
  for (const key of ["session-1", "session-2"]) {
    let resolve!: (response: Response) => void;
    deferred.set(
      key,
      new Promise<Response>((res) => {
        resolve = res;
      }),
    );
    resolvers[key] = resolve;
  }

  const session1 = {
    id: "session-1",
    team_id: TEAM_A.id,
    title: "Main",
    created_by: TEST_USER.id,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    unread_count: 0,
    last_read_at: null,
    kind: "main",
    is_group: false,
  };
  const session2 = {
    ...session1,
    id: "session-2",
    title: "Other",
    kind: "session",
  };

  const fetchMock = vi.fn(async (input: unknown, init?: RequestInit) => {
    const url =
      typeof input === "string"
        ? input
        : String((input as { url?: string })?.url ?? input);
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_A]);
    if (url.endsWith(`/teams/${TEAM_A.id}/sessions`)) {
      return jsonResponse([session1, session2]);
    }
    if (url.includes("/conversations")) return jsonResponse([]);
    if (url.includes("/devices")) return jsonResponse([]);
    if (url.includes("/sessions/session-1/messages")) return deferred.get("session-1");
    if (url.includes("/sessions/session-2/messages")) return deferred.get("session-2");
    if (url.includes("/events")) return makeSse().response;
    if (url.includes("/pending")) return jsonResponse([]);
    if (url.includes("/approvals")) {
      return jsonResponse({
        session_id: "",
        pending: false,
        actions: [],
        allowed_decisions: [],
      });
    }
    if (url.includes("/context-usage")) {
      return jsonResponse({ used_tokens: 0, max_tokens: 10000, percent: 0 });
    }
    if (url.endsWith("/skills")) return jsonResponse([]);
    if (url.endsWith("/models/available")) {
      return jsonResponse({ personal: [], org: [] });
    }
    if (url.includes("/models/catalog")) return jsonResponse({ providers: [] });
    if (url.includes("/onboarding/start")) {
      return jsonResponse({ started: false, awaiting_soul: false, messages: [] });
    }
    if (url.includes("/read") && init?.method === "POST") {
      return new Response(null, { status: 204 });
    }
    return jsonResponse({});
  });
  vi.stubGlobal("fetch", fetchMock);

  renderWithProviders(
    <ChatProvider teamId={TEAM_A.id}>
      <ChatSurfaceProbe />
    </ChatProvider>,
  );

  await waitFor(() =>
    expect(screen.getByTestId("probe-session").textContent).toBe("session-1"),
  );
  await waitFor(() =>
    expect(
      fetchMock.mock.calls.some(([url]) =>
        String(url).includes("/sessions/session-1/messages"),
      ),
    ).toBe(true),
  );

  // History is still in flight: never render the heatmap / empty state.
  expect(screen.getByTestId("chat-loading")).toBeInTheDocument();
  expect(screen.queryByTestId("usage-heatmap")).toBeNull();
  expect(screen.queryByTestId("chat-empty")).toBeNull();
  expect(screen.queryByTestId("chat-no-model")).toBeNull();

  await act(async () => {
    resolvers["session-1"](
      jsonResponse([
        {
          ...GREETING_1,
          id: "m-1",
          session_id: "session-1",
          detail: null,
          content: "hello",
        },
      ]),
    );
  });
  await waitFor(() => expect(screen.queryByTestId("chat-loading")).toBeNull());
  expect(screen.getByText("hello")).toBeInTheDocument();

  // Switching sessions resets loading synchronously (zero 1-frame flash).
  fireEvent.click(screen.getByTestId("switch-session"));
  await waitFor(() =>
    expect(screen.getByTestId("probe-session").textContent).toBe("session-2"),
  );
  expect(screen.getByTestId("chat-loading")).toBeInTheDocument();
  expect(screen.queryByTestId("usage-heatmap")).toBeNull();
  expect(screen.queryByTestId("chat-empty")).toBeNull();
  expect(screen.queryByTestId("chat-no-model")).toBeNull();

  await act(async () => {
    resolvers["session-2"](jsonResponse([]));
  });
  await waitFor(() => expect(screen.queryByTestId("chat-loading")).toBeNull());
});

it("stages onboarding greetings then saves persona via completeSessionOnboarding", async () => {
  const completeBodies: Array<Record<string, unknown>> = [];
  const fetchMock = mockBaseApi((url, init) => {
    if (url.includes("/onboarding/start") && init?.method === "POST") {
      return jsonResponse({
        started: true,
        awaiting_soul: true,
        messages: [GREETING_1, GREETING_2],
      });
    }
    if (url.includes("/onboarding/complete") && init?.method === "POST") {
      completeBodies.push(JSON.parse(String(init.body ?? "{}")));
      return jsonResponse({
        completed: true,
        soul_updated: true,
        llm_triggered: true,
        has_model: true,
        messages: [],
      });
    }
    return null;
  });
  const onReloadMessages = vi.fn(async () => undefined);
  const onOnboardingTurnStarted = vi.fn();

  renderWithProviders(
    <ChatView
      teamId={TEAM_A.id}
      sessionId="main-1"
      isMainSession
      messages={[]}
      streaming={EMPTY_STREAM}
      approval={null}
      onSend={vi.fn(async () => true)}
      onDecision={vi.fn()}
      onReloadMessages={onReloadMessages}
      onOnboardingTurnStarted={onOnboardingTurnStarted}
    />,
  );

  await waitFor(() =>
    expect(fetchMock.callsTo("/onboarding/start").length).toBe(1),
  );

  // Step 1: first greeting only.
  await waitFor(() =>
    expect(screen.getByText(GREETING_1.content)).toBeInTheDocument(),
  );
  expect(screen.queryByText(GREETING_2.content)).toBeNull();
  expect(screen.queryByTestId("onboarding-soul-card")).toBeNull();

  // Step 2: second greeting after 650ms.
  await waitFor(
    () => expect(screen.getByText(GREETING_2.content)).toBeInTheDocument(),
    { timeout: 2000 },
  );
  expect(screen.queryByTestId("onboarding-soul-card")).toBeNull();

  // Step 3: SOUL card + starter chips after another 350ms.
  await screen.findByTestId("onboarding-soul-card", {}, { timeout: 2500 });
  expect(screen.getByTestId("onboarding-starter-chips")).toBeInTheDocument();

  fireEvent.change(screen.getByTestId("onboarding-soul-name"), {
    target: { value: "小章" },
  });
  fireEvent.change(screen.getByTestId("onboarding-soul-notes"), {
    target: { value: "简洁直接" },
  });
  fireEvent.click(screen.getByTestId("onboarding-soul-save"));

  await waitFor(() => expect(completeBodies.length).toBe(1));
  expect(completeBodies[0]).toMatchObject({
    assistant_name: "小章",
    persona_notes: "简洁直接",
    skipped: false,
    locale: "en",
  });
  await waitFor(() =>
    expect(screen.queryByTestId("onboarding-soul-card")).toBeNull(),
  );
  expect(onOnboardingTurnStarted).toHaveBeenCalled();
  expect(onReloadMessages).toHaveBeenCalled();
});

it("lets the user skip onboarding with the default persona", async () => {
  const completeBodies: Array<Record<string, unknown>> = [];
  mockBaseApi((url, init) => {
    if (url.includes("/onboarding/start") && init?.method === "POST") {
      return jsonResponse({
        started: true,
        awaiting_soul: true,
        messages: [GREETING_1, GREETING_2],
      });
    }
    if (url.includes("/onboarding/complete") && init?.method === "POST") {
      completeBodies.push(JSON.parse(String(init.body ?? "{}")));
      return jsonResponse({
        completed: true,
        soul_updated: false,
        llm_triggered: false,
        has_model: false,
        messages: [],
      });
    }
    return null;
  });

  renderWithProviders(
    <ChatView
      teamId={TEAM_A.id}
      sessionId="main-1"
      isMainSession
      messages={[]}
      streaming={EMPTY_STREAM}
      approval={null}
      onSend={vi.fn(async () => true)}
      onDecision={vi.fn()}
    />,
  );

  await screen.findByTestId("onboarding-soul-card", {}, { timeout: 2500 });
  fireEvent.click(screen.getByTestId("onboarding-soul-skip"));

  await waitFor(() => expect(completeBodies.length).toBe(1));
  expect(completeBodies[0]).toMatchObject({ skipped: true });
  await waitFor(() =>
    expect(screen.queryByTestId("onboarding-soul-card")).toBeNull(),
  );
});

it("clicking the / starter chip fills the composer and opens the slash palette", async () => {
  mockBaseApi();
  renderWithProviders(
    <ChatView
      teamId={TEAM_A.id}
      sessionId="main-1"
      isMainSession
      messages={[GREETING_1, GREETING_2]}
      streaming={EMPTY_STREAM}
      approval={null}
      onSend={vi.fn(async () => true)}
      onDecision={vi.fn()}
      onNewTopic={vi.fn(async () => true)}
      onSideQuest={vi.fn(async () => true)}
      onRewind={vi.fn(async () => null)}
    />,
  );

  // Reloading an awaiting-soul session shows greetings + card immediately.
  await screen.findByTestId("onboarding-starter-chips");
  expect(screen.getByTestId("onboarding-soul-card")).toBeInTheDocument();

  fireEvent.click(screen.getByTestId("onboarding-chip-slash"));

  const composer = screen.getByTestId("chat-composer") as HTMLTextAreaElement;
  expect(composer).toHaveValue("/");
  await waitFor(() =>
    expect(screen.getByTestId("slash-command-palette")).toBeInTheDocument(),
  );
  expect(document.activeElement).toBe(composer);
});
