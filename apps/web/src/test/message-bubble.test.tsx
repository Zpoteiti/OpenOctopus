/** QA P1-2 regression: user message bubbles render their text content. */

import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";

import { MessageBubble } from "../components/MessageBubble";
import type { Message } from "../lib/types";

function makeMessage(overrides: Partial<Message>): Message {
  return {
    id: "m1",
    session_id: "s1",
    author_id: "u1",
    role: "user",
    kind: "message",
    content: "",
    tool_name: null,
    tool_call_id: null,
    detail: null,
    created_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

it("renders the user's own text inside the bubble (QA P1-2)", () => {
  render(
    <MessageBubble message={makeMessage({ role: "user", content: "What is 2+2?" })} />,
  );
  const bubble = screen.getByTestId("bubble-m1");
  expect(bubble).toHaveAttribute("data-role", "user");
  // The regression: the user branch rendered NO children (empty teal pill).
  expect(bubble.textContent).toContain("What is 2+2?");
});

it("renders assistant markdown as HTML", () => {
  render(
    <MessageBubble message={makeMessage({ role: "assistant", content: "**bold** text" })} />,
  );
  expect(screen.getByTestId("bubble-m1").innerHTML).toContain("<strong>");
});

it("renders multi-line user content with whitespace preserved", () => {
  render(
    <MessageBubble message={makeMessage({ role: "user", content: "line one\nline two" })} />,
  );
  expect(screen.getByTestId("bubble-m1").textContent).toBe("line one\nline two");
});