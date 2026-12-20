/** HITL approval cards: decision vocabulary, multi-select questions, resolve. */

import { screen } from "@testing-library/react";
import { act, fireEvent, waitFor } from "@testing-library/react";
import { beforeEach, expect, it } from "vitest";

import { ApprovalCard } from "../components/ApprovalCard";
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
  title: "HITL chat",
  created_by: TEST_USER.id,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  unread_count: 0,
  last_read_at: null,
};

function ApprovalProbe() {
  const chat = useChat();
  return (
    <div>
      {chat.approval && (
        <ApprovalCard approval={chat.approval} onDecision={chat.resolveApproval} />
      )}
      <span data-testid="probe-approval">{chat.approval ? "pending" : "none"}</span>
      <span data-testid="probe-session">{chat.activeSessionId ?? "none"}</span>
    </div>
  );
}

beforeEach(() => {
  localStorage.clear();
});

function mountChat() {
  let sse: SseHandle | null = null;
  const resolveCalls: Array<Record<string, unknown>> = [];

  installFetchMock((url, init) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_A]);
    if (url.endsWith(`/teams/${TEAM_A.id}/sessions`)) return jsonResponse([SESSION]);
    if (url.endsWith(`/teams/${TEAM_A.id}/devices`)) return jsonResponse([]);
    if (url.endsWith("/messages")) return jsonResponse([]);
    if (url.endsWith("/events")) {
      sse = makeSse();
      return sse.response;
    }
    if (url.endsWith("/approvals/resolve") && init?.method === "POST") {
      resolveCalls.push(JSON.parse(String(init.body)));
      return jsonResponse({
        session_id: SESSION.id,
        pending: false,
        actions: [],
        allowed_decisions: [],
      });
    }
    return null;
  });

  renderWithProviders(
    <ChatProvider teamId={TEAM_A.id}>
      <ApprovalProbe />
    </ChatProvider>,
  );

  return { sseRef: () => sse, resolveCalls };
}

it("renders the approval card from the SSE event and resolves on approve", async () => {
  const { sseRef } = mountChat();

  // Wait until the session is active AND its event stream is open.
  await waitFor(() => expect(screen.getByTestId("probe-session").textContent).toBe(SESSION.id));
  await waitFor(() => expect(sseRef()).not.toBeNull());

  await act(async () => {
    sseRef()?.push({
      type: "approval.required",
      team_id: TEAM_A.id,
      session_id: SESSION.id,
      actions: [{ name: "execute", args: { command: "rm -rf /tmp/cache" } }],
      allowed_decisions: ["approve", "reject"],
    });
  });

  await waitFor(() => expect(screen.getByTestId("approval-card")).toBeInTheDocument());
  expect(screen.getByTestId("decision-approve")).toBeInTheDocument();
  expect(screen.getByTestId("decision-reject")).toBeInTheDocument();

  await act(async () => {
    fireEvent.click(screen.getByTestId("decision-approve"));
  });

  // The card disappears once the decision lands.
  await waitFor(() => expect(screen.getByTestId("probe-approval").textContent).toBe("none"));
  await waitFor(() => expect(screen.queryByTestId("approval-card")).not.toBeInTheDocument());
});

it("renders a MULTI-SELECT question card and carries selections in the response", async () => {
  const { sseRef, resolveCalls } = mountChat();

  // Wait until the session is active AND its event stream is open.
  await waitFor(() => expect(screen.getByTestId("probe-session").textContent).toBe(SESSION.id));
  await waitFor(() => expect(sseRef()).not.toBeNull());

  await act(async () => {
    sseRef()?.push({
      type: "approval.required",
      team_id: TEAM_A.id,
      session_id: SESSION.id,
      actions: [
        {
          name: "ask_operator",
          args: { question: "Which environments should I deploy to?", options: ["staging", "prod", "eu"] },
        },
      ],
      allowed_decisions: ["respond"],
    });
  });

  await waitFor(() => expect(screen.getByTestId("approval-options")).toBeInTheDocument());
  expect(screen.getByTestId("option-staging")).toBeInTheDocument();
  expect(screen.getByTestId("option-prod")).toBeInTheDocument();
  expect(screen.getByTestId("option-eu")).toBeInTheDocument();

  // Multi-select: pick staging + prod.
  fireEvent.click(screen.getByTestId("option-staging"));
  fireEvent.click(screen.getByTestId("option-prod"));
  expect(screen.getByTestId("option-staging")).toHaveAttribute("aria-pressed", "true");
  expect(screen.getByTestId("option-prod")).toHaveAttribute("aria-pressed", "true");
  expect(screen.getByTestId("option-eu")).toHaveAttribute("aria-pressed", "false");

  fireEvent.change(screen.getByTestId("approval-response"), {
    target: { value: "ship it" },
  });

  await act(async () => {
    fireEvent.click(screen.getByTestId("decision-respond"));
  });

  await waitFor(() => expect(resolveCalls.length).toBe(1));
  const body = resolveCalls[0];
  expect(body.decision).toBe("respond");
  expect(String(body.message)).toContain("ship it");
  expect(String(body.message)).toContain("options=staging,prod");
});