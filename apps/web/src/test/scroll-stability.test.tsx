/**
 * Scroll stability (v1 lessons): synchronous wheel-up intent capture, pinned
 * auto-scroll, no flicker on manual scroll-up, stable keys / memoised bubbles.
 */

import { fireEvent, screen } from "@testing-library/react";
import { beforeEach, expect, it } from "vitest";

import { ChatView } from "../components/ChatView";
import { renderWithProviders } from "./helpers";

interface TestMessage {
  id: string;
  role: string;
  kind: string;
  content: string;
  detail: Record<string, unknown> | null;
}

function makeMessages(count: number): TestMessage[] {
  return Array.from({ length: count }, (_, index) => ({
    id: `m${index + 1}`,
    role: index % 2 === 0 ? "user" : "assistant",
    kind: "message",
    content: `message ${index + 1}`,
    detail: null,
  }));
}

function chatView(messages: TestMessage[]) {
  return (
    <ChatView
      messages={messages}
      streaming={{ active: false, text: "" }}
      approval={null}
      onSend={() => undefined}
      onDecision={() => undefined}
    />
  );
}

function defineMetrics(element: HTMLElement, scrollHeight: number, clientHeight: number) {
  Object.defineProperty(element, "scrollHeight", { value: scrollHeight, configurable: true });
  Object.defineProperty(element, "clientHeight", { value: clientHeight, configurable: true });
}

beforeEach(() => {
  localStorage.clear();
});

it("follows the bottom while pinned, releases on wheel-up, re-pins near the bottom", () => {
  const { rerenderWith } = renderWithProviders(chatView(makeMessages(5)));

  const scroller = screen.getByTestId("chat-scroll");
  defineMetrics(scroller, 2000, 500);

  // Pinned by default: new content scrolls to the bottom.
  rerenderWith(chatView(makeMessages(6)));
  expect(scroller.scrollTop).toBe(2000);

  // SYNCHRONOUS wheel-up intent capture: reading history releases the pin.
  fireEvent.wheel(scroller, { deltaY: -100 });
  scroller.scrollTop = 1000;

  // New tokens arrive while reading: NO yank back to the bottom (no flicker).
  rerenderWith(chatView(makeMessages(7)));
  expect(scroller.scrollTop).toBe(1000);

  // Scrolling back near the bottom re-pins; new content follows again.
  scroller.scrollTop = 1460; // distance = 2000-1460-500 = 40 <= threshold 48
  fireEvent.scroll(scroller);
  rerenderWith(chatView(makeMessages(8)));
  expect(scroller.scrollTop).toBe(2000);
});

it("keeps bubble DOM nodes stable across rerenders (stable keys + memo)", () => {
  const { rerenderWith } = renderWithProviders(chatView(makeMessages(5)));

  const before = screen.getByTestId("bubble-m1");
  const beforeLast = screen.getByTestId("bubble-m5");

  // Rerender with the SAME messages (new array identity, same keys/props).
  rerenderWith(chatView(makeMessages(5)));

  // Memoised bubbles were NOT remounted: identical DOM nodes.
  expect(screen.getByTestId("bubble-m1")).toBe(before);
  expect(screen.getByTestId("bubble-m5")).toBe(beforeLast);
});