/**
 * Chat desktop features: Co-Browser link interception, automatic active-tab
 * browser_context on send, and screenshot thumbnail lightbox for tool results.
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ChatView } from "../components/ChatView";
import { MessageBubble } from "../components/MessageBubble";
import type { CoBrowserStateOut, DesktopApi } from "../lib/desktop";
import type { Message, SendMessageOptions } from "../lib/types";
import {
  installFetchMock,
  jsonResponse,
  renderWithProviders,
  TEST_USER,
} from "./helpers";

function makeMessage(overrides: Partial<Message> = {}): Message {
  return {
    id: "m1",
    session_id: "s1",
    author_id: "u1",
    role: "assistant",
    kind: "message",
    content: "",
    tool_name: null,
    tool_call_id: null,
    detail: null,
    created_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

function makeCoBrowserState(overrides: Partial<CoBrowserStateOut> = {}): CoBrowserStateOut {
  return {
    visible: true,
    widthPercent: 40,
    takeover: "cooperative",
    takeoverReason: null,
    takeoverDetail: null,
    agentLabel: null,
    tabs: [
      {
        id: "tab-1",
        url: "https://example.com",
        title: "Example",
        active: true,
        loading: false,
        canGoBack: true,
        canGoForward: false,
      },
      {
        id: "tab-2",
        url: "https://other.example",
        title: "Other",
        active: false,
        loading: true,
        canGoBack: false,
        canGoForward: false,
      },
    ],
    ...overrides,
  };
}

function makeDesktopApi(overrides: Partial<DesktopApi> = {}): DesktopApi {
  return {
    cobrowserState: vi.fn(async () => makeCoBrowserState()),
    cobrowserTabOpen: vi.fn(async () => makeCoBrowserState()),
    cobrowserSetVisible: vi.fn(async () => makeCoBrowserState()),
    onDeviceStatus: vi.fn(() => () => undefined),
    ...overrides,
  } as unknown as DesktopApi;
}

beforeEach(() => {
  localStorage.clear();
  delete window.ovoDesktop;
});

afterEach(() => {
  delete window.ovoDesktop;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("ChatView desktop features", () => {
  it("opens http(s) markdown links in the Co-Browser on normal click and keeps modified clicks external", () => {
    const api = makeDesktopApi();
    window.ovoDesktop = api;
    const openSpy = vi.spyOn(window, "open").mockImplementation(() => null);

    render(
      <MessageBubble
        message={makeMessage({ content: "Read [Example](https://example.com/page)." })}
      />,
    );

    const link = screen.getByRole("link", { name: "Example" });
    fireEvent.click(link);

    expect(api.cobrowserTabOpen).toHaveBeenCalledWith("https://example.com/page");
    expect(api.cobrowserSetVisible).toHaveBeenCalledWith(true);

    vi.mocked(api.cobrowserTabOpen).mockClear();
    vi.mocked(api.cobrowserSetVisible).mockClear();

    fireEvent.click(link, { ctrlKey: true });
    expect(api.cobrowserTabOpen).not.toHaveBeenCalled();
    expect(api.cobrowserSetVisible).not.toHaveBeenCalled();
    expect(openSpy).toHaveBeenCalledWith(
      "https://example.com/page",
      "_blank",
      "noopener,noreferrer",
    );
  });

  it("attaches sanitized active-tab browser_context right before sending", async () => {
    const api = makeDesktopApi();
    window.ovoDesktop = api;
    installFetchMock((url) => {
      if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
      if (url.endsWith("/teams")) return jsonResponse([]);
      return null;
    });
    const onSend = vi.fn(async (_content: string, _options?: SendMessageOptions) => true);

    renderWithProviders(
      <ChatView
        messages={[]}
        streaming={{ active: false, text: "" }}
        approval={null}
        onSend={onSend}
        onDecision={() => undefined}
      />,
    );

    fireEvent.change(screen.getByTestId("chat-composer"), {
      target: { value: "Summarize this page" },
    });
    fireEvent.click(screen.getByTestId("chat-send"));

    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    const [content, options] = onSend.mock.calls[0];
    expect(content).toBe("Summarize this page");
    expect(options?.browser_context).toEqual({
      active_tab: {
        id: "tab-1",
        title: "Example",
        url: "https://example.com",
      },
      tabs: [
        { id: "tab-1", title: "Example", url: "https://example.com", active: true },
        { id: "tab-2", title: "Other", url: "https://other.example", active: false },
      ],
    });
  });

  it("renders tool-result screenshot thumbnails and opens a closable lightbox", () => {
    const dataUrl = "data:image/png;base64,iVBORw0KGgo=";
    render(
      <MessageBubble
        message={makeMessage({
          role: "tool",
          kind: "tool_result",
          content: "Captured screenshot",
          detail: {
            images: [
              { mime: "image/png", dataUrl, title: "Page screenshot", url: "https://example.com" },
              { mime: "text/html", dataUrl: "data:text/html,<script>alert(1)</script>" },
            ],
          },
        })}
      />,
    );

    const thumb = screen.getByTestId("tool-result-image-0");
    expect(screen.queryByTestId("tool-result-image-1")).toBeNull();
    expect(thumb.querySelector("img")?.getAttribute("src")).toBe(dataUrl);

    fireEvent.click(thumb);
    const lightbox = screen.getByTestId("image-lightbox");
    expect(lightbox).toBeInTheDocument();
    expect(lightbox.querySelector("img")?.getAttribute("src")).toBe(dataUrl);

    // Backdrop click closes.
    fireEvent.click(lightbox);
    expect(screen.queryByTestId("image-lightbox")).toBeNull();

    // Re-open and close with Escape.
    fireEvent.click(thumb);
    expect(screen.getByTestId("image-lightbox")).toBeInTheDocument();
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByTestId("image-lightbox")).toBeNull();
  });
});
