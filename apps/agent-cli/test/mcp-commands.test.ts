/** Local MCP CLI commands: mcp list/add/remove/auth + startCommand wiring. */

import { mkdtemp, rm, stat } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";

import {
  loadMcpConfig,
  saveMcpConfig,
  type DeviceAgentOptions,
  type DeviceAgentStatus,
  type DeviceMcpManager,
} from "@ovo/device-agent";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  mcpAddCommand,
  mcpAuthCommand,
  mcpListCommand,
  mcpRemoveCommand,
  startCommand,
  type AgentLike,
  type CommandDeps,
} from "../src/commands";
import { ConfigStore } from "../src/config";
import { main, parseArgs, renderHelp } from "../src/index";

class StoppingAgent implements AgentLike {
  status: DeviceAgentStatus = "idle";
  deviceId: string | null = "device-1";
  teamId: string | null = "team-1";
  deviceCredential: string | null = null;
  started = 0;
  stopped = 0;
  constructor(readonly options?: DeviceAgentOptions) {}
  async start(): Promise<void> {
    this.started += 1;
    this.status = "online";
    while (this.stopped === 0) {
      await new Promise((resolve) => setTimeout(resolve, 5));
    }
  }
  stop(): void {
    this.stopped += 1;
    this.status = "idle";
  }
  setPairingCode(): void {}
}

