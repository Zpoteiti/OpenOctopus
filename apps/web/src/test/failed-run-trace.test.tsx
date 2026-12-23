import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { MessageBubble } from "../components/MessageBubble";
import { I18nProvider } from "../lib/i18n";
import type { Message } from "../lib/types";

function makeErrorMessage(detail: Record<string, unknown> | null): Message {
  return {
    id: "err-1",
    session_id: "sess-1",
    author_id: null,
    role: "system",
    kind: "system",
    content: "run failed: Error code: 402 - Insufficient balance: apikey status is overdue",
    tool_name: null,
    tool_call_id: null,
    detail,
    created_at: new Date().toISOString(),
  };
}

describe("MessageBubble failed-run work trace", () => {
  it("renders saved timeline above the error bubble", () => {
    render(
      <I18nProvider>
        <MessageBubble
          message={makeErrorMessage({
            error: true,
            timeline: [
              { kind: "reasoning", text: "Searching LLM leaderboards" },
              {
                kind: "tool_call",
                id: "tc-1",
                name: "web_search",
                args: { query: "kimi k3.2" },
                result: "ok",
                status: "done",
              },
            ],
          })}
        />
      </I18nProvider>,
    );

    const trace = screen.getByTestId("failed-run-trace");
    const errText = screen.getByText(/402 - Insufficient balance/);
    expect(trace.compareDocumentPosition(errText) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(trace.textContent).toContain("web_search");
  });

  it("renders saved work_trace above the error bubble when timeline is absent", () => {
    render(
      <I18nProvider>
        <MessageBubble
          message={makeErrorMessage({
            error: true,
            work_trace: [{ kind: "reasoning", text: "Halfway through research" }],
          })}
        />
      </I18nProvider>,
    );

    const trace = screen.getByTestId("failed-run-trace");
    const errText = screen.getByText(/402 - Insufficient balance/);
    expect(trace.compareDocumentPosition(errText) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("renders only the error bubble when no trace was saved", () => {
    render(
      <I18nProvider>
        <MessageBubble message={makeErrorMessage(null)} />
      </I18nProvider>,
    );

    expect(screen.queryByTestId("failed-run-trace")).not.toBeInTheDocument();
    expect(screen.getByText(/402 - Insufficient balance/)).toBeInTheDocument();
  });
});
