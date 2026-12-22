/**
 * v2.2 UI polish regressions:
 * - Updated slogan ("Merging all input boxes into one")
 * - Collapsed sidebar hides group headings
 * - Unverified email banner hidden when email_enabled=false, shown when true
 * - ChannelManager (personalOnly) real WeChat iLink QR flow + disconnect
 * - DevicesPage auto-mints pairing code (no literal <CODE>) + manual paste box
 * - WorkspacePage auto-selects default workspace + mkdir + drag/drop + context menu
 * - MemoryPage expanded SOUL.md has no duplicate visible SOUL.md label
 * - McpPage device scope uses paired device dropdown
 * - OrganizationsPage 0-org empty card embeds Create & Join
 * - ObservabilityPage hides Org total on personal team & localizes headers
 */

import { fireEvent, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";

import { ChannelManager } from "../components/ChannelManager";
import { Layout } from "../components/Layout";
import { DevicesPage } from "../pages/DevicesPage";
import { McpPage } from "../pages/McpPage";
import { MemoryPage } from "../pages/MemoryPage";
import { ObservabilityPage } from "../pages/ObservabilityPage";
import { OrganizationsPage } from "../pages/OrganizationsPage";
import { WorkspacePage } from "../pages/WorkspacePage";
import { ChatProvider } from "../state/chat";
import {
  installFetchMock,
  jsonResponse,
  renderWithProviders,
  TEAM_PERSONAL,
  TEST_USER,
} from "./helpers";

beforeEach(() => {
  localStorage.clear();
  vi.restoreAllMocks();
});

it("shows the slogan, hides collapsed group labels, and gates the unverified banner on email_enabled", async () => {
  let emailEnabled = false;
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) {
      return jsonResponse({ ...TEST_USER, email_verified: false });
    }
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.endsWith("/auth/oauth/providers")) {
      return jsonResponse({ providers: [], email_enabled: emailEnabled });
    }
    if (url.endsWith("/me/devices")) return jsonResponse([]);
    return null;
  });

  const first = renderWithProviders(
    <MemoryRouter initialEntries={["/chat"]}>
      <ChatProvider teamId={null}>
        <Layout>
          <div>body</div>
        </Layout>
      </ChatProvider>
    </MemoryRouter>,
  );

  await waitFor(() =>
    expect(screen.getByText("Merging all input boxes into one")).toBeInTheDocument(),
  );
  // email_enabled=false -> banner stays hidden even when email_verified=false.
  expect(screen.queryByTestId("email-unverified-banner")).toBeNull();

  // Collapsing hides group labels completely but keeps the exact same
  // zero-jump geometry: h-14 brand header, h-7 group slots, h-9 px-3 rows.
  expect(screen.getByText("Daily")).toBeInTheDocument();
  expect(screen.getByText("Platform & Connections")).toBeInTheDocument();
  const expandedSidebar = screen.getByTestId("sidebar");
  expect(expandedSidebar.className).toContain("w-60");
  const expandedHeaders = Array.from(
    document.querySelectorAll('[data-testid="sidebar-group-header"]'),
  );
  expect(expandedHeaders).toHaveLength(2);
  for (const header of expandedHeaders) expect(header.className).toContain("h-7");
  const brandHeader = screen.getByTestId("conversation-main");
  expect(brandHeader.className).toContain("h-16");
  expect(brandHeader.className).toContain("px-2");
  expect(brandHeader.className).toContain("py-2");
  const expandedLinks = Array.from(document.querySelectorAll("aside nav a"));
  expect(expandedLinks.length).toBeGreaterThan(0);
  for (const link of expandedLinks) {
    expect(link.className).toContain("h-9");
    expect(link.className).toContain("px-3");
    const iconBox = link.querySelector("span");
    expect(iconBox?.className ?? "").toContain("h-4");
    expect(iconBox?.className ?? "").toContain("w-4");
  }

  fireEvent.click(screen.getByTestId("sidebar-collapse-toggle"));
  await waitFor(() => expect(screen.queryByText("Daily")).toBeNull());
  expect(screen.queryByText("Platform & Connections")).toBeNull();
  const collapsedSidebar = screen.getByTestId("sidebar");
  expect(collapsedSidebar.className).toContain("w-14");
  const collapsedHeaders = Array.from(
    document.querySelectorAll('[data-testid="sidebar-group-header"]'),
  );
  expect(collapsedHeaders).toHaveLength(2);
  for (const header of collapsedHeaders) {
    expect(header.className).toContain("h-7");
    expect(header.querySelector("hr")).not.toBeNull();
  }
  expect(screen.getByTestId("conversation-main").className).toContain("h-16");
  const collapsedNavLinks = Array.from(document.querySelectorAll("aside nav a"));
  expect(collapsedNavLinks.length).toBeGreaterThan(0);
  for (const link of collapsedNavLinks) {
    expect(link.className).toContain("h-9");
    expect(link.className).toContain("px-3");
    const iconBox = link.querySelector("span");
    expect(iconBox?.className ?? "").toContain("h-4");
    expect(iconBox?.className ?? "").toContain("w-4");
    const svg = link.querySelector("svg");
    expect(svg?.getAttribute("class") ?? "").toContain("shrink-0");
  }
  first.unmount();

  // email_enabled=true -> banner displays.
  emailEnabled = true;
  renderWithProviders(
    <MemoryRouter initialEntries={["/chat"]}>
      <ChatProvider teamId={null}>
        <Layout>
          <div>body</div>
        </Layout>
      </ChatProvider>
    </MemoryRouter>,
  );
  await waitFor(() => expect(screen.getByTestId("email-unverified-banner")).toBeInTheDocument());
});

