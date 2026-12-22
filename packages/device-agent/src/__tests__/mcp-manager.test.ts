/** DeviceMcpManager: local mcp.json stdio servers, reloads, routing, resilience. */

import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { afterEach, beforeEach, describe, expect, it } from "vitest";

import type { BrowserHandler } from "../browser-handler";
import { CommandExecutor } from "../command-executor";
import { FileExecutor } from "../file-executor";
import {
  defaultMcpConfigPath,
  saveMcpConfig,
  type LocalMcpConfigFile,
  type LocalStdioMcpConfig,
} from "../mcp-config";
import { DeviceMcpManager, type LocalServerInfo } from "../mcp-manager";

const fixtureScript = fileURLToPath(
  new URL("../../test/local-config-mcp-server.mjs", import.meta.url),
);
const childScript = fileURLToPath(new URL("../../test/child-mcp-server.mjs", import.meta.url));

function stdioEntry(label: string): LocalStdioMcpConfig {
  return {
    command: process.execPath,
    args: [fixtureScript],
    env: { MCP_TEST_LABEL: label },
  };
}

describe("DeviceMcpManager local mcp.json support", () => {
  let root: string;
  let configPath: string;
  let manager: DeviceMcpManager;

  beforeEach(async () => {
    root = await mkdtemp(path.join(tmpdir(), "ovo-mcp-config-manager-"));
    configPath = path.join(root, "mcp.json");
    await writeFile(path.join(root, "notes.txt"), "local-mcp-notes\n", "utf-8");
    manager = new DeviceMcpManager({
      fileExecutor: new FileExecutor(root),
      commandExecutor: new CommandExecutor(root),
      mcpConfigPath: configPath,
      browserHandler: {
        action: async (action, payload) => ({
          ok: true,
          result: { action, url: payload.url, browser: "unit-cobrowser" },
        }),
      } satisfies BrowserHandler,
    });
  });

  afterEach(async () => {
    await manager.closeAll();
    await rm(root, { recursive: true, force: true });
  });

  async function loadConfig(config: LocalMcpConfigFile): Promise<void> {
    saveMcpConfig(configPath, config);
    await manager.loadFromConfig();
  }

  it("loads stdio servers, caches tools, and exposes safe LocalServerInfo", async () => {
    await loadConfig({
      mcpServers: { alpha: stdioEntry("alpha") },
    });

    const listing = manager.listLocalServers();
    expect(listing.configPath).toBe(configPath);
    expect(listing.warnings).toEqual([]);
    expect(listing.servers).toHaveLength(1);
    const server = listing.servers[0]!;
    expect(server.name).toBe("alpha");
    expect(server.transport).toBe("stdio");
    expect(server.status).toBe("connected");
    expect(server.toolCount).toBe(2);
    expect(server.tools.map((tool) => tool.name).sort()).toEqual(["add_numbers", "echo_text"]);
    expect(server.tools.map((tool) => tool.qualified_name)).toContain("alpha__echo_text");
    expect(server.tools.find((tool) => tool.name === "echo_text")?.description).toContain("alpha");
    // Secrets / env are never projected.
    expect(JSON.stringify(listing)).not.toContain("MCP_TEST_LABEL");
  });

  it("supports device_mcp_list (full, query, server, refresh) and in-process MCP tool", async () => {
    await loadConfig({
      mcpServers: { alpha: stdioEntry("alpha") },
    });

    const full = (await manager.callTool("device_mcp_list", {})) as {
      servers: LocalServerInfo[];
      config_path: string;
      warnings: string[];
    };
    expect(full.config_path).toBe(configPath);
    expect(full.warnings).toEqual([]);
    expect(full.servers).toHaveLength(1);
    expect(full.servers[0]?.tools.map((tool) => tool.name).sort()).toEqual([
      "add_numbers",
      "echo_text",
    ]);

    const queried = (await manager.callTool("device_mcp_list", { query: "ADD" })) as {
      servers: LocalServerInfo[];
    };
    expect(queried.servers[0]?.tools.map((tool) => tool.name)).toEqual(["add_numbers"]);
    expect(queried.servers[0]?.toolCount).toBe(1);

    const byDescription = (await manager.callTool("device_mcp_list", { query: "echo text" })) as {
      servers: LocalServerInfo[];
    };
    expect(byDescription.servers[0]?.tools.map((tool) => tool.name)).toEqual(["echo_text"]);

    const byServer = (await manager.callTool("device_mcp_list", { server: "ALPHA" })) as {
      servers: LocalServerInfo[];
    };
    expect(byServer.servers).toHaveLength(1);
    expect(byServer.servers[0]?.name).toBe("alpha");

    const missing = (await manager.callTool("device_mcp_list", { server: "beta" })) as {
      servers: LocalServerInfo[];
    };
    expect(missing.servers).toEqual([]);

    const refreshed = (await manager.callTool("device_mcp_list", {
      server: "alpha",
      refresh: true,
    })) as { servers: LocalServerInfo[] };
    expect(refreshed.servers[0]?.status).toBe("connected");
    expect(refreshed.servers[0]?.toolCount).toBe(2);

    // The native tool is also advertised over the manager's in-process MCP server.
    const client = await manager.connectClient();
    const tools = await client.listTools();
    expect(tools.tools.map((tool) => tool.name)).toContain("device_mcp_list");
    const viaMcp = await client.callTool({
      name: "device_mcp_list",
      arguments: { query: "numbers" },
    });
    const payload = JSON.parse(textOf(viaMcp)) as { servers: LocalServerInfo[] };
    expect(payload.servers[0]?.tools[0]?.name).toBe("add_numbers");
  });

  it("calls qualified server__tool and bare tool names across connected servers", async () => {
    await loadConfig({
      mcpServers: {
        alpha: stdioEntry("alpha"),
        beta: stdioEntry("beta"),
      },
    });

    expect(await manager.callTool("alpha__echo_text", { text: "hi" })).toEqual({
      echo: "hi",
      label: "alpha",
    });
    expect(await manager.callTool("beta__echo_text", { text: "yo" })).toEqual({
      echo: "yo",
      label: "beta",
    });
    expect(await manager.callTool("add_numbers", { a: 2, b: 3 })).toEqual({
      sum: 5,
      label: "alpha",
    });
    expect(await manager.callTool("beta__add_numbers", { a: 4, b: 5 })).toEqual({
      sum: 9,
      label: "beta",
    });
    await expect(manager.callTool("alpha__missing_tool", {})).rejects.toThrow(/unknown tool/);
  });

  it("isolates failing servers so healthy servers keep working", async () => {
    await loadConfig({
      mcpServers: {
        broken: {
          command: process.execPath,
          args: ["-e", "process.exit(1)"],
          env: { SECRET_TOKEN: "super-secret" },
        },
        missing: { command: "/definitely/not/a/real/command-xyz" },
        healthy: stdioEntry("healthy"),
      },
    });

    const listing = manager.listLocalServers();
    const byName = new Map(listing.servers.map((server) => [server.name, server]));
    expect(byName.get("healthy")?.status).toBe("connected");
    expect(byName.get("broken")?.status).toBe("error");
    expect(byName.get("missing")?.status).toBe("error");
    expect(byName.get("broken")?.error).toBeTruthy();
    expect(JSON.stringify(listing)).not.toContain("super-secret");

    expect(await manager.callTool("healthy__echo_text", { text: "still-ok" })).toEqual({
      echo: "still-ok",
      label: "healthy",
    });

    const discovered = (await manager.callTool("device_mcp_list", {})) as {
      servers: LocalServerInfo[];
    };
    expect(discovered.servers).toHaveLength(3);
    expect(discovered.servers.find((s) => s.name === "healthy")?.status).toBe("connected");
  });

  it("marks disabled entries as disabled without spawning them", async () => {
    await loadConfig({
      mcpServers: {
        off: { ...stdioEntry("off"), disabled: true },
        on: stdioEntry("on"),
      },
    });
    const byName = new Map(
      manager.listLocalServers().servers.map((server) => [server.name, server]),
    );
    expect(byName.get("off")).toMatchObject({
      status: "disabled",
      transport: "stdio",
      toolCount: 0,
      tools: [],
    });
    expect(byName.get("on")?.status).toBe("connected");
    await expect(manager.callTool("off__echo_text", { text: "x" })).rejects.toThrow(/unknown tool/);
  });

  it("reloadConfig adds, removes, and updates config servers while preserving manual children", async () => {
    await loadConfig({ mcpServers: { alpha: stdioEntry("v1") } });
    expect(await manager.callTool("alpha__echo_text", { text: "one" })).toEqual({
      echo: "one",
      label: "v1",
    });

    await manager.mountChild("manual", process.execPath, [childScript]);
    expect(await manager.callTool("freefall_click", { x: 1, y: 2 })).toMatchObject({
      clicked: { x: 1, y: 2 },
      engine: "freefall-demo",
    });

    // Update alpha (env change -> reconnect) and add beta.
    saveMcpConfig(configPath, {
      mcpServers: {
        alpha: stdioEntry("v2"),
        beta: stdioEntry("beta"),
      },
    });
    await manager.reloadConfig();
    expect(await manager.callTool("alpha__echo_text", { text: "two" })).toEqual({
      echo: "two",
      label: "v2",
    });
    expect(await manager.callTool("beta__echo_text", { text: "b" })).toEqual({
      echo: "b",
      label: "beta",
    });

    // Manual child survived the config reload and remains callable.
    expect(manager.listMountedChildren()).toContain("manual");
    expect(await manager.callTool("manual__freefall_click", { x: 3, y: 4 })).toMatchObject({
      clicked: { x: 3, y: 4 },
    });

    // Remove beta and disable alpha.
    saveMcpConfig(configPath, {
      mcpServers: {
        alpha: { ...stdioEntry("v2"), disabled: true },
      },
    });
    await manager.reloadConfig();
    const names = manager.listLocalServers().servers.map((server) => server.name);
    expect(names).toContain("alpha");
    expect(names).toContain("manual");
    expect(names).not.toContain("beta");
    expect(manager.listLocalServers().servers.find((s) => s.name === "alpha")?.status).toBe(
      "disabled",
    );
    await expect(manager.callTool("beta__echo_text", { text: "gone" })).rejects.toThrow(
      /unknown tool/,
    );
    expect(manager.listMountedChildren()).toEqual(["manual"]);
  });

  it("keeps mountChild/unmountChild backwards compatible and closeAll cleans up", async () => {
    const tools = await manager.mountChild("freefall-demo", process.execPath, [childScript]);
    expect(tools).toEqual(["child_echo", "freefall_click"]);
    expect(manager.listMountedChildren()).toEqual(["freefall-demo"]);

    expect(await manager.callTool("freefall_click", { x: 5, y: 6 })).toMatchObject({
      clicked: { x: 5, y: 6 },
      engine: "freefall-demo",
    });
    expect(await manager.callTool("freefall-demo__child_echo", { text: "hi" })).toEqual({
      echo: "hi",
    });

    await manager.unmountChild("freefall-demo");
    expect(manager.listMountedChildren()).toEqual([]);
    await expect(manager.callTool("freefall_click", { x: 1, y: 1 })).rejects.toThrow(
      /unknown tool/,
    );

    await loadConfig({ mcpServers: { alpha: stdioEntry("alpha") } });
    await manager.mountChild("freefall-demo", process.execPath, [childScript]);
    await manager.closeAll();
    expect(manager.listMountedChildren()).toEqual([]);
    const servers = manager.listLocalServers().servers;
    expect(servers.find((s) => s.name === "alpha")?.status).toBe("error");
    // closeAll is idempotent and the manager can still mount a child afterwards.
    await manager.closeAll();
    await manager.mountChild("freefall-demo", process.execPath, [childScript]);
    expect(manager.listMountedChildren()).toEqual(["freefall-demo"]);
  });

  it("gates native mutating tools by capability but not device_mcp_list", async () => {
    const gated = new DeviceMcpManager({
      fileExecutor: new FileExecutor(root),
      commandExecutor: new CommandExecutor(root),
      mcpConfigPath: configPath,
      capabilities: { allow_exec: false, allow_browser: false },
    });
    try {
      await expect(gated.callTool("device_exec", { command: "echo hi" })).rejects.toMatchObject({
        rpcCode: "device_capability_disabled",
      });
      const listed = (await gated.callTool("device_mcp_list", {})) as {
        servers: LocalServerInfo[];
        config_path: string;
      };
      expect(listed.config_path).toBe(configPath);
      expect(listed.servers).toEqual([]);
    } finally {
      await gated.closeAll();
    }
  });

  it("uses the default mcp config path when no override is provided", () => {
    const original = process.env.OVO_MCP_CONFIG;
    try {
      process.env.OVO_MCP_CONFIG = path.join(root, "override.json");
      const fresh = new DeviceMcpManager({
        fileExecutor: new FileExecutor(root),
        commandExecutor: new CommandExecutor(root),
      });
      expect(fresh.listLocalServers().configPath).toBe(path.join(root, "override.json"));
      expect(defaultMcpConfigPath()).toBe(path.join(root, "override.json"));
    } finally {
      if (original === undefined) delete process.env.OVO_MCP_CONFIG;
      else process.env.OVO_MCP_CONFIG = original;
    }
  });
});

function textOf(result: unknown): string {
  const content = (result as { content: Array<{ type: string; text?: string }> }).content;
  const first = content[0];
  return first?.text ?? "";
}
