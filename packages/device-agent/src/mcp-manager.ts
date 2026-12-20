/**
 * DeviceMcpManager — the local Device MCP surface built on the OFFICIAL
 * `@modelcontextprotocol/sdk` (zero hand-rolled MCP transport).
 *
 * It exposes the device's file / exec / web / browser capabilities as MCP
 * tools (the same ops the cloud Agent reaches through the NATS Device RPC
 * bridge, mirrored locally for MCP clients and — in Phase 3 P3-PR3 — as the
 * mount point for Freefall-enhanced Computer Use).
 *
 * - `serveStdio()`   — serve over stdio (mount into any MCP client).
 * - `connectClient()`— in-process linked client pair (tests + embedding).
 */

import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { z } from "zod";

import type { BrowserHandler } from "./browser-handler";
import { CommandExecutor } from "./command-executor";
import { FileExecutor } from "./file-executor";

export interface DeviceMcpManagerOptions {
  fileExecutor: FileExecutor;
  commandExecutor: CommandExecutor;
  browserHandler?: BrowserHandler;
  name?: string;
  version?: string;
}

export class DeviceMcpManager {
  readonly server: McpServer;

  private readonly fileExecutor: FileExecutor;
  private readonly commandExecutor: CommandExecutor;
  private readonly browserHandler: BrowserHandler | null;

  constructor(options: DeviceMcpManagerOptions) {
    this.fileExecutor = options.fileExecutor;
    this.commandExecutor = options.commandExecutor;
    this.browserHandler = options.browserHandler ?? null;
    this.server = new McpServer({
      name: options.name ?? "ovo-device-mcp",
      version: options.version ?? "0.1.0",
    });
    this._registerTools();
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

  private _registerTools(): void {
    this.server.registerTool(
      "device_file_list",
      {
        description: "List a directory on this device (empty path lists the root).",
        inputSchema: { path: z.string().optional() },
      },
      async ({ path }) =>
        textResult({ entries: await this.fileExecutor.list(path ?? "") }),
    );

    this.server.registerTool(
      "device_file_read",
      {
        description: "Read a file from this device (windowed, 0-indexed offset).",
        inputSchema: {
          path: z.string(),
          offset: z.number().int().min(0).optional(),
          limit: z.number().int().min(0).optional(),
        },
      },
      async ({ path, offset, limit }) =>
        textResult(
          await this.fileExecutor.read(path, offset ?? 0, limit ?? 2000),
        ),
    );

    this.server.registerTool(
      "device_file_write",
      {
        description: "Write a file on this device.",
        inputSchema: { path: z.string(), content: z.string() },
      },
      async ({ path, content }) =>
        textResult(await this.fileExecutor.write(path, content)),
    );

    this.server.registerTool(
      "device_file_delete",
      {
        description: "Delete a file or directory on this device.",
        inputSchema: { path: z.string() },
      },
      async ({ path }) => textResult(await this.fileExecutor.delete(path)),
    );

    this.server.registerTool(
      "device_file_glob",
      {
        description: "Glob-search files on this device.",
        inputSchema: { pattern: z.string(), path: z.string().optional() },
      },
      async ({ pattern, path }) =>
        textResult(await this.fileExecutor.glob(pattern, path ?? null)),
    );

    this.server.registerTool(
      "device_file_grep",
      {
        description: "Grep-search text on this device.",
        inputSchema: {
          pattern: z.string(),
          path: z.string().optional(),
          glob: z.string().optional(),
          max_count: z.number().int().positive().optional(),
          ignore_case: z.boolean().optional(),
        },
      },
      async ({ pattern, path, glob, max_count, ignore_case }) =>
        textResult(
          await this.fileExecutor.grep(
            pattern,
            path ?? null,
            glob ?? null,
            max_count ?? 200,
            Boolean(ignore_case),
          ),
        ),
    );

    this.server.registerTool(
      "device_exec",
      {
        description: "Run a shell command on this device.",
        inputSchema: { command: z.string(), timeout: z.number().int().positive().optional() },
      },
      async ({ command, timeout }) =>
        textResult(await this.commandExecutor.run(command, timeout ?? null)),
    );

    this.server.registerTool(
      "device_web_fetch",
      {
        description: "Fetch a URL from this device's network position.",
        inputSchema: { url: z.string() },
      },
      async ({ url }) => {
        const response = await fetch(url);
        const body = await response.text();
        return textResult({ url, status: response.status, body: body.slice(0, 1024 * 1024) });
      },
    );

    this.server.registerTool(
      "device_browser_action",
      {
        description:
          "Drive this device's browser surface (action: open | navigate | snapshot).",
        inputSchema: { action: z.string(), url: z.string().optional() },
      },
      async ({ action, url }) => {
        if (!this.browserHandler) {
          return errorResult(
            "browser_unavailable",
            "no browser surface on this device (needs the co-browser)",
          );
        }
        const outcome = await this.browserHandler.action(action, { url: url ?? "" });
        return outcome.ok
          ? textResult(outcome.result)
          : errorResult(
              outcome.error?.code ?? "browser_error",
              outcome.error?.message ?? "browser action failed",
            );
      },
    );
  }
}

function textResult(payload: object): {
  content: Array<{ type: "text"; text: string }>;
} {
  return { content: [{ type: "text", text: JSON.stringify(payload) }] };
}

function errorResult(code: string, message: string): {
  content: Array<{ type: "text"; text: string }>;
  isError: true;
} {
  return {
    content: [{ type: "text", text: JSON.stringify({ error: code, message }) }],
    isError: true,
  };
}