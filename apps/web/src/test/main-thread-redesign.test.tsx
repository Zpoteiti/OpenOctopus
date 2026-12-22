import { fireEvent, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";

import { ChatView } from "../components/ChatView";
import { Layout } from "../components/Layout";
import { MessageBubble } from "../components/MessageBubble";
import { ChatPage } from "../pages/ChatPage";
import { ChatProvider } from "../state/chat";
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

it("ChatPage renders 3-part layout: pinned OvO, separate Channels, and collapsible Side quests newest-first", async () => {
  const conversations = [
    {
      id: "main-ovo",
      team_id: TEAM_PERSONAL.id,
      team_name: "Personal",
      is_personal: true,
      is_group: false,
      channel_kind: null,
      kind: "main",
      title: "OvO",
      created_by: TEST_USER.id,
      created_at: "2026-12-22T00:00:00Z",
      updated_at: "2026-12-22T00:00:00Z",
      unread_count: 1,
    },
    {
      id: "ch-wx",
      team_id: TEAM_PERSONAL.id,
      team_name: "Personal",
      is_personal: true,
      is_group: false,
      channel_kind: "wechat",
      channel_name: "My WeChat",
      kind: "channel",
      title: "o9cq805",
      created_by: TEST_USER.id,
      created_at: "2026-12-22T00:01:00Z",
      updated_at: "2026-12-22T02:00:00Z",
      unread_count: 0,
    },
    {
      id: "ch-dc",
      team_id: TEAM_A.id,
      team_name: TEAM_A.name,
      is_personal: false,
      is_group: true,
      channel_kind: "discord",
      channel_name: "Bot Alpha",
      kind: "channel",
      title: "#eng-general",
      created_by: TEST_USER.id,
      created_at: "2026-12-22T00:02:00Z",
      updated_at: "2026-12-22T03:00:00Z",
      unread_count: 0,
    },
    {
      id: "sq-old",
      team_id: TEAM_PERSONAL.id,
      team_name: "Personal",
      is_personal: true,
      is_group: false,
      channel_kind: null,
      kind: "side_quest",
      parent_session_id: "main-ovo",
      title: "Old side quest",
      created_by: TEST_USER.id,
      created_at: "2026-12-22T01:00:00Z",
      updated_at: "2026-12-22T01:00:00Z",
      unread_count: 0,
    },
    {
      id: "sq-new",
      team_id: TEAM_PERSONAL.id,
      team_name: "Personal",
      is_personal: true,
      is_group: false,
      channel_kind: null,
      kind: "side_quest",
      parent_session_id: "main-ovo",
      title: "Newest side quest",
      created_by: TEST_USER.id,
      created_at: "2026-12-22T04:00:00Z",
      updated_at: "2026-12-22T04:00:00Z",
      unread_count: 0,
    },
  ];

  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL, TEAM_A]);
    if (url.endsWith("/conversations")) return jsonResponse(conversations);
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/sessions`)) return jsonResponse([conversations[0]]);
    if (url.endsWith("/me/devices")) return jsonResponse([]);
    if (url.endsWith("/models/available")) return jsonResponse({ personal: [], org: [] });
    if (url.includes("/models/catalog")) return jsonResponse({ providers: [] });
    if (url.includes("/events")) return makeSse().response;
    if (url.includes("/messages")) return jsonResponse([]);
    if (url.includes("/pending")) return jsonResponse([]);
    if (url.includes("/read")) return new Response(null, { status: 204 });
    if (url.includes("/approvals")) {
      return jsonResponse({ session_id: "main-ovo", pending: false, actions: [], allowed_decisions: [] });
    }
    return jsonResponse(conversations[0]);
  });

  renderWithProviders(
    <MemoryRouter initialEntries={["/chat"]}>
      <ChatProvider teamId={TEAM_PERSONAL.id}>
        <Layout>
          <ChatPage />
        </Layout>
      </ChatProvider>
    </MemoryRouter>,
  );

  await waitFor(() => expect(screen.getByTestId("conversation-main")).toBeInTheDocument());
  expect(screen.getByTestId("conversation-ch-wx").textContent).toContain("WX");
  expect(screen.getByTestId("conversation-ch-wx").textContent).toContain("My WeChat · o9cq805");
  expect(screen.getByTestId("conversation-ch-dc").textContent).toContain("DC");
  expect(screen.getByTestId("conversation-ch-dc").textContent).toContain(`${TEAM_A.name} · Group`);

  const drawer = screen.getByTestId("side-quests-drawer") as HTMLDetailsElement;
  expect(drawer.open).toBe(false);
  expect(screen.getByTestId("side-quests-summary").textContent).toContain("(2)");

  const sqNew = screen.getByTestId("conversation-sq-new");
  const sqOld = screen.getByTestId("conversation-sq-old");
  expect(
    Boolean(sqNew.compareDocumentPosition(sqOld) & Node.DOCUMENT_POSITION_FOLLOWING),
  ).toBe(true);
});

it("ChatView intercepts /btw, /new, /compact <instructions>, and /undo slash commands", async () => {
  const compactBodies: unknown[] = [];
  const onSend = vi.fn().mockResolvedValue(true);
  const onSideQuest = vi.fn().mockResolvedValue(true);
  const onNewTopic = vi.fn().mockResolvedValue(true);
  const onRewind = vi.fn().mockResolvedValue("restored prompt");

  installFetchMock((url, init) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/models/available")) return jsonResponse({ personal: [], org: [] });
    if (url.includes("/models/catalog")) return jsonResponse({ providers: [] });
    if (url.includes("/context-usage")) {
      return jsonResponse({ used_tokens: 1000, max_tokens: 10000, percent: 10 });
    }
    if (url.includes("/compact") && init?.method === "POST") {
      compactBodies.push(JSON.parse(String(init.body ?? "{}")));
      return jsonResponse({ compacted: true, messages_before: 4, summary_preview: "ok" });
    }
    return null;
  });

  renderWithProviders(
    <ChatView
      teamId={TEAM_PERSONAL.id}
      sessionId="main-1"
      isPersonalTeam
      messages={[
        {
          id: "u-1",
          role: "user",
          kind: "message",
          content: "first attempt",
          detail: null,
        },
        {
          id: "div-1",
          role: "system",
          kind: "system",
          content: "Fresh start",
          detail: { event: "topic_divider" },
        },
        {
          id: "a-auto",
          role: "assistant",
          kind: "message",
          content: "Report sent to Slack.",
          detail: { automation: { job_name: "Morning brief", kind: "cron" } },
        },
      ]}
      streaming={{ active: false, text: "" }}
      approval={null}
      onSend={onSend}
      onDecision={vi.fn()}
      onNewTopic={onNewTopic}
      onSideQuest={onSideQuest}
      onRewind={onRewind}
      activeSideQuest={{
        sessionId: "sq-99",
        teamId: TEAM_PERSONAL.id,
        question: "Beijing weather tomorrow?",
        answer: "Sunny, 12°C.",
        active: false,
      }}
      onDismissSideQuest={vi.fn()}
      onOpenSideQuest={vi.fn()}
    />,
  );

  // Topic divider, automation badge, and inline side-quest card render cleanly.
  expect(screen.getByTestId("topic-divider").textContent).toContain("Fresh start");
  expect(screen.getByTestId("automation-badge").textContent).toContain("Morning brief");
  expect(screen.getByTestId("side-quest-card").textContent).toContain("Beijing weather tomorrow?");
  expect(screen.getByTestId("side-quest-answer").textContent).toContain("Sunny, 12°C.");

  const composer = screen.getByTestId("chat-composer") as HTMLTextAreaElement;

  // /btw
  fireEvent.change(composer, { target: { value: "/btw what time is it?" } });
  fireEvent.click(screen.getByTestId("chat-send"));
  await waitFor(() => expect(onSideQuest).toHaveBeenCalledWith("what time is it?", expect.any(Object)));
  expect(onSend).not.toHaveBeenCalled();

  // /new
  fireEvent.change(composer, { target: { value: "/new Architecture" } });
  fireEvent.click(screen.getByTestId("chat-send"));
  await waitFor(() => expect(onNewTopic).toHaveBeenCalledWith("Architecture"));

  // /compact with focus instructions
  fireEvent.change(composer, { target: { value: "/compact keep API contract only" } });
  fireEvent.click(screen.getByTestId("chat-send"));
  await waitFor(() => expect(compactBodies).toEqual([{ instructions: "keep API contract only" }]));

  // Guided compact input inside the Context Ring popover
  fireEvent.click(screen.getByTestId("context-ring-button"));
  fireEvent.change(screen.getByTestId("context-compact-instructions"), {
    target: { value: "drop failed SQL attempts" },
  });
  fireEvent.click(screen.getByTestId("context-compact-now"));
  await waitFor(() =>
    expect(compactBodies).toEqual([
      { instructions: "keep API contract only" },
      { instructions: "drop failed SQL attempts" },
    ]),
  );

  // /undo rewinds last user message and restores its text into the composer
  fireEvent.change(composer, { target: { value: "/undo" } });
  fireEvent.click(screen.getByTestId("chat-send"));
  await waitFor(() => expect(onRewind).toHaveBeenCalledWith("u-1"));
  await waitFor(() => expect(composer.value).toBe("restored prompt"));
});

it("MessageBubble hover rewind requires 2-step confirmation", () => {
  const onRewind = vi.fn();
  renderWithProviders(
    <MessageBubble
      message={{
        id: "m-user-1",
        session_id: "s-1",
        author_id: TEST_USER.id,
        role: "user",
        kind: "message",
        content: "oops wrong prompt",
        tool_name: null,
        tool_call_id: null,
        detail: null,
        created_at: "2026-12-22T00:00:00Z",
      }}
      onRewind={onRewind}
    />,
  );
  fireEvent.click(screen.getByTestId("rewind-msg-m-user-1"));
  expect(onRewind).not.toHaveBeenCalled();
  fireEvent.click(screen.getByTestId("confirm-rewind-msg-m-user-1"));
  expect(onRewind).toHaveBeenCalledWith("m-user-1");
});
