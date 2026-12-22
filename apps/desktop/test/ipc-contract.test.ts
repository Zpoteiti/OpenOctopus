/** IPC contract: unique channels + typed state shapes (renderer-safe surface). */

import { describe, expect, it } from "vitest";

import {
  IPC_CHANNELS,
  type AppState,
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
      expect(name).toMatch(/^(ovo|mcp):/);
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
});