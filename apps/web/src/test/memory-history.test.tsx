/**
 * Step 5 Wave 5B Item 13: Memory version history & rollback UI.
 * - The version list loads with the document and toggles open/closed.
 * - The current version is badged and its restore button is disabled.
 * - Restore confirms, calls the API, reloads document + history, and
 *   surfaces API errors without touching the editor.
 */

import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { MemoryPage } from "../pages/MemoryPage";
import {
  installFetchMock,
  jsonResponse,
  renderWithProviders,
  TEAM_A,
  TEST_USER,
} from "./helpers";

const doc = (version: number, content: string, created: string) => ({
  document_key: "SOUL.md",
  version,
  content,
  item_id: `item-${version}`,
  created_at: created,
});

const V1 = doc(1, "first brain dump", "2026-01-01T00:00:00Z");
const V2 = doc(2, "second version", "2026-01-02T00:00:00Z");
const V3 = doc(3, "current head version", "2026-01-03T00:00:00Z");

/** Server-side restore semantics: a NEW head version (v4) copies v2's content. */
const RESTORED = { ...V2, version: 4, item_id: "item-4", created_at: "2026-01-04T00:00:00Z" };

interface MemoryMockState {
  head: Record<string, unknown>;
  versions: Array<Record<string, unknown>>;
  restoreResponse?: Response;
}

/** Stateful memory mocks; the POST restore mutates `live` like the server does. */
function installMemoryMocks(state: Partial<MemoryMockState> = {}) {
  const live: MemoryMockState = {
    head: state.head ?? V3,
    versions: state.versions ?? [V3, V2, V1],
    restoreResponse: state.restoreResponse,
  };
  return installFetchMock((url, init) => {
    const method = init?.method ?? "GET";
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_A]);
    if (url.endsWith(`/teams/${TEAM_A.id}/memory/documents/SOUL.md/history`)) {
      return jsonResponse({ document_key: "SOUL.md", versions: live.versions });
    }
    if (url.endsWith(`/teams/${TEAM_A.id}/memory/documents/SOUL.md`)) {
      return jsonResponse(live.head);
    }
    if (url.includes("/memory/documents/SOUL.md/restore/") && method === "POST") {
      if (live.restoreResponse) return live.restoreResponse;
      // Server semantics: a restore mints a NEW head version copying the target.
      live.head = RESTORED;
      live.versions = [RESTORED, ...live.versions];
      return jsonResponse(RESTORED);
    }
    if (url.endsWith(`/teams/${TEAM_A.id}/memory/items`)) return jsonResponse([]);
    return null;
  });
}

beforeEach(() => {
  localStorage.clear();
  localStorage.setItem("ovo-active-team", TEAM_A.id);
});

it("expands a compact version list with a current badge and disabled HEAD restore", async () => {
  installMemoryMocks();

  renderWithProviders(<MemoryPage />);

  await waitFor(() => expect(screen.getByTestId("memory-history-toggle")).toBeInTheDocument());

  // History loads eagerly but the list stays collapsed by default.
  expect(screen.queryByTestId("memory-history-list")).toBeNull();

  fireEvent.click(screen.getByTestId("memory-history-toggle"));

  await waitFor(() => expect(screen.getByTestId("memory-history-list")).toBeInTheDocument());
  // Every version is listed with its own restore button (wait for the async load).
  await waitFor(() => expect(screen.getByTestId("memory-restore-v3")).toBeInTheDocument());
  expect(screen.getByTestId("memory-restore-v2")).toBeInTheDocument();
  expect(screen.getByTestId("memory-restore-v1")).toBeInTheDocument();
  // HEAD (v3) carries the current badge and a disabled restore button.
  expect(screen.getByText("Current")).toBeInTheDocument();
  expect(screen.getByTestId("memory-restore-v3")).toBeDisabled();
  expect(screen.getByTestId("memory-restore-v2")).toBeEnabled();
  // Content previews are rendered for each version (scoped to the list —
  // the editor textarea repeats the head content).
  const list = within(screen.getByTestId("memory-history-list"));
  expect(list.getByText("current head version")).toBeInTheDocument();
  expect(list.getByText("second version")).toBeInTheDocument();
  expect(list.getByText("first brain dump")).toBeInTheDocument();
});

it("restore confirms, calls the API, then reloads document and history", async () => {
  const mock = installMemoryMocks();
  const confirmSpy = vi.fn(() => true);
  window.confirm = confirmSpy;

  renderWithProviders(<MemoryPage />);
  await waitFor(() => expect(screen.getByTestId("memory-history-toggle")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("memory-history-toggle"));
  await waitFor(() => expect(screen.getByTestId("memory-restore-v2")).toBeInTheDocument());

  fireEvent.click(screen.getByTestId("memory-restore-v2"));

  // The destructive action is gated by the restoreConfirm copy.
  await waitFor(() =>
    expect(confirmSpy).toHaveBeenCalledWith(
      "Restore this version? A new version will be created with its content.",
    ),
  );
  // Exactly one POST to the target version's restore endpoint.
  expect(mock.callsTo("/memory/documents/SOUL.md/restore/2")).toHaveLength(1);
  expect(
    mock.callsTo("/memory/documents/SOUL.md/restore/2")[0].method,
  ).toBe("POST");

  // Document + history reload: HEAD moves to the restored content (v4).
  await waitFor(() => expect(screen.getByTestId("memory-editor")).toHaveValue("second version"));
  await waitFor(() => expect(screen.getByTestId("memory-restore-v4")).toBeInTheDocument());
  expect(screen.getByTestId("memory-restore-v4")).toBeDisabled();
  // The previously-current v3 is now restorable.
  expect(screen.getByTestId("memory-restore-v3")).toBeEnabled();
  // History was fetched again (initial load + post-restore refresh).
  expect(mock.callsTo("/memory/documents/SOUL.md/history").length).toBeGreaterThanOrEqual(2);
});

it("restore failure surfaces the server error and leaves the editor untouched", async () => {
  installMemoryMocks({ restoreResponse: jsonResponse({ detail: "version not found" }, 404) });
  window.confirm = vi.fn(() => true);

  renderWithProviders(<MemoryPage />);
  await waitFor(() => expect(screen.getByTestId("memory-history-toggle")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("memory-history-toggle"));
  await waitFor(() => expect(screen.getByTestId("memory-restore-v2")).toBeInTheDocument());

  fireEvent.click(screen.getByTestId("memory-restore-v2"));

  await waitFor(() => expect(screen.getByText("version not found")).toBeInTheDocument());
  // The editor keeps showing the untouched head version.
  expect(screen.getByTestId("memory-editor")).toHaveValue("current head version");
});

it("shows the empty state when the document has no versions", async () => {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_A]);
    if (url.endsWith(`/teams/${TEAM_A.id}/memory/documents/SOUL.md/history`)) {
      return jsonResponse({ document_key: "SOUL.md", versions: [] });
    }
    if (url.endsWith(`/teams/${TEAM_A.id}/memory/documents/SOUL.md`)) {
      return jsonResponse({ detail: "document not found" }, 404);
    }
    if (url.endsWith(`/teams/${TEAM_A.id}/memory/items`)) return jsonResponse([]);
    return null;
  });

  renderWithProviders(<MemoryPage />);
  await waitFor(() => expect(screen.getByTestId("memory-history-toggle")).toBeInTheDocument());

  fireEvent.click(screen.getByTestId("memory-history-toggle"));

  await waitFor(() => expect(screen.getByText("No version history yet")).toBeInTheDocument());
});