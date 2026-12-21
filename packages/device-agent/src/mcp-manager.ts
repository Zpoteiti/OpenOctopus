/**
 * DeviceMcpManager — the local Device MCP surface built on the OFFICIAL
 * `@modelcontextprotocol/sdk` (zero hand-rolled MCP transport).
 *
 * It exposes the device's file / exec / web / browser capabilities as MCP
 * tools (the same ops the cloud Agent reaches through the NATS Device RPC
 * bridge, mirrored locally for MCP clients) AND mounts child MCP servers —
 * Phase 3 P3-PR3: **Freefall-enhanced Computer Use** is mounted as a child
 * (`freefall mcp` over stdio), and the cloud Agent reaches its tools through
 * `target_device` routing via the v4 `device.mcp_call` op.
 *
 * - `serveStdio()`    — serve over stdio (mount into any MCP client).
 * - `connectClient()` — linked in-process client pair (tests + embedding).
 * - `mountChild()`    — attach a child MCP server (Freefall path).
 * - `callTool()`      — dispatch one tool call: mounted children first, then
 *   the native device tools (the `device.mcp_call` engine path).
 */

import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { z } from "zod";

import type { DeviceCapabilities } from "@ovo/protocol";

import type { BrowserHandler } from "./browser-handler";
import { CommandExecutor } from "./command-executor";
import { FileExecutor } from "./file-executor";

const NATIVE_TOOL_CAPABILITY: Record<string, keyof DeviceCapabilities> = {
  device_exec: "allow_exec",
  device_file_write: "allow_file_write",
  device_file_delete: "allow_file_write",
  device_web_fetch: "allow_web_fetch",
  device_browser_action: "allow_browser",
};

export interface DeviceMcpManagerOptions {
  fileExecutor: FileExecutor;
  commandExecutor: CommandExecutor;
  browserHandler?: BrowserHandler;
  capabilities?: Partial<DeviceCapabilities>;
  name?: string;
  version?: string;
}

export interface MountedChild {
  name: string;
  command: string;
  client: Client;
}

type NativeToolHandler = (args: Record<string, unknown>) => Promise<object>;

export class DeviceMcpManager {
  readonly server: McpServer;

  private readonly fileExecutor: FileExecutor;
  private readonly commandExecutor: CommandExecutor;
  private readonly browserHandler: BrowserHandler | null;
  private readonly nativeTools = new Map<string, NativeToolHandler>();
  private readonly children: MountedChild[] = [];
  private capabilities: Partial<DeviceCapabilities> | null;

  constructor(options: DeviceMcpManagerOptions) {
    this.fileExecutor = options.fileExecutor;
    this.commandExecutor = options.commandExecutor;
    this.browserHandler = options.browserHandler ?? null;
    this.capabilities = options.capabilities ?? null;
    this.server = new McpServer({
      name: options.name ?? "ovo-device-mcp",
      version: options.version ?? "0.1.0",
    });
    this._registerNativeTools();
  }

  /** Serve over stdio (the standard mount for external MCP clients). */
  async serveStdio(): Promise<void> {
    const transport = new StdioServerTransport();
    await this.server.connect(transport);
  }

  /** Linked in-process client pair (tests and embedding without a transport). */
  async connectClient(): Promise<Client> {
    const [clientTransport, serverTransport] = InMemoryTransport.createLinkedPair();
    await this.server.connect(serverTransport);
    const client = new Client({ name: "ovo-device-mcp-client", version: "0.1.0" });
    await client.connect(clientTransport);
    return client;
  }

  // -- child MCP servers (Freefall path) -----------------------------------------

  /** Mount a child MCP server (e.g. `freefall mcp` over stdio). Returns the
   *  child's advertised tool names (the mount confirmation for the UI card). */
  async mountChild(name: string, command: string, args: string[] = []): Promise<string[]> {
    const transport = new StdioClientTransport({ command, args });
    const client = new Client({ name: `ovo-child-${name}`, version: "0.1.0" });
    await client.connect(transport);
    this.children.push({ name, command, client });
    const tools = await client.listTools();
    return tools.tools.map((tool) => tool.name);
  }

  /** Detach a mounted child server (best effort). */
  async unmountChild(name: string): Promise<void> {
    const index = this.children.findIndex((child) => child.name === name);
    if (index === -1) return;
    const [child] = this.children.splice(index, 1);
    if (child) {
      await child.client.close().catch(() => undefined);
    }
  }

  listMountedChildren(): string[] {
    return this.children.map((child) => child.name);
  }

  setCapabilities(capabilities: DeviceCapabilities): void {
    this.capabilities = capabilities;
  }

  /**
   * Dispatch one tool call: mounted children (Freefall) first, then the
   * native device tools. This is the engine behind the v4 `device.mcp_call`
   * op, so the cloud Agent reaches Freefall through `target_device` routing.
   */
  async callTool(tool: string, args: Record<string, unknown>): Promise<object> {
    for (const child of this.children) {
      const tools = await child.client.listTools();
      if (tools.tools.some((candidate) => candidate.name === tool)) {
        const result = await child.client.callTool({ name: tool, arguments: args });
        return parseMcpResult(result);
      }
    }
    const native = this.nativeTools.get(tool);
    if (native) {
      const requiredCap = NATIVE_TOOL_CAPABILITY[tool];
      if (requiredCap && this.capabilities && !this.capabilities[requiredCap]) {
        throw Object.assign(
          new Error(`capability '${requiredCap}' is disabled on this device`),
          { rpcCode: "device_capability_disabled" },
        );
      }
      return await native(args);
    }
    throw new Error(`unknown tool: ${tool}`);
  }