describe("agent-cli MCP commands", () => {
  let dir: string;
  let configPath: string;
  let logSpy: ReturnType<typeof vi.spyOn>;
  let errorSpy: ReturnType<typeof vi.spyOn>;

  beforeEach(async () => {
    dir = await mkdtemp(path.join(tmpdir(), "ovo-cli-mcp-"));
    configPath = path.join(dir, "nested", "mcp.json");
    logSpy = vi.spyOn(console, "log").mockImplementation(() => undefined);
    errorSpy = vi.spyOn(console, "error").mockImplementation(() => undefined);
  });

  afterEach(async () => {
    logSpy.mockRestore();
    errorSpy.mockRestore();
    await rm(dir, { recursive: true, force: true });
  });

  it("adds stdio and remote entries, validates, and saves 0o600", async () => {
    const bad1 = await mcpAddCommand({ name: "x", configPath });
    expect(bad1.ok).toBe(false);
    expect(bad1.error).toContain("--command");
    const bad2 = await mcpAddCommand({
      name: "x",
      command: "node",
      url: "https://example.com/mcp",
      configPath,
    });
    expect(bad2.ok).toBe(false);
    const bad3 = await mcpAddCommand({ name: "x", url: "not-a-url", configPath });
    expect(bad3.ok).toBe(false);
    const bad4 = await mcpAddCommand({
      name: "x",
      url: "https://example.com/mcp",
      transport: "websocket",
      configPath,
    });
    expect(bad4.ok).toBe(false);

    const added = await mcpAddCommand({
      name: "filesystem",
      command: "npx",
      args: ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"],
      env: { API_KEY: "super-secret-env" },
      cwd: "/tmp",
      configPath,
    });
    expect(added.ok).toBe(true);
    expect(added.configPath).toBe(configPath);
    expect(((await stat(configPath)).mode & 0o777)).toBe(0o600);

    const remote = await mcpAddCommand({
      name: "remote",
      url: "https://mcp.example.com/mcp",
      transport: "sse",
      oauth: true,
      configPath,
    });
    expect(remote.ok).toBe(true);
    const loaded = loadMcpConfig(configPath);
    expect(loaded.warnings).toEqual([]);
    expect(loaded.config.mcpServers.filesystem).toEqual({
      command: "npx",
      args: ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"],
      env: { API_KEY: "super-secret-env" },
      cwd: "/tmp",
    });
    expect(loaded.config.mcpServers.remote).toEqual({
      url: "https://mcp.example.com/mcp",
      transport: "sse",
      oauth: true,
    });
    // The result never carries the env secret.
    expect(JSON.stringify(added)).not.toContain("super-secret-env");
  });

  it("refuses to overwrite an unparseable mcp.json", async () => {
    const { mkdirSync, writeFileSync } = await import("node:fs");
    mkdirSync(path.dirname(configPath), { recursive: true });
    writeFileSync(configPath, "{broken", "utf-8");
    const result = await mcpAddCommand({ name: "x", command: "node", configPath });
    expect(result.ok).toBe(false);
    expect(result.error).toContain("could not be parsed");
  });

  it("lists entries with masked header/env values and status overrides", async () => {
    saveMcpConfig(configPath, {
      mcpServers: {
        local: {
          command: "node",
          args: ["server.js"],
          env: { SECRET_ENV: "env-value-secret" },
        },
        remote: {
          url: "https://mcp.example.com/mcp",
          headers: { Authorization: "Bearer header-value-secret" },
          oauth: true,
        },
        off: { command: "echo", disabled: true },
        bad: { command: "node", url: "https://both.example.com" },
      },
    });

    const result = await mcpListCommand(configPath, {
      local: { status: "connected", toolCount: 3 },
      remote: "auth_required",
    });
    expect(result.ok).toBe(true);
    expect(result.path).toBe(configPath);
    expect(result.warnings.length).toBeGreaterThan(0);
    expect(result.servers.map((server) => server.name)).toEqual(["local", "off", "remote"]);
    const local = result.servers.find((server) => server.name === "local");
    expect(local).toMatchObject({
      transport: "stdio",
      status: "connected",
      toolCount: 3,
      disabled: false,
      command: "node",
      args: ["server.js"],
      env: { SECRET_ENV: "[redacted]" },
    });
    const remote = result.servers.find((server) => server.name === "remote");
    expect(remote).toMatchObject({
      transport: "http",
      status: "auth_required",
      oauth: true,
      headers: { Authorization: "[redacted]" },
    });
    const off = result.servers.find((server) => server.name === "off");
    expect(off?.status).toBe("disabled");
    expect(off?.disabled).toBe(true);

    const serialized = JSON.stringify(result);
    expect(serialized).not.toContain("env-value-secret");
    expect(serialized).not.toContain("header-value-secret");
    const printed = logSpy.mock.calls.map((call) => call.join(" ")).join("\n");
    expect(printed).not.toContain("env-value-secret");
    expect(printed).not.toContain("header-value-secret");
  });

  it("supports array status overrides and case-insensitive server names", async () => {
    saveMcpConfig(configPath, {
      mcpServers: { alpha: { command: "node" } },
    });
    const result = await mcpListCommand(configPath, [
      {
        name: "alpha",
        transport: "stdio",
        status: "error",
        error: "boom",
        toolCount: 0,
        tools: [],
      },
    ]);
    expect(result.servers[0]).toMatchObject({ status: "error", error: "boom", toolCount: 0 });
  });

  it("removes entries and reports missing ones", async () => {
    saveMcpConfig(configPath, {
      mcpServers: { alpha: { command: "node" }, beta: { command: "echo" } },
    });
    const removed = await mcpRemoveCommand({ name: "alpha", configPath });
    expect(removed.ok).toBe(true);
    expect(Object.keys(loadMcpConfig(configPath).config.mcpServers)).toEqual(["beta"]);

    const missing = await mcpRemoveCommand({ name: "alpha", configPath });
    expect(missing.ok).toBe(false);
    expect(missing.error).toContain("not found");
  });

  it("mcpAuthCommand rejects non-OAuth / stdio entries cleanly", async () => {
    saveMcpConfig(configPath, {
      mcpServers: {
        local: { command: "node" },
        remoteNoOauth: { url: "https://example.com/mcp" },
      },
    });
    const stdio = await mcpAuthCommand({ name: "local", configPath });
    expect(stdio.ok).toBe(false);
    expect(stdio.error).toContain("not a remote");
    const noOauth = await mcpAuthCommand({ name: "remoteNoOauth", configPath });
    expect(noOauth.ok).toBe(false);
    expect(noOauth.error).toContain("oauth");
    const missing = await mcpAuthCommand({ name: "nope", configPath });
    expect(missing.ok).toBe(false);
    expect(missing.error).toContain("not found");
  });

  it("startCommand loads config before starting the agent and closes on shutdown", async () => {
    const store = new ConfigStore(path.join(dir, "cli-config.json"));
    store.save({
      serverUrl: "http://127.0.0.1:8090",
      token: "t",
      deviceCredential: null,
      deviceName: "headless-box",
      pairingCode: "C",
      platform: "linux",
      fileRoot: "/tmp",
      deviceId: null,
      teamId: null,
      pairedAt: null,
    });
    const order: string[] = [];
    let optionsSeen: DeviceAgentOptions | null = null;
    const fakeManager = {
      loadFromConfig: vi.fn(async () => {
        order.push("load");
      }),
      closeAll: vi.fn(async () => {
        order.push("close");
      }),
    } as unknown as DeviceMcpManager;
    const deps: CommandDeps = {
      config: store,
      agentFactory: (options, _onStatus) => {
        order.push("agent");
        optionsSeen = options;
        return new StoppingAgent();
      },
      mcpManager: fakeManager,
    };
    const controller = new AbortController();
    const running = startCommand(deps, undefined, controller.signal);
    await new Promise((resolve) => setTimeout(resolve, 40));
    controller.abort();
    const result = await running;
    expect(result.ok).toBe(true);
    expect(order).toEqual(["load", "agent", "close"]);
    expect(fakeManager.loadFromConfig).toHaveBeenCalledTimes(1);
    expect(fakeManager.closeAll).toHaveBeenCalledTimes(1);
    expect((optionsSeen as DeviceAgentOptions | null)?.mcpManager).toBe(fakeManager);
  });

  it("dispatches mcp subcommands from main and documents them in help", async () => {
    const parsed = parseArgs(["mcp", "add", "--name", "alpha", "--command", "node", "--config", configPath]);
    expect(parsed.command).toBe("mcp");
    expect(parsed.positionals).toEqual(["add"]);
    expect(parsed.flags.name).toBe("alpha");

    const help = renderHelp();
    for (const term of ["mcp list", "mcp add", "mcp remove", "mcp auth"]) {
      expect(help).toContain(term);
    }

    const previous = process.env.OVO_MCP_CONFIG;
    process.env.OVO_MCP_CONFIG = configPath;
    try {
      expect(
        await main(["mcp", "add", "--name", "alpha", "--command", "node", "--args", '["a","b"]']),
      ).toBe(0);
      expect(
        await main([
          "mcp",
          "add",
          "--name",
          "remote",
          "--url",
          "https://example.com/mcp",
          "--transport",
          "sse",
          "--oauth",
        ]),
      ).toBe(0);
      expect(await main(["mcp", "list"])).toBe(0);
      const loaded = loadMcpConfig(configPath);
      expect(loaded.config.mcpServers.alpha).toEqual({ command: "node", args: ["a", "b"] });
      expect(loaded.config.mcpServers.remote).toEqual({
        url: "https://example.com/mcp",
        transport: "sse",
        oauth: true,
      });
      expect(await main(["mcp", "remove", "--name", "alpha"])).toBe(0);
      expect(Object.keys(loadMcpConfig(configPath).config.mcpServers)).toEqual(["remote"]);
      expect(await main(["mcp", "remove", "--name", "missing"])).toBe(1);
      expect(await main(["mcp", "bogus"])).toBe(2);
    } finally {
      if (previous === undefined) delete process.env.OVO_MCP_CONFIG;
      else process.env.OVO_MCP_CONFIG = previous;
    }
  });
});