it("ChannelManager personalOnly runs WeChat iLink QR start -> poll confirmed -> disconnect", async () => {
  const calls: string[] = [];
  installFetchMock((url, init) => {
    const method = init?.method ?? "GET";
    calls.push(`${method} ${url}`);
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/channels/wechat/personal") && method === "GET") {
      return jsonResponse({ status: "disconnected" });
    }
    if (url.endsWith("/channels/wechat/personal/qr") && method === "POST") {
      return jsonResponse({
        session_id: "qr-1",
        qrcode_data_uri: "data:image/svg+xml;utf8,%3Csvg%3E%3C/svg%3E",
        qrcode_url: "https://ilinkai.weixin.qq.com/qr/1",
        expires_at: "2099-01-01T00:00:00Z",
      });
    }
    if (url.endsWith("/channels/wechat/personal/qr/qr-1") && method === "GET") {
      return jsonResponse({
        status: "confirmed",
        connection: { status: "connected", ilink_user_id: "wx-demo-1" },
      });
    }
    if (url.endsWith("/channels/wechat/personal") && method === "DELETE") {
      return new Response(null, { status: 204 });
    }
    return null;
  });

  renderWithProviders(
    <ChannelManager
      teamId={TEAM_PERSONAL.id}
      channels={[]}
      onChanged={async () => undefined}
      personalOnly
    />,
  );

  await waitFor(() => expect(screen.getByTestId("wechat-qr-start")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("wechat-qr-start"));
  await waitFor(() => expect(screen.getByTestId("wechat-disconnect")).toBeInTheDocument());
  expect(screen.getByText("wx-demo-1")).toBeInTheDocument();

  fireEvent.click(screen.getByTestId("wechat-disconnect"));
  await waitFor(() => expect(screen.getByTestId("wechat-qr-start")).toBeInTheDocument());
  expect(calls.some((entry) => entry.startsWith("DELETE ") && entry.endsWith("/channels/wechat/personal"))).toBe(true);
});

