/**
 * PR #176 UX polish tests:
 * - DevicesPage: direct GitHub Release GUI downloads (Win/macOS/Linux) + Linux Headless CLI only.
 * - WorkspacePage: Drive-style search filter + collapsible Ask OvO Mini Chat drawer.
 * - SettingsPage: Claude-style structured Memory overview & quick-save input.
 */

import { fireEvent, screen, waitFor } from "@testing-library/react";
import { expect, it } from "vitest";

import { DevicesPage } from "../pages/DevicesPage";
import { SettingsPage } from "../pages/SettingsPage";
import { WorkspacePage } from "../pages/WorkspacePage";
import {
  installFetchMock,
  jsonResponse,
  renderWithProviders,
  TEAM_PERSONAL,
  TEST_USER,
} from "./helpers";

it("DevicesPage shows Desktop GUI release links and Linux headless CLI without Windows ps1 tab", async () => {
  installFetchMock((url, init) => {
    const method = init?.method ?? "GET";
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.endsWith("/me/devices")) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/devices`)) return jsonResponse([]);
    if (url.endsWith("/models/available")) return jsonResponse({ org: [], personal: [] });
    if (url.includes("/pairing-codes") && method === "POST") {
      return jsonResponse({
        code: "GUI123",
        expires_at: new Date(Date.now() + 600_000).toISOString(),
      });
    }
    return null;
  });

  renderWithProviders(<DevicesPage />);
  await waitFor(() =>
    expect(screen.getByTestId("device-desktop-downloads")).toBeInTheDocument(),
  );
  expect(screen.getByTestId("device-download-windows")).toHaveAttribute(
    "href",
    expect.stringContaining("https://github.com/Zpoteiti/OpenOctopus/releases"),
  );
  expect(screen.getByTestId("device-download-macos")).toBeInTheDocument();
  expect(screen.getByTestId("device-download-linux")).toBeInTheDocument();
  expect(screen.queryByTestId("device-os-windows")).toBeNull();
  await waitFor(() =>
    expect(screen.getByTestId("device-command").textContent).toContain("install.sh"),
  );
});

it("WorkspacePage toggles Ask OvO mini chat drawer and sends contextual prompt", async () => {
  let postedContent = "";
  installFetchMock((url, init) => {
    const method = init?.method ?? "GET";
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.endsWith("/workspaces")) {
      return jsonResponse([
        {
          id: "ws-1",
          name: "design-docs",
          org_id: null,
          is_default: true,
          effective_role: "owner",
        },
      ]);
    }
    if (url.includes("/workspaces/ws-1/files")) {
      return jsonResponse({ entries: [{ path: "brief.md", is_dir: false, size: 120 }] });
    }
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/devices`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/sessions`)) {
      return jsonResponse([{ id: "sess-1", title: "Main" }]);
    }
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/sessions/sess-1/messages`) && method === "POST") {
      const body = JSON.parse(String(init?.body ?? "{}")) as { content?: string };
      postedContent = body.content ?? "";
      return jsonResponse({ id: "m-1", role: "user", content: postedContent });
    }
    return null;
  });

  renderWithProviders(<WorkspacePage />);
  await waitFor(() =>
    expect(screen.getByTestId("workspace-mini-chat-toggle")).toBeInTheDocument(),
  );
  expect(screen.getByTestId("workspace-filter-input")).toBeInTheDocument();

  fireEvent.click(screen.getByTestId("workspace-mini-chat-toggle"));
  await waitFor(() => expect(screen.getByTestId("workspace-mini-chat")).toBeInTheDocument());

  fireEvent.change(screen.getByTestId("workspace-mini-chat-input"), {
    target: { value: "Summarize brief.md" },
  });
  fireEvent.click(screen.getByTestId("workspace-mini-chat-send"));

  await waitFor(() => expect(postedContent).toContain("[Workspace: design-docs]"));
  expect(postedContent).toContain("Summarize brief.md");
});

it("SettingsPage renders Claude-style Memory overview and saves quick memory notes", async () => {
  let savedNote = "";
  installFetchMock((url, init) => {
    const method = init?.method ?? "GET";
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/channels/connections`)) return jsonResponse([]);
    if (url.endsWith("/me/model-connections")) return jsonResponse([]);
    if (url.endsWith("/models/catalog")) return jsonResponse({ providers: [] });
    if (url.endsWith("/tokens")) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/memory/documents/MEMORY.md`)) {
      return jsonResponse({
        key: "MEMORY.md",
        content: "## Profile\n- Systems engineer\n## Preferences\n- Concise replies",
      });
    }
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/memory/items`) && method === "POST") {
      const body = JSON.parse(String(init?.body ?? "{}")) as { content?: string };
      savedNote = body.content ?? "";
      return jsonResponse({ id: "note-1", content: savedNote });
    }
    return null;
  });

  renderWithProviders(<SettingsPage />);
  await waitFor(() =>
    expect(screen.getByTestId("settings-section-memory")).toBeInTheDocument(),
  );
  await waitFor(() => expect(screen.getByText("Profile")).toBeInTheDocument());
  expect(screen.getByText("Preferences")).toBeInTheDocument();

  fireEvent.change(screen.getByTestId("settings-memory-quick-input"), {
    target: { value: "Prefer dark mode" },
  });
  fireEvent.click(screen.getByTestId("settings-memory-quick-save"));

  await waitFor(() => expect(savedNote).toBe("Prefer dark mode"));
});