  // -- native device tools ----------------------------------------------------------

  private _registerNativeTools(): void {
    this._registerNativeTool(
      "device_file_list",
      "List a directory on this device (empty path lists the root).",
      { path: z.string().optional() },
      async (args) => ({ entries: await this.fileExecutor.list(strArg(args.path)) }),
    );

    this._registerNativeTool(
      "device_file_read",
      "Read a file from this device (windowed, 0-indexed offset).",
      {
        path: z.string(),
        offset: z.number().int().min(0).optional(),
        limit: z.number().int().min(0).optional(),
      },
      async (args) =>
        this.fileExecutor.read(strArg(args.path), intArg(args.offset) ?? 0, intArg(args.limit) ?? 2000),
    );

    this._registerNativeTool(
      "device_file_write",
      "Write a file on this device.",
      { path: z.string(), content: z.string() },
      async (args) => this.fileExecutor.write(strArg(args.path), strArg(args.content)),
    );

    this._registerNativeTool(
      "device_file_delete",
      "Delete a file or directory on this device.",
      { path: z.string() },
      async (args) => this.fileExecutor.delete(strArg(args.path)),
    );

    this._registerNativeTool(
      "device_file_glob",
      "Glob-search files on this device.",
      { pattern: z.string(), path: z.string().optional() },
      async (args) => this.fileExecutor.glob(strArg(args.pattern), args.path ? strArg(args.path) : null),
    );

    this._registerNativeTool(
      "device_file_grep",
      "Grep-search text on this device.",
      {
        pattern: z.string(),
        path: z.string().optional(),
        glob: z.string().optional(),
        max_count: z.number().int().positive().optional(),
        ignore_case: z.boolean().optional(),
      },
      async (args) =>
        this.fileExecutor.grep(
          strArg(args.pattern),
          args.path ? strArg(args.path) : null,
          args.glob ? strArg(args.glob) : null,
          intArg(args.max_count) ?? 200,
          Boolean(args.ignore_case),
        ),
    );

    this._registerNativeTool(
      "device_exec",
      "Run a shell command on this device.",
      { command: z.string(), timeout: z.number().int().positive().optional() },
      async (args) => this.commandExecutor.run(strArg(args.command), intArg(args.timeout) ?? null),
    );

    this._registerNativeTool(
      "device_web_fetch",
      "Fetch a URL from this device's network position.",
      { url: z.string() },
      async (args) => {
        const url = strArg(args.url);
        const response = await fetch(url);
        const body = await response.text();
        return { url, status: response.status, body: body.slice(0, 1024 * 1024) };
      },
    );

    this._registerNativeTool(
      "device_browser_action",
      "Drive this device's browser surface (co-browser actions: open / navigate / snapshot / click / type / press / scroll / screenshot / tabs.list / tabs.open / tabs.close / wait).",
      {
        action: z.string(),
        url: z.string().optional(),
        x: z.number().optional(),
        y: z.number().optional(),
        text: z.string().optional(),
        key: z.string().optional(),
        deltaX: z.number().optional(),
        deltaY: z.number().optional(),
        ms: z.number().int().optional(),
        tabId: z.string().optional(),
      },
      async (args) => {
        if (!this.browserHandler) {
          throw browserUnavailableError();
        }
        const outcome = await this.browserHandler.action(strArg(args.action), args);
        if (!outcome.ok) {
          throw Object.assign(new Error(outcome.error?.message ?? "browser action failed"), {
            rpcCode: outcome.error?.code ?? "browser_error",
          });
        }
        return outcome.result;
      },
    );
  }

  private _registerNativeTool(
    name: string,
    description: string,
    inputShape: Record<string, z.ZodType>,
    handler: NativeToolHandler,
  ): void {
    this.nativeTools.set(name, handler);
    this.server.registerTool(
      name,
      { description, inputSchema: inputShape },
      async (args) => textResult(await handler(args as Record<string, unknown>)),
    );
  }
}

/** Extract the JSON payload of an MCP tool result. */
function parseMcpResult(result: unknown): object {
  const content = (result as { content?: Array<{ type?: string; text?: string }> }).content ?? [];
  for (const block of content) {
    if (block.type === "text" && block.text) {
      try {
        return JSON.parse(block.text) as object;
      } catch {
        return { text: block.text };
      }
    }
  }
  return {};
}

function textResult(payload: object): {
  content: Array<{ type: "text"; text: string }>;
} {
  return { content: [{ type: "text", text: JSON.stringify(payload) }] };
}

function strArg(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function intArg(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function browserUnavailableError(): Error {
  return Object.assign(
    new Error("no browser surface on this device (needs the co-browser)"),
    { rpcCode: "browser_unavailable" },
  );
}