it("DevicesPage auto-mints a pairing code, refreshes inline, and exposes manual paste details", async () => {
  let codeCounter = 0;
  installFetchMock((url, init) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.endsWith("/me/devices")) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/devices`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/devices/pairing-codes`) && init?.method === "POST") {
      codeCounter += 1;
      return jsonResponse({ code: `AUTO9${codeCounter}`, expires_at: "2099-01-01T00:00:00Z" }, 201);
    }
    return null;
  });

  renderWithProviders(<DevicesPage />);
  await waitFor(() => expect(screen.getByTestId("device-command").textContent).toContain("AUTO91"));
  expect(screen.getByTestId("device-command").textContent).not.toContain("<CODE>");
  expect(screen.getByTestId("devices-manual-paste")).toBeInTheDocument();
  expect(screen.getByTestId("devices-copy-server-url")).toBeInTheDocument();
  expect(screen.getByTestId("devices-copy-pairing-code")).toBeInTheDocument();
  expect(screen.getByTestId("devices-refresh-pairing-code")).toBeInTheDocument();

  fireEvent.click(screen.getByTestId("pairing-code-refresh"));
  await waitFor(() => expect(screen.getByTestId("pairing-code-value").textContent).toBe("AUTO92"));
  expect(codeCounter).toBe(2);
});

