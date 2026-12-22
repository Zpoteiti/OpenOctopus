/** DeviceMcpManager: official SDK in-process client drives every tool. */

import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";

import { afterEach, beforeEach, describe, expect, it } from "vitest";

import type { BrowserHandler } from "../src/browser-handler";
import { CommandExecutor } from "../src/command-executor";
import { FileExecutor } from "../src/file-executor";
import { DeviceMcpManager } from "../src/mcp-manager";

describe("DeviceMcpManager (official @modelcontextprotocol/sdk)", () => {
  let root: string;
  let manager: DeviceMcpManager;

  beforeEach(async () => {
    root = await mkdtemp(path.join(tmpdir(), "ovo-mcp-"));
    await writeFile(path.join(root, "notes.txt"), "mcp-notes\n", "utf-8");
    manager = new DeviceMcpManager({
      fileExecutor: new FileExecutor(root),
      commandExecutor: new CommandExecutor(root),
      browserHandler: {
        action: async (action, payload) => ({
          ok: true,
          result: { action, url: payload.url, browser: "unit-cobrowser" },
        }),
      } satisfies BrowserHandler,
    });
  });

  afterEach(async () => {
    await rm(root, { recursive: true, force: true });
  });

  it("exposes the full device tool surface over an in-process client", async () => {
    const client = await manager.connectClient();
    const tools = await client.listTools();
    const names = tools.tools.map((tool) => tool.name).sort();
    expect(names).toEqual(
      [
        "device_browser_action",
        "device_exec",
        "device_file_delete",
        "device_file_glob",
        "device_file_grep",
        "device_file_list",
        "device_file_read",
        "device_file_write",
        "device_mcp_list",
        "device_web_fetch",
      ].sort(),
    );
  });

  it("drives file + exec tools through the client", async () => {
    const client = await manager.connectClient();

    const listing = await client.callTool({ name: "device_file_list", arguments: {} });
    const listingPayload = JSON.parse(textOf(listing)) as { entries: Array<{ path: string }> };
    expect(listingPayload.entries.map((entry) => entry.path)).toContain("notes.txt");

    const exec = await client.callTool({
      name: "device_exec",
      arguments: { command: "cat notes.txt" },
    });
    const execPayload = JSON.parse(textOf(exec)) as { output: string; exit_code: number };
    expect(execPayload.output).toContain("mcp-notes");
    expect(execPayload.exit_code).toBe(0);

    const written = await client.callTool({
      name: "device_file_write",
      arguments: { path: "out.txt", content: "written-by-mcp" },
    });
    expect((JSON.parse(textOf(written)) as { error: string | null }).error).toBeNull();
    const readBack = await client.callTool({
      name: "device_file_read",
      arguments: { path: "out.txt" },
    });
    const readPayload = JSON.parse(textOf(readBack)) as {
      file_data: { content: string } | null;
    };
    expect(readPayload.file_data?.content).toBe("written-by-mcp");
  });

  it("drives browser actions through the injected handler", async () => {
    const client = await manager.connectClient();
    const result = await client.callTool({
      name: "device_browser_action",
      arguments: { action: "navigate", url: "https://ovo.example" },
    });
    const payload = JSON.parse(textOf(result)) as { browser: string; url: string };
    expect(payload.browser).toBe("unit-cobrowser");
    expect(payload.url).toBe("https://ovo.example");
  });

  it("mounts a child MCP server (Freefall path) and proxies its tools via callTool", async () => {
    const childScript = new URL("./child-mcp-server.mjs", import.meta.url).pathname;
    await manager.mountChild("freefall-demo", process.execPath, [childScript]);
    expect(manager.listMountedChildren()).toEqual(["freefall-demo"]);

    // Native tool still dispatches.
    const native = await manager.callTool("device_file_list", {});
    expect(JSON.stringify(native)).toContain("notes.txt");

    // Child tool dispatches through the mounted child (children first).
    const childResult = await manager.callTool("freefall_click", { x: 120, y: 240 });
    expect(childResult).toMatchObject({ clicked: { x: 120, y: 240 }, engine: "freefall-demo" });

    // Unmount detaches the child.
    await manager.unmountChild("freefall-demo");
    expect(manager.listMountedChildren()).toHaveLength(0);
  });

  it("callTool rejects unknown tools", async () => {
    await expect(manager.callTool("no_such_tool", {})).rejects.toThrow(/unknown tool/);
  });
});

function textOf(result: unknown): string {
  const content = (result as { content: Array<{ type: string; text?: string }> }).content;
  const first = content[0];
  return first?.text ?? "";
}