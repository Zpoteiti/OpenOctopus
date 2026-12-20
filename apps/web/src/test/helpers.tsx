/** Shared test harness: fetch router mock, SSE stream factory, provider wrapper. */

import { render, type RenderResult } from "@testing-library/react";
import { vi } from "vitest";
import type { ReactElement } from "react";

import { I18nProvider } from "../lib/i18n";
import { ThemeProvider } from "../lib/theme";
import { AuthProvider } from "../state/auth";
import { TeamsProvider } from "../state/teams";

export interface SseHandle {
  response: Response;
  push: (frame: Record<string, unknown>) => void;
  close: () => void;
}

export type FetchHandler = (
  url: string,
  init?: RequestInit,
) => Response | SseHandle | null;

export interface FetchCall {
  method: string;
  url: string;
}

export function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

export function makeSse(): SseHandle {
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  const stream = new ReadableStream<Uint8Array>({
    start(c) {
      controller = c;
    },
  });
  const encoder = new TextEncoder();
  return {
    response: new Response(stream, {
      status: 200,
      headers: { "Content-Type": "text/event-stream" },
    }),
    push(frame: Record<string, unknown>) {
      controller.enqueue(encoder.encode(`data: ${JSON.stringify(frame)}\n\n`));
    },
    close() {
      try {
        controller.close();
      } catch {
        // already closed
      }
    },
  };
}

/** Install a URL-pattern fetch router; returns the recorded calls. */
export function installFetchMock(...handlers: FetchHandler[]): {
  calls: FetchCall[];
  callsTo: (substring: string) => FetchCall[];
} {
  const calls: FetchCall[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: unknown, init?: RequestInit) => {
      const url = typeof input === "string" ? input : String((input as { url?: string })?.url ?? input);
      const method = init?.method ?? "GET";
      calls.push({ method, url });
      for (const handler of handlers) {
        const result = handler(url, init);
        if (result) return result;
      }
      return jsonResponse({});
    }),
  );
  return {
    calls,
    callsTo: (substring: string) =>
      calls.filter((call) => call.url.includes(substring)),
  };
}

export function renderWithProviders(ui: ReactElement): RenderResult & {
  rerenderWith: (next: ReactElement) => void;
} {
  localStorage.setItem("ovo-token", "test-token");
  const wrap = (element: ReactElement) => (
    <ThemeProvider>
      <I18nProvider>
        <AuthProvider>
          <TeamsProvider>{element}</TeamsProvider>
        </AuthProvider>
      </I18nProvider>
    </ThemeProvider>
  );
  const result = render(wrap(ui));
  return { ...result, rerenderWith: (next: ReactElement) => result.rerender(wrap(next)) };
}

export const TEST_USER = {
  id: "user-1",
  email: "test@ovo.dev",
  display_name: "Test User",
  is_platform_admin: false,
};

export const TEAM_PERSONAL = {
  id: "team-personal",
  name: "Personal Space",
  slug: "personal",
  is_personal: true,
  allow_member_byok: true,
  permission_mode: "request_review",
  created_at: "2026-01-01T00:00:00Z",
};

export const TEAM_A = {
  ...TEAM_PERSONAL,
  id: "team-a",
  name: "Team Alpha",
  slug: "alpha",
  is_personal: false,
};

export const TEAM_B = {
  ...TEAM_A,
  id: "team-b",
  name: "Team Beta",
  slug: "beta",
};