it("WorkspacePage auto-selects default workspace and supports mkdir, drag-drop, and context menu", async () => {
  vi.spyOn(window, "prompt").mockReturnValue("renamed.md");
  const mock = installFetchMock((url, init) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/devices`)) return jsonResponse([]);
    if (url.endsWith("/workspaces")) {
      return jsonResponse([
        {
          id: "ws-default",
          name: "my-work-space",
          owner_user_id: TEST_USER.id,
          org_id: null,
          s3_prefix: "workspaces/ws-default",
          is_default: true,
          effective_role: "owner",
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
          owner_name: "Test User",
          category: "personal",
        },
      ]);
    }
    if (url.endsWith("/workspaces/ws-default/files/mkdir") && init?.method === "POST") {
      return jsonResponse({ workspace_id: "ws-default", path: "docs", written: true });
    }
    if (url.includes("/workspaces/ws-default/files/upload") && init?.method === "POST") {
      return jsonResponse({ workspace_id: "ws-default", path: "drop.txt", written: true });
    }
    if (url.endsWith("/workspaces/ws-default/files/copy") && init?.method === "POST") {
      return jsonResponse({
        workspace_id: "ws-default",
        source_path: "a.md",
        destination_path: "a.md",
      });
    }
    if (url.endsWith("/workspaces/ws-default/files/move") && init?.method === "POST") {
      return jsonResponse({
        workspace_id: "ws-default",
        source_path: "a.md",
        destination_path: "renamed.md",
      });
    }
    if (url.includes("/workspaces/ws-default/files")) {
      return jsonResponse({
        workspace_id: "ws-default",
        path: "",
        entries: [
          { path: "a.md", is_dir: false, size: 12, modified_at: "2026-01-02T00:00:00Z" },
        ],
      });
    }
    return null;
  });

  renderWithProviders(<WorkspacePage />);

  // Auto-selected without clicking the tree.
  await waitFor(() => expect(screen.getByTestId("workspace-entry-a.md")).toBeInTheDocument());

  // + New folder.
  fireEvent.click(screen.getByTestId("workspace-new-folder-toggle"));
  fireEvent.change(screen.getByTestId("workspace-new-folder-name"), { target: { value: "docs" } });
  fireEvent.click(screen.getByTestId("workspace-new-folder-create"));
  await waitFor(() =>
    expect(mock.calls.some((c) => c.url.endsWith("/workspaces/ws-default/files/mkdir"))).toBe(true),
  );

  // Drag-and-drop upload.
  const file = new File(["hello"], "drop.txt", { type: "text/plain" });
  fireEvent.drop(screen.getByTestId("workspace-explorer-pane"), {
    dataTransfer: { files: [file] },
  });
  await waitFor(() =>
    expect(mock.calls.some((c) => c.url.includes("/workspaces/ws-default/files/upload"))).toBe(true),
  );

  // Right-click row -> Rename calls move.
  fireEvent.contextMenu(screen.getByTestId("workspace-entry-a.md"));
  await waitFor(() => expect(screen.getByTestId("workspace-context-menu")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("ctx-rename"));
  await waitFor(() =>
    expect(mock.calls.some((c) => c.url.endsWith("/workspaces/ws-default/files/move"))).toBe(true),
  );

  // Right-click row -> Copy -> right-click pane -> Paste calls copy.
  fireEvent.contextMenu(screen.getByTestId("workspace-entry-a.md"));
  fireEvent.click(screen.getByTestId("ctx-copy"));
  await waitFor(() => expect(screen.getByTestId("workspace-clipboard-chip")).toBeInTheDocument());
  fireEvent.contextMenu(screen.getByTestId("workspace-explorer-pane"));
  fireEvent.click(screen.getByTestId("ctx-paste"));
  await waitFor(() =>
    expect(mock.calls.some((c) => c.url.endsWith("/workspaces/ws-default/files/copy"))).toBe(true),
  );
});

it("MemoryPage expanded SOUL.md has no duplicate visible SOUL.md label", async () => {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.includes("/memory/documents/")) return jsonResponse({ detail: "not found" }, 404);
    if (url.includes("/memory/notes")) return jsonResponse([]);
    return null;
  });

  renderWithProviders(<MemoryPage />);
  await waitFor(() => expect(screen.getByTestId("memory-doc-SOUL.md")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("memory-doc-SOUL.md"));

  const editorLabel = document.querySelector('label[for="memory-editor"]');
  expect(editorLabel?.className).toContain("sr-only");
  expect(screen.getByTestId("memory-editor").getAttribute("placeholder")).toBe(
    "You are OvO, an OpenOctopus agent.",
  );
  expect(screen.getByText("Search guidance")).toBeInTheDocument();
  expect(screen.getByText("Add guidance")).toBeInTheDocument();
});

it("McpPage device scope uses a paired device select dropdown", async () => {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.includes("/mcp/servers")) return jsonResponse([]);
    if (url.endsWith("/me/devices")) {
      return jsonResponse([
        {
          id: "dev-xyz",
          team_id: TEAM_PERSONAL.id,
          user_id: TEST_USER.id,
          name: "xiaoshu",
          platform: "linux",
          allow_exec: true,
          allow_file_write: true,
          allow_web_fetch: true,
          allow_browser: false,
          last_seen_at: null,
          online: true,
        },
      ]);
    }
    return null;
  });

  renderWithProviders(<McpPage />);
  await waitFor(() => expect(screen.getByTestId("mcp-new-toggle")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("mcp-new-toggle"));
  fireEvent.change(screen.getByTestId("mcp-tier"), { target: { value: "device" } });

  await waitFor(() => {
    const select = screen.getByTestId("mcp-device-id");
    expect(select.tagName).toBe("SELECT");
    expect(select.textContent).toContain("xiaoshu");
  });
});

it("OrganizationsPage renders a centered create/join empty card when user has 0 orgs", async () => {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    return null;
  });

  renderWithProviders(<OrganizationsPage />);
  await waitFor(() => expect(screen.getByTestId("orgs-empty-card")).toBeInTheDocument());
  expect(screen.getByTestId("org-new-name")).toBeInTheDocument();
  expect(screen.getByTestId("org-join-code")).toBeInTheDocument();
});

it("ObservabilityPage hides Organization total on personal team and localizes headers", async () => {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.includes("/me/usage")) {
      return jsonResponse({
        self_funded: { calls: 0, total_tokens: 0, estimated_cost_usd: 0 },
        org_funded: { calls: 0, total_tokens: 0, estimated_cost_usd: 0 },
        trial: { calls: 0, total_tokens: 0, estimated_cost_usd: 0 },
        recent: [],
      });
    }
    return null;
  });

  renderWithProviders(<ObservabilityPage />);
  await waitFor(() => expect(screen.getByText("Provider / model")).toBeInTheDocument());
  expect(screen.getByText("Time")).toBeInTheDocument();
  expect(screen.queryByTestId("usage-org-total")).toBeNull();
});
