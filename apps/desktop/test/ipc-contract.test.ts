/** IPC contract: unique channels + typed state shapes (renderer-safe surface). */

import { describe, expect, it } from "vitest";

import {
  IPC_CHANNELS,
  type AppState,
  type CoBrowserBounds,
  type CoBrowserContextPayload,
  type CoBrowserPickedElement,
  type CoBrowserState,
  type CoBrowserStatusEvent,
  type CoBrowserTabInfo,
  type CookieImportClearResult,
  type CookieImportDiscoverResult,
  type CookieImportEncryptionStats,
  type CookieImportProfileInfo,
  type CookieImportRunResult,
  type DevicePairPayload,
  type DeviceServerPayload,
  type DeviceState,
  type DeviceStatusEvent,
  type LaunchAtLoginState,
  type LocalMcpAuthResult,
  type LocalMcpListResult,
  type LocalMcpServerSummary,
} from "../src/shared/ipc-contract";

describe("IPC contract", () => {
  it("every channel name is unique and namespaced", () => {
    const names = Object.values(IPC_CHANNELS);
    expect(new Set(names).size).toBe(names.length);
    for (const name of names) {
      expect(name).toMatch(/^(ovo|mcp|desktop-control):/);
    }
  });

  it("state shapes are structurally complete (compile-time contract)", () => {
    const state: DeviceState = {
      status: "online",
      deviceName: "macbook-pro",
      deviceId: "uuid",
      teamId: "uuid",
      serverUrl: "http://127.0.0.1:8090",
      paired: true,
    };
    expect(state.paired).toBe(true);

    const appState: AppState = { version: "0.1.0", platform: "linux", webDist: "/app/web-dist" };
    expect(appState.webDist).toBe("/app/web-dist");

    const pair: DevicePairPayload = { code: "ABCD1234" };
    expect(pair.code).toBe("ABCD1234");

    const server: DeviceServerPayload = { serverUrl: "http://x", token: "t" };
    expect(server.token).toBe("t");

    const event: DeviceStatusEvent = { status: "reconnecting", detail: "retry in 500ms" };
    expect(event.detail).toContain("retry");

    const launch: LaunchAtLoginState = { enabled: true };
    expect(launch.enabled).toBe(true);

    expect(IPC_CHANNELS.appGetLaunchAtLogin).toBe("ovo:app:get-launch-at-login");
    expect(IPC_CHANNELS.appSetLaunchAtLogin).toBe("ovo:app:set-launch-at-login");
  });

  it("exposes extended co-browser channels and typed shapes", () => {
    expect(IPC_CHANNELS.cobrowserGetState).toBe("ovo:cobrowser:get-state");
    expect(IPC_CHANNELS.cobrowserTakeover).toBe("ovo:cobrowser:takeover");
    expect(IPC_CHANNELS.cobrowserHandBack).toBe("ovo:cobrowser:hand-back");
    expect(IPC_CHANNELS.cobrowserSetVisible).toBe("ovo:cobrowser:set-visible");
    expect(IPC_CHANNELS.cobrowserSetWidth).toBe("ovo:cobrowser:set-width");
    expect(IPC_CHANNELS.cobrowserSetBounds).toBe("ovo:cobrowser:set-bounds");
    expect(IPC_CHANNELS.cobrowserNavigate).toBe("ovo:cobrowser:navigate");
    expect(IPC_CHANNELS.cobrowserGoBack).toBe("ovo:cobrowser:go-back");
    expect(IPC_CHANNELS.cobrowserGoForward).toBe("ovo:cobrowser:go-forward");
    expect(IPC_CHANNELS.cobrowserReload).toBe("ovo:cobrowser:reload");
    expect(IPC_CHANNELS.cobrowserTabOpen).toBe("ovo:cobrowser:tab-open");
    expect(IPC_CHANNELS.cobrowserTabActivate).toBe("ovo:cobrowser:tab-activate");
    expect(IPC_CHANNELS.cobrowserTabClose).toBe("ovo:cobrowser:tab-close");
    expect(IPC_CHANNELS.cobrowserOpenExternal).toBe("ovo:cobrowser:open-external");
    expect(IPC_CHANNELS.cobrowserSendContext).toBe("ovo:cobrowser:send-context");
    expect(IPC_CHANNELS.cobrowserStatusChanged).toBe("ovo:cobrowser:status-changed");
    expect(IPC_CHANNELS.cobrowserContextToChat).toBe("ovo:cobrowser:context-to-chat");
    expect(IPC_CHANNELS.cobrowserInspectStart).toBe("ovo:cobrowser:inspect-start");
    expect(IPC_CHANNELS.cobrowserInspectCancel).toBe("ovo:cobrowser:inspect-cancel");
    expect(IPC_CHANNELS.cobrowserInspectClear).toBe("ovo:cobrowser:inspect-clear");
    expect(IPC_CHANNELS.cobrowserElementPicked).toBe("ovo:cobrowser:element-picked");

    const tab: CoBrowserTabInfo = {
      id: "tab-1",
      url: "https://example.com",
      title: "Example",
      active: true,
      loading: false,
      canGoBack: false,
      canGoForward: false,
    };
    const bounds: CoBrowserBounds = { x: 10, y: 20, width: 400, height: 600 };
    expect(bounds.width).toBe(400);

    const state: CoBrowserState = {
      visible: true,
      widthPercent: 40,
      takeover: "human_takeover",
      takeoverReason: "captcha",
      takeoverDetail: "solve the challenge",
      agentLabel: "正在点击「Sign in」",
      tabs: [tab],
    };
    expect(state.tabs[0]?.id).toBe("tab-1");

    const status: CoBrowserStatusEvent = {
      visible: true,
      widthPercent: 40,
      takeover: state.takeover,
      takeoverReason: state.takeoverReason,
      takeoverDetail: state.takeoverDetail,
      agentLabel: state.agentLabel,
      tabs: state.tabs,
    };
    expect(status.tabs).toHaveLength(1);

    const context: CoBrowserContextPayload = {
      kind: "selection",
      url: "https://example.com",
      title: "Example",
      text: "selected text",
    };
    expect(context.kind).toBe("selection");

    const elementContext: CoBrowserContextPayload = {
      kind: "element",
      url: "https://example.com",
      title: "Example",
      text: "",
      eref: "@e1",
      selector: "#signin",
      comment: "Please sign in here",
    };
    expect(elementContext.eref).toBe("@e1");

    const picked: CoBrowserPickedElement = {
      tabId: "tab-1",
      eref: "@e1",
      backendNodeId: 42,
      selector: "button#signin",
      tagName: "button",
      label: "button · Sign in",
      role: "button",
      name: "Sign in",
      textSnippet: "Sign in",
      url: "https://example.com/login",
      title: "Example",
      rect: { x: 0, y: 0, width: 120, height: 40 },
    };
    const inspecting: CoBrowserStatusEvent = {
      ...status,
      inspectActive: true,
    };
    expect(inspecting.inspectActive).toBe(true);
    // Optional by default: existing producers stay valid without it.
    expect(status.inspectActive).toBeUndefined();
    expect(picked.backendNodeId).toBe(42);
  });

  it("exposes local MCP IPC channels and typed result shapes", () => {
    expect(IPC_CHANNELS.mcpList).toBe("mcp:list");
    expect(IPC_CHANNELS.mcpReload).toBe("mcp:reload");
    expect(IPC_CHANNELS.mcpAuth).toBe("mcp:auth");

    const server: LocalMcpServerSummary = {
      name: "alpha",
      transport: "stdio",
      status: "connected",
      toolCount: 1,
      tools: [
        {
          name: "echo_text",
          qualified_name: "alpha__echo_text",
          description: "Echo text.",
          inputSchema: { type: "object", properties: { text: { type: "string" } } },
        },
      ],
    };
    const list: LocalMcpListResult = {
      configPath: "/home/ovo/.openoctopus/mcp.json",
      warnings: [],
      servers: [server],
    };
    expect(list.servers[0]?.tools[0]?.qualified_name).toBe("alpha__echo_text");

    const auth: LocalMcpAuthResult = {
      ok: true,
      status: "connected",
      tools: ["echo_text"],
      authUrl: "https://auth.example.com/authorize",
    };
    expect(auth.ok).toBe(true);
  });

  it("exposes selective cookie import channels and value-free result shapes", () => {
    expect(IPC_CHANNELS.cobrowserImportDiscover).toBe("ovo:cobrowser:import-discover");
    expect(IPC_CHANNELS.cobrowserImportCookies).toBe("ovo:cobrowser:import-cookies");
    expect(IPC_CHANNELS.cobrowserImportClear).toBe("ovo:cobrowser:import-clear");

    const encryption: CookieImportEncryptionStats = {
      plain: 2,
      v10: 3,
      v11: 1,
      v20: 0,
    };
    const profile: CookieImportProfileInfo = {
      id: "chrome:Default",
      browserId: "chrome",
      browserName: "Google Chrome",
      profileDir: "/home/ovo/.config/google-chrome/Default",
      profileName: "Person 1",
      cookieCount: 6,
      domains: [{ domain: "example.com", count: 6 }],
      encryption,
      importable: true,
    };
    const discover: CookieImportDiscoverResult = {
      profiles: [profile],
      imported: {
        domains: ["example.com"],
        importedAt: "2026-01-01T00:00:00.000Z",
        count: 2,
      },
    };
    expect(discover.profiles[0]?.domains[0]?.domain).toBe("example.com");

    const run: CookieImportRunResult = {
      ok: true,
      imported: 2,
      skipped: 1,
      skippedExpired: 0,
      skippedV20: 1,
      failed: 0,
      importedDomains: ["example.com"],
    };
    expect(run.importedDomains).toEqual(["example.com"]);
    expect(JSON.stringify(run)).not.toContain("value");

    const clear: CookieImportClearResult = { ok: true, removed: 2 };
    expect(clear.removed).toBe(2);
  });

  it("exposes local desktop-control channels, event and state shape", () => {
    expect(IPC_CHANNELS.desktopControlGetState).toBe("ovo:desktop-control:get-state");
    expect(IPC_CHANNELS.desktopControlSetConfig).toBe("ovo:desktop-control:set-config");
    expect(IPC_CHANNELS.desktopControlStop).toBe("ovo:desktop-control:stop");
    expect(IPC_CHANNELS.desktopControlShowOverlay).toBe("ovo:desktop-control:show-overlay");
    expect(IPC_CHANNELS.desktopControlHideOverlay).toBe("ovo:desktop-control:hide-overlay");
    expect(IPC_CHANNELS.desktopControlStateChanged).toBe("desktop-control:state-changed");

    const state = {
      allowScreen: false,
      allowInput: false,
      gameGuardEnabled: true,
      confirmExecLocally: false,
      confirmExecPolicyLocked: false,
      active: false,
      pausedByHuman: false,
      pausedReason: null,
      lastAction: null,
      platformNote: "Esc double-press stops automation",
    };
    expect(state.allowScreen).toBe(false);
    expect(state.gameGuardEnabled).toBe(true);
  });
});
