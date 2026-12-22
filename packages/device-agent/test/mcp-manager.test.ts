/** DeviceMcpManager: official SDK in-process client drives every tool. */

import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";

import { afterEach, beforeEach, describe, expect, it } from "vitest";

import type { BrowserHandler } from "../src/browser-handler";
import { CommandExecutor } from "../src/command-executor";
import type { DesktopAdapter } from "../src/desktop";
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
        "desktop_fast_action",
        "desktop_input_click",
        "desktop_input_elements",
        "desktop_input_hotkey",
        "desktop_input_scroll",
        "desktop_input_type",
        "desktop_screen_capture",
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

  it("registers complete Zod schemas for all 7 desktop tools and preserves every field", async () => {
    const calls: Array<{ method: string; args: unknown }> = [];
    const frame = Buffer.from("desktop-frame").toString("base64");
    const adapter: DesktopAdapter = {
      platform: "linux",
      captureScreen: async (options) => {
        calls.push({ method: "captureScreen", args: options });
        return {
          ok: true,
          data: { imageBase64: frame, mimeType: "image/png", width: 64, height: 36 },
        };
      },
      getElements: async (options) => {
        calls.push({ method: "getElements", args: options });
        return { ok: true, data: { elements: [{ role: "push button", name: "OK" }] } };
      },
      click: async (input) => {
        calls.push({ method: "click", args: input });
        return { ok: true, data: { clicked: true } };
      },
      scroll: async (input) => {
        calls.push({ method: "scroll", args: input });
        return { ok: true, data: { scrolled: true } };
      },
      typeText: async (input) => {
        calls.push({ method: "typeText", args: input });
        return { ok: true, data: { typed: true } };
      },
      hotkey: async (input) => {
        calls.push({ method: "hotkey", args: input });
        return { ok: true, data: { pressed: true } };
      },
      fastAction: async (input) => {
        calls.push({ method: "fastAction", args: input });
        return { ok: true, data: { acted: true } };
      },
      getActiveWindowTitle: async () => "Terminal",
    };
    const desktopManager = new DeviceMcpManager({
      fileExecutor: new FileExecutor(root),
      commandExecutor: new CommandExecutor(root),
      capabilities: { allowScreen: true, allowInput: true },
      desktopAdapter: adapter,
      gameGuardEnabled: false,
    });
    const client = await desktopManager.connectClient();
    const listed = await client.listTools();
    const byName = new Map(listed.tools.map((tool) => [tool.name, tool]));
    const expectedFields: Record<string, string[]> = {
      desktop_screen_capture: ["max_dim", "quality", "diff_threshold", "force_full", "region"],
      desktop_input_elements: ["max_depth", "max_elements"],
      desktop_input_click: ["x", "y", "button", "double", "modifiers", "label"],
      desktop_input_scroll: ["x", "y", "delta_x", "delta_y"],
      desktop_input_type: ["text", "submit"],
      desktop_input_hotkey: ["keys", "confirmed"],
      desktop_fast_action: ["action", "target", "confirmed"],
    };
    for (const [toolName, fields] of Object.entries(expectedFields)) {
      const schema = byName.get(toolName)?.inputSchema as {
        properties?: Record<string, unknown>;
      };
      expect(schema?.properties, toolName).toBeDefined();
      for (const field of fields) {
        expect(Object.keys(schema?.properties ?? {}), `${toolName}.${field}`).toContain(field);
      }
    }

    const capture = await client.callTool({
      name: "desktop_screen_capture",
      arguments: {
        max_dim: 1280,
        quality: 75,
        diff_threshold: 0.02,
        force_full: true,
        region: { x: 1, y: 2, width: 300, height: 200 },
      },
    });
    expect(JSON.parse(textOf(capture))).toMatchObject({ ok: true, unchanged: false });

    const elements = await client.callTool({
      name: "desktop_input_elements",
      arguments: { max_depth: 4, max_elements: 50 },
    });
    expect(JSON.parse(textOf(elements))).toMatchObject({ ok: true });

    const click = await client.callTool({
      name: "desktop_input_click",
      arguments: {
        x: 100,
        y: 200,
        button: "right",
        double: true,
        modifiers: ["ctrl", "shift"],
        label: "Save button",
      },
    });
    expect(JSON.parse(textOf(click))).toMatchObject({ ok: true });

    const scroll = await client.callTool({
      name: "desktop_input_scroll",
      arguments: { x: 300, y: 400, delta_x: -2, delta_y: 5 },
    });
    expect(JSON.parse(textOf(scroll))).toMatchObject({ ok: true });

    const type = await client.callTool({
      name: "desktop_input_type",
      arguments: { text: "hello world", submit: true },
    });
    expect(JSON.parse(textOf(type))).toMatchObject({ ok: true });

    const hotkey = await client.callTool({
      name: "desktop_input_hotkey",
      arguments: { keys: ["Ctrl", "C"], confirmed: true },
    });
    expect(JSON.parse(textOf(hotkey))).toMatchObject({ ok: true });

    const fast = await client.callTool({
      name: "desktop_fast_action",
      arguments: { action: "open_app", target: "firefox", confirmed: true },
    });
    expect(JSON.parse(textOf(fast))).toMatchObject({ ok: true });

    expect(calls.find((call) => call.method === "captureScreen")?.args).toEqual({
      max_dim: 1280,
      quality: 75,
      diff_threshold: 0.02,
      force_full: true,
      region: { x: 1, y: 2, width: 300, height: 200 },
    });
    expect(calls.find((call) => call.method === "getElements")?.args).toEqual({
      max_depth: 4,
      max_elements: 50,
    });
    expect(calls.find((call) => call.method === "click")?.args).toEqual({
      x: 100,
      y: 200,
      button: "right",
      double: true,
      modifiers: ["ctrl", "shift"],
      label: "Save button",
    });
    expect(calls.find((call) => call.method === "scroll")?.args).toEqual({
      x: 300,
      y: 400,
      delta_x: -2,
      delta_y: 5,
    });
    expect(calls.find((call) => call.method === "typeText")?.args).toEqual({
      text: "hello world",
      submit: true,
    });
    expect(calls.find((call) => call.method === "hotkey")?.args).toEqual({
      keys: ["Ctrl", "C"],
      confirmed: true,
    });
    expect(calls.find((call) => call.method === "fastAction")?.args).toEqual({
      action: "open_app",
      target: "firefox",
      confirmed: true,
    });
    await desktopManager.closeAll();
  });

  it("enforces allowScreen/allowInput capabilities on the 7 desktop tools", async () => {
    const adapter: DesktopAdapter = {
      platform: "linux",
      captureScreen: async () => ({
        ok: true,
        data: {
          imageBase64: Buffer.from("frame").toString("base64"),
          mimeType: "image/png",
          width: 64,
          height: 36,
        },
      }),
      getElements: async () => ({ ok: true, data: { elements: [] } }),
      click: async () => ({ ok: true }),
      scroll: async () => ({ ok: true }),
      typeText: async () => ({ ok: true }),
      hotkey: async () => ({ ok: true }),
      fastAction: async () => ({ ok: true }),
      getActiveWindowTitle: async () => null,
    };
    const disabled = new DeviceMcpManager({
      fileExecutor: new FileExecutor(root),
      commandExecutor: new CommandExecutor(root),
      desktopAdapter: adapter,
      gameGuardEnabled: false,
    });
    expect(await disabled.callTool("desktop_screen_capture", {})).toMatchObject({
      ok: false,
      error: "capability_disabled",
    });
    expect(await disabled.callTool("desktop_input_click", { x: 1, y: 2 })).toMatchObject({
      ok: false,
      error: "capability_disabled",
    });

    const screenOnly = new DeviceMcpManager({
      fileExecutor: new FileExecutor(root),
      commandExecutor: new CommandExecutor(root),
      capabilities: { allowScreen: true, allowInput: false },
      desktopAdapter: adapter,
      gameGuardEnabled: false,
    });
    expect(await screenOnly.callTool("desktop_screen_capture", {})).toMatchObject({
      ok: true,
      unchanged: false,
    });
    expect(await screenOnly.callTool("desktop_input_type", { text: "x" })).toMatchObject({
      ok: false,
      error: "capability_disabled",
    });
    // Server capability updates without desktop flags preserve local flags.
    screenOnly.setCapabilities({ allow_exec: false, allow_browser: false });
    expect(await screenOnly.callTool("desktop_screen_capture", {})).toMatchObject({
      ok: true,
      unchanged: true,
    });
    expect(await screenOnly.callTool("desktop_input_type", { text: "x" })).toMatchObject({
      ok: false,
      error: "capability_disabled",
    });

    const optionsEnabled = new DeviceMcpManager({
      fileExecutor: new FileExecutor(root),
      commandExecutor: new CommandExecutor(root),
      allowScreen: false,
      allowInput: true,
      desktopAdapter: adapter,
      gameGuardEnabled: false,
    });
    expect(await optionsEnabled.callTool("desktop_input_type", { text: "x" })).toMatchObject({
      ok: true,
    });
    expect(await optionsEnabled.callTool("desktop_screen_capture", {})).toMatchObject({
      ok: false,
      error: "capability_disabled",
    });
    await disabled.closeAll();
    await screenOnly.closeAll();
    await optionsEnabled.closeAll();
  });
});

function textOf(result: unknown): string {
  const content = (result as { content: Array<{ type: string; text?: string }> }).content;
  const first = content[0];
  return first?.text ?? "";
}