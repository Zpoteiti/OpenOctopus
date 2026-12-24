/**
 * DeviceMcpManager — the local Device MCP surface built on the OFFICIAL
 * `@modelcontextprotocol/sdk` (zero hand-rolled MCP transport).
 *
 * It exposes the device's file / exec / web / browser capabilities as MCP
 * tools (the same ops the cloud Agent reaches through the NATS Device RPC
 * bridge, mirrored locally for MCP clients) AND mounts child MCP servers:
 *
 * - `loadFromConfig()` — reads `~/.openoctopus/mcp.json` (Claude Desktop /
 *   Cursor compatible) and connects local `stdio` as well as remote
 *   Streamable HTTP / SSE MCP servers (with optional loopback OAuth 2.1).
 * - `mountChild()`    — attach a third-party child MCP server over stdio.
 * - `callTool()`      — dispatch one tool call: qualified `server__tool`
 *   names, bare tools across configured/mounted servers, then the native
 *   device tools (the `device.mcp_call` engine path).
 * - `authorizeServer()` — interactive loopback OAuth 2.1 flow for a remote
 *   server in `mcp.json`.
 */

import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";
import {
  AuthRequiredError,
  DeviceOAuthClientProvider,
  FileOAuthSecretStore,
  LoopbackCallbackServer,
  type OAuthSecretStore,
} from "./mcp-oauth";
import { UnauthorizedError } from "@modelcontextprotocol/sdk/client/auth.js";
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { SSEClientTransport } from "@modelcontextprotocol/sdk/client/sse.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import type { Transport } from "@modelcontextprotocol/sdk/shared/transport.js";
import { z } from "zod";

import type { DeviceCapabilities } from "@ovo/protocol";

import type { BrowserHandler } from "./browser-handler";
import { CommandExecutor } from "./command-executor";
import {
  DesktopController,
  resolveDesktopCapabilities,
  type DesktopAdapter,
  type DesktopConfirmCallback,
  type DesktopControllerOptions,
  type DesktopStatusCallback,
  type ExecRunner,
  type PartialDeviceCapabilities,
} from "./desktop";
import { FileExecutor } from "./file-executor";
import {
  defaultMcpConfigPath,
  defaultOAuthTokensPath,
  isRemoteEntry,
  isStdioEntry,
  loadMcpConfig,
  type LocalMcpServerEntry,
  type LocalRemoteMcpConfig,
} from "./mcp-config";

const NATIVE_TOOL_CAPABILITY: Record<string, keyof DeviceCapabilities> = {
  device_exec: "allow_exec",
  device_file_write: "allow_file_write",
  device_file_delete: "allow_file_write",
  device_web_fetch: "allow_web_fetch",
  device_browser_action: "allow_browser",
};

export interface CachedToolInfo {
  name: string;
  qualified_name: string;
  description: string;
  inputSchema: Record<string, unknown>;
}

export type LocalServerTransport = "stdio" | "http" | "sse";
export type LocalServerStatus = "connected" | "error" | "auth_required" | "disabled";

/** Safe public projection of a local MCP server — NO secrets or headers. */
export interface LocalServerInfo {
  name: string;
  transport: LocalServerTransport;
  status: LocalServerStatus;
  error?: string;
  authUrl?: string;
  toolCount: number;
  tools: CachedToolInfo[];
}

export interface ListLocalServersResult {
  configPath: string;
  warnings: string[];
  servers: LocalServerInfo[];
}

export interface AuthorizeServerResult {
  ok: boolean;
  status: string;
  tools?: string[];
  authUrl?: string;
  error?: string;
}

export interface DeviceMcpManagerOptions {
  fileExecutor: FileExecutor;
  commandExecutor: CommandExecutor;
  browserHandler?: BrowserHandler;
  capabilities?: PartialDeviceCapabilities;
  /** Desktop capability switches (default false). */
  allowScreen?: boolean;
  allowInput?: boolean;
  desktopController?: DesktopController;
  desktopAdapter?: DesktopAdapter;
  desktop?: Partial<DesktopControllerOptions>;
  confirmCallback?: DesktopConfirmCallback;
  confirmExecLocally?: boolean;
  gameGuardEnabled?: boolean;
  onDesktopStatus?: DesktopStatusCallback;
  execRunner?: ExecRunner;
  name?: string;
  version?: string;
  mcpConfigPath?: string;
  oauthSecretStore?: OAuthSecretStore;
  openExternalUrl?: (url: string) => void | Promise<void>;
}

export interface MountedChild {
  name: string;
  command: string;
  client: Client;
  tools: CachedToolInfo[];
}

interface ConfigServerRecord {
  name: string;
  entry: LocalMcpServerEntry;
  fingerprint: string;
  transport: LocalServerTransport;
  status: LocalServerStatus;
  error?: string;
  authUrl?: string;
  tools: CachedToolInfo[];
  client: Client | null;
  transportInstance: Transport | null;
  authProvider?: DeviceOAuthClientProvider;
}

interface ConnectedTarget {
  client: Client;
  toolName: string;
  serverName: string;
}

type NativeToolHandler = (args: Record<string, unknown>) => Promise<object>;

export class DeviceMcpManager {
  readonly server: McpServer;

  private readonly fileExecutor: FileExecutor;
  private readonly commandExecutor: CommandExecutor;
  private readonly browserHandler: BrowserHandler | null;
  private readonly desktopController: DesktopController;
  private readonly nativeTools = new Map<string, NativeToolHandler>();
  private readonly children: MountedChild[] = [];
  private readonly configServers = new Map<string, ConfigServerRecord>();
  private readonly oauthSecretStore: OAuthSecretStore;
  private readonly openExternalUrl?: (url: string) => void | Promise<void>;
  private capabilities: PartialDeviceCapabilities | null;
  private configPath: string;
  private configWarnings: string[] = [];

  constructor(options: DeviceMcpManagerOptions) {
    this.fileExecutor = options.fileExecutor;
    this.commandExecutor = options.commandExecutor;
    this.browserHandler = options.browserHandler ?? null;
    this.capabilities = options.capabilities ?? null;
    const desktopOptions = options.desktop ?? {};
    this.desktopController =
      options.desktopController ??
      new DesktopController({
        ...desktopOptions,
        ...(options.allowScreen !== undefined ? { allowScreen: options.allowScreen } : {}),
        ...(options.allowInput !== undefined ? { allowInput: options.allowInput } : {}),
        ...(this.capabilities
          ? {
              capabilities: this.capabilities,
              allowScreen:
                options.allowScreen ??
                desktopOptions.allowScreen ??
                resolveDesktopCapabilities(this.capabilities).allowScreen,
              allowInput:
                options.allowInput ??
                desktopOptions.allowInput ??
                resolveDesktopCapabilities(this.capabilities).allowInput,
            }
          : {}),
        ...(options.desktopAdapter ? { adapter: options.desktopAdapter } : {}),
        ...(options.confirmCallback ? { confirmCallback: options.confirmCallback } : {}),
        ...(options.confirmExecLocally !== undefined
          ? { confirmExecLocally: options.confirmExecLocally }
          : {}),
        ...(options.gameGuardEnabled !== undefined
          ? { gameGuardEnabled: options.gameGuardEnabled }
          : {}),
        ...(options.onDesktopStatus ? { onStatus: options.onDesktopStatus } : {}),
        ...(options.execRunner ? { execRunner: options.execRunner } : {}),
      });
    if (options.desktopController && (options.allowScreen !== undefined || options.allowInput !== undefined || this.capabilities)) {
      this.desktopController.updateCapabilities({
        ...(this.capabilities ?? {}),
        ...(options.allowScreen !== undefined ? { allowScreen: options.allowScreen } : {}),
        ...(options.allowInput !== undefined ? { allowInput: options.allowInput } : {}),
      });
    }
    this.configPath = options.mcpConfigPath ?? defaultMcpConfigPath();
    this.oauthSecretStore = options.oauthSecretStore ?? new FileOAuthSecretStore(defaultOAuthTokensPath());
    this.openExternalUrl = options.openExternalUrl;
    this.server = new McpServer({
      name: options.name ?? "ovo-device-mcp",
      version: options.version ?? "0.1.0",
    });
    this._registerNativeTools();
  }

  /** Return the underlying DesktopController so host shells can wire live toggles. */
  getDesktopController(): DesktopController {
    return this.desktopController;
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

  // -- local mcp.json configuration ---------------------------------------------

  /**
   * Load `mcp.json` and mount all enabled servers independently. Removed or
   * changed config entries are torn down; manual `mountChild` servers are
   * untouched. Per-server failures are captured on the server record and
   * never reject the whole load.
   */
  async loadFromConfig(configPath?: string): Promise<void> {
    const targetPath = configPath ?? this.configPath;
    this.configPath = targetPath;
    const loaded = loadMcpConfig(targetPath);
    this.configWarnings = loaded.warnings;
    const entries = loaded.config.mcpServers;

    // Tear down config-managed entries that disappeared.
    for (const [name, record] of [...this.configServers.entries()]) {
      if (!(name in entries)) {
        await this.closeRecord(record);
        this.configServers.delete(name);
      }
    }

    const toConnect: ConfigServerRecord[] = [];
    for (const [name, entry] of Object.entries(entries)) {
      const fingerprint = stableStringify(entry);
      const existing = this.configServers.get(name);
      if (existing && existing.fingerprint === fingerprint) {
        if (entry.disabled) {
          if (existing.status !== "disabled" || existing.client) {
            await this.closeRecord(existing);
          }
          existing.status = "disabled";
          existing.error = undefined;
          existing.authUrl = undefined;
          existing.tools = [];
          continue;
        }
        if (existing.status === "connected" && existing.client) {
          continue;
        }
        // Unchanged but previously failed/auth_required: retry on reload.
        await this.closeRecord(existing);
        existing.entry = entry;
        existing.transport = transportForEntry(entry);
        existing.error = undefined;
        existing.authUrl = undefined;
        existing.authProvider = undefined;
        existing.tools = [];
        toConnect.push(existing);
        continue;
      }

      if (existing) {
        await this.closeRecord(existing);
      }
      const record: ConfigServerRecord = {
        name,
        entry,
        fingerprint,
        transport: transportForEntry(entry),
        status: entry.disabled ? "disabled" : "error",
        tools: [],
        client: null,
        transportInstance: null,
      };
      this.configServers.set(name, record);
      if (!entry.disabled) {
        toConnect.push(record);
      }
    }

    await Promise.allSettled(
      toConnect.map(async (record) => {
        await this.connectConfigEntry(record);
      }),
    );
  }

  /** Alias kept for callers that express config refresh as a reload. */
  async reloadConfig(configPath?: string): Promise<void> {
    await this.loadFromConfig(configPath);
  }

  /**
   * Interactive loopback OAuth 2.1 authorization for one remote server in
   * `mcp.json` (`oauth: true`). Never hangs waiting for a browser: startup
   * uses a non-interactive sentinel, while this method runs the full flow.
   */
  async authorizeServer(name: string, timeoutMs = 180_000): Promise<AuthorizeServerResult> {
    const loaded = loadMcpConfig(this.configPath);
    this.configWarnings = loaded.warnings;
    const entry = loaded.config.mcpServers[name];
    if (!entry) {
      return { ok: false, status: "error", error: `MCP server "${name}" not found in ${this.configPath}` };
    }
    if (entry.disabled) {
      return { ok: false, status: "disabled", error: `MCP server "${name}" is disabled` };
    }
    if (!isRemoteEntry(entry)) {
      return {
        ok: false,
        status: "error",
        error: `MCP server "${name}" is not a remote (http/sse) server`,
      };
    }
    if (entry.oauth !== true) {
      return {
        ok: false,
        status: "error",
        error: `MCP server "${name}" does not enable OAuth (set "oauth": true)`,
      };
    }

    const existing = this.configServers.get(name);
    if (existing) {
      await this.closeRecord(existing);
      existing.tools = [];
      existing.error = undefined;
    }

    const loopback = new LoopbackCallbackServer();
    let callbackPromise: Promise<{ code: string; state?: string }> | null = null;
    let authUrl: string | undefined;
    try {
      await loopback.start();
      const provider = new DeviceOAuthClientProvider({
        serverKey: name,
        serverName: name,
        redirectUrl: loopback.redirectUrl,
        store: this.oauthSecretStore,
        onAuthUrl: (url) => {
          authUrl = url;
        },
        openUrl: async (url) => {
          authUrl = url;
          try {
            await this.openExternalUrl?.(url);
          } catch {
            // Opening the system browser is best effort; the loopback flow
            // still works if the user opens the captured URL manually.
          }
        },
      });
      const expectedState = provider.state();
      callbackPromise = loopback.waitForCallback(expectedState, timeoutMs);
      callbackPromise.catch(() => undefined);

      const transport = this.createRemoteTransport(entry, provider);
      const client = new Client({ name: `ovo-device-${name}`, version: "0.1.0" });
      let needsAuth = false;
      try {
        await client.connect(transport);
      } catch (error) {
        if (error instanceof AuthRequiredError || error instanceof UnauthorizedError) {
          needsAuth = true;
        } else {
          await safeClose(client, transport);
          const message = sanitizeError(error, entry);
          this.updateRecordAfterAuth(name, entry, {
            status: "error",
            error: message,
            authUrl,
            tools: [],
            client: null,
            transport: null,
            authProvider: provider,
          });
          return { ok: false, status: "error", authUrl, error: message };
        }
      }

      if (!needsAuth) {
        const tools = await this.fetchTools(name, client);
        this.updateRecordAfterAuth(name, entry, {
          status: "connected",
          authUrl,
          tools,
          client,
          transport,
          authProvider: provider,
        });
        return {
          ok: true,
          status: "connected",
          tools: tools.map((tool) => tool.name),
          ...(authUrl ? { authUrl } : {}),
        };
      }

      let callback: { code: string; state?: string };
      try {
        callback = await callbackPromise;
      } catch (error) {
        await safeClose(client, transport);
        const message = sanitizeError(error, entry);
        const status = /timed out/i.test(message) ? "auth_required" : "error";
        this.updateRecordAfterAuth(name, entry, {
          status,
          error: message,
          authUrl,
          tools: [],
          client: null,
          transport: null,
          authProvider: provider,
        });
        return { ok: false, status, authUrl, error: message };
      }

      try {
        await transport.finishAuth(callback.code);
      } catch (error) {
        await safeClose(client, transport);
        const message = sanitizeError(error, entry);
        this.updateRecordAfterAuth(name, entry, {
          status: "error",
          error: message,
          authUrl,
          tools: [],
          client: null,
          transport: null,
          authProvider: provider,
        });
        return { ok: false, status: "error", authUrl, error: message };
      }

      await safeClose(client, transport);
      const freshTransport = this.createRemoteTransport(entry, provider);
      const freshClient = new Client({ name: `ovo-device-${name}`, version: "0.1.0" });
      try {
        await freshClient.connect(freshTransport);
        const tools = await this.fetchTools(name, freshClient);
        this.updateRecordAfterAuth(name, entry, {
          status: "connected",
          authUrl,
          tools,
          client: freshClient,
          transport: freshTransport,
          authProvider: provider,
        });
        return {
          ok: true,
          status: "connected",
          tools: tools.map((tool) => tool.name),
          ...(authUrl ? { authUrl } : {}),
        };
      } catch (error) {
        await safeClose(freshClient, freshTransport);
        const message = sanitizeError(error, entry);
        this.updateRecordAfterAuth(name, entry, {
          status: "error",
          error: message,
          authUrl,
          tools: [],
          client: null,
          transport: null,
          authProvider: provider,
        });
        return { ok: false, status: "error", authUrl, error: message };
      }
    } finally {
      await loopback.close().catch(() => undefined);
      await callbackPromise?.catch(() => undefined);
    }
  }

  /** Safe list of configured servers + manually mounted children. */
  listLocalServers(): ListLocalServersResult {
    return {
      configPath: this.configPath,
      warnings: [...this.configWarnings],
      servers: this.buildServerInfos(),
    };
  }

  /** Re-fetch `listTools()` from one or all connected servers. */
  async refreshTools(serverName?: string): Promise<void> {
    const filter = serverName?.trim().toLowerCase();
    const matches = (name: string): boolean =>
      filter === undefined || filter.length === 0 || name.toLowerCase() === filter;

    for (const record of this.configServers.values()) {
      if (!matches(record.name) || record.status !== "connected" || !record.client) continue;
      try {
        record.tools = await this.fetchTools(record.name, record.client);
        record.error = undefined;
      } catch (error) {
        record.error = sanitizeError(error, record.entry);
      }
    }
    for (const child of this.children) {
      if (!matches(child.name)) continue;
      try {
        child.tools = await this.fetchTools(child.name, child.client);
      } catch {
        // Keep the last good cache on refresh failure.
      }
    }
  }

  // -- child MCP servers (third-party stdio) -------------------------------------

  /** Mount a child MCP server (e.g. any third-party `mcp` command over stdio). Returns the
   *  child's advertised tool names (the mount confirmation for the UI card). */
  async mountChild(name: string, command: string, args: string[] = []): Promise<string[]> {
    const transport = new StdioClientTransport({ command, args });
    const client = new Client({ name: `ovo-child-${name}`, version: "0.1.0" });
    await client.connect(transport);
    const tools = await this.fetchTools(name, client);
    this.children.push({ name, command, client, tools });
    return tools.map((tool) => tool.name);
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

  setCapabilities(capabilities: PartialDeviceCapabilities): void {
    const previous = this.capabilities ?? {};
    const merged: PartialDeviceCapabilities = { ...previous, ...capabilities };
    for (const key of ["allow_screen", "allow_input", "allowScreen", "allowInput"] as const) {
      if (capabilities[key] === undefined && previous[key] !== undefined) {
        (merged as Record<string, unknown>)[key] = previous[key];
      }
    }
    this.capabilities = merged;
    this.desktopController.updateCapabilities(merged);
  }

  /** Close every config-managed and manually mounted child connection. */
  async closeAll(): Promise<void> {
    const records = [...this.configServers.values()];
    await Promise.allSettled(
      records.map(async (record) => {
        const hadClient = record.client !== null;
        await this.closeRecord(record);
        if (hadClient) {
          record.status = "error";
          record.error = "connection closed";
          record.tools = [];
        }
      }),
    );
    const children = this.children.splice(0, this.children.length);
    await Promise.allSettled(
      children.map(async (child) => {
        await child.client.close().catch(() => undefined);
      }),
    );
  }

  /**
   * Dispatch one tool call: qualified `server__tool` names, bare tools across
   * connected configured/mounted servers, then the native device tools. This
   * is the engine behind the v4 `device.mcp_call` op, so the cloud Agent
   * reaches local `mcp.json` servers, mounted children and native desktop tools
   * through `target_device`.
   */
  async callTool(tool: string, args: Record<string, unknown>): Promise<object> {
    const qualified = await this.findQualifiedTool(tool);
    if (qualified) {
      const result = await qualified.client.callTool({
        name: qualified.toolName,
        arguments: args,
      });
      return parseMcpResult(result);
    }

    const bare = await this.findBareServerTool(tool);
    if (bare) {
      const result = await bare.client.callTool({
        name: bare.toolName,
        arguments: args,
      });
      return parseMcpResult(result);
    }

    for (const child of this.children) {
      if (!child.tools.some((candidate) => candidate.name === tool)) {
        try {
          const listed = await child.client.listTools();
          child.tools = mapTools(child.name, listed.tools);
        } catch {
          continue;
        }
      }
      if (child.tools.some((candidate) => candidate.name === tool)) {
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

  // -- internals -----------------------------------------------------------------

  private async connectConfigEntry(record: ConfigServerRecord): Promise<void> {
    record.status = "error";
    record.error = undefined;
    record.authUrl = undefined;
    record.authProvider = undefined;
    record.tools = [];
    if (record.entry.disabled) {
      record.status = "disabled";
      return;
    }

    let transport: Transport;
    let authProvider: DeviceOAuthClientProvider | undefined;
    if (isRemoteEntry(record.entry)) {
      if (record.entry.oauth) {
        authProvider = new DeviceOAuthClientProvider({
          serverKey: record.name,
          serverName: record.name,
          redirectUrl: "http://127.0.0.1/callback",
          store: this.oauthSecretStore,
          onAuthUrl: (url) => {
            record.authUrl = url;
          },
          openUrl: () => {
            throw new AuthRequiredError();
          },
        });
        record.authProvider = authProvider;
      }
      transport = this.createRemoteTransport(record.entry, authProvider);
    } else if (isStdioEntry(record.entry)) {
      transport = new StdioClientTransport({
        command: record.entry.command,
        args: record.entry.args ?? [],
        env: buildEnv(record.entry.env),
        ...(record.entry.cwd ? { cwd: record.entry.cwd } : {}),
      });
    } else {
      record.status = "error";
      record.error = "invalid MCP server entry";
      return;
    }

    const client = new Client({ name: `ovo-device-${record.name}`, version: "0.1.0" });
    try {
      await client.connect(transport);
      const tools = await this.fetchTools(record.name, client);
      record.client = client;
      record.transportInstance = transport;
      record.tools = tools;
      record.status = "connected";
      record.error = undefined;
      record.authUrl = undefined;
    } catch (error) {
      await safeClose(client, transport);
      record.client = null;
      record.transportInstance = null;
      record.tools = [];
      const oauthRemote = isRemoteEntry(record.entry) && record.entry.oauth === true;
      if (
        oauthRemote &&
        (error instanceof AuthRequiredError || error instanceof UnauthorizedError)
      ) {
        record.status = "auth_required";
        record.error = "authorization required";
      } else {
        record.status = "error";
        record.error = sanitizeError(error, record.entry);
      }
    }
  }

  private createRemoteTransport(
    entry: LocalRemoteMcpConfig,
    authProvider?: DeviceOAuthClientProvider,
  ): StreamableHTTPClientTransport | SSEClientTransport {
    const headers =
      entry.headers && Object.keys(entry.headers).length > 0 ? { ...entry.headers } : undefined;
    const options: {
      requestInit?: RequestInit;
      authProvider?: DeviceOAuthClientProvider;
    } = {};
    if (headers) options.requestInit = { headers };
    if (authProvider) options.authProvider = authProvider;
    if (entry.transport === "sse") {
      return new SSEClientTransport(new URL(entry.url), options);
    }
    return new StreamableHTTPClientTransport(new URL(entry.url), options);
  }

  private async fetchTools(serverName: string, client: Client): Promise<CachedToolInfo[]> {
    const result = await client.listTools();
    return mapTools(serverName, result.tools);
  }

  private async closeRecord(record: ConfigServerRecord): Promise<void> {
    const client = record.client;
    const transport = record.transportInstance;
    record.client = null;
    record.transportInstance = null;
    await safeClose(client, transport);
  }

  private updateRecordAfterAuth(
    name: string,
    entry: LocalRemoteMcpConfig,
    patch: {
      status: LocalServerStatus;
      error?: string;
      authUrl?: string;
      tools: CachedToolInfo[];
      client: Client | null;
      transport: Transport | null;
      authProvider?: DeviceOAuthClientProvider;
    },
  ): void {
    const fingerprint = stableStringify(entry);
    let record = this.configServers.get(name);
    if (!record) {
      record = {
        name,
        entry,
        fingerprint,
        transport: transportForEntry(entry),
        status: patch.status,
        tools: patch.tools,
        client: patch.client,
        transportInstance: patch.transport,
        authProvider: patch.authProvider,
      };
      this.configServers.set(name, record);
    }
    record.entry = entry;
    record.fingerprint = fingerprint;
    record.transport = transportForEntry(entry);
    record.status = patch.status;
    record.error = patch.error;
    record.authUrl = undefined;
    record.tools = patch.tools;
    record.client = patch.client;
    record.transportInstance = patch.transport;
    record.authProvider = patch.authProvider;
    if (patch.status !== "connected" && patch.authUrl) {
      record.authUrl = patch.authUrl;
    }
  }

  private buildServerInfos(): LocalServerInfo[] {
    const infos: LocalServerInfo[] = [];
    for (const record of this.configServers.values()) {
      infos.push(projectServer(record.name, record.transport, record.status, record.tools, record.error, record.authUrl));
    }
    for (const child of this.children) {
      if (this.configServers.has(child.name)) continue;
      infos.push(projectServer(child.name, "stdio", "connected", child.tools));
    }
    return infos;
  }

  private async findQualifiedTool(tool: string): Promise<ConnectedTarget | null> {
    for (const record of this.configServers.values()) {
      if (record.status !== "connected" || !record.client) continue;
      const prefix = `${record.name}__`;
      if (!tool.startsWith(prefix)) continue;
      const toolName = tool.slice(prefix.length);
      if (!toolName) continue;
      if (!record.tools.some((candidate) => candidate.name === toolName)) {
        try {
          record.tools = await this.fetchTools(record.name, record.client);
        } catch {
          // fall through: cached tools still authoritative if refresh failed
        }
      }
      if (record.tools.some((candidate) => candidate.name === toolName)) {
        return { client: record.client, toolName, serverName: record.name };
      }
    }
    for (const child of this.children) {
      const prefix = `${child.name}__`;
      if (!tool.startsWith(prefix)) continue;
      const toolName = tool.slice(prefix.length);
      if (!toolName) continue;
      if (!child.tools.some((candidate) => candidate.name === toolName)) {
        try {
          const listed = await child.client.listTools();
          child.tools = mapTools(child.name, listed.tools);
        } catch {
          // ignore refresh failure
        }
      }
      if (child.tools.some((candidate) => candidate.name === toolName)) {
        return { client: child.client, toolName, serverName: child.name };
      }
    }
    return null;
  }

  private async findBareServerTool(tool: string): Promise<ConnectedTarget | null> {
    for (const record of this.configServers.values()) {
      if (record.status !== "connected" || !record.client) continue;
      if (!record.tools.some((candidate) => candidate.name === tool)) {
        try {
          record.tools = await this.fetchTools(record.name, record.client);
        } catch {
          // ignore refresh failure
        }
      }
      if (record.tools.some((candidate) => candidate.name === tool)) {
        return { client: record.client, toolName: tool, serverName: record.name };
      }
    }
    return null;
  }

  private deviceMcpList(args: Record<string, unknown>): object {
    const serverFilter = strArg(args.server).trim().toLowerCase();
    const query = strArg(args.query).trim().toLowerCase();
    const servers = this.buildServerInfos()
      .filter((server) => !serverFilter || server.name.toLowerCase() === serverFilter)
      .map((server) => {
        const tools = query
          ? server.tools.filter((tool) =>
              [tool.name, tool.qualified_name, tool.description].some((value) =>
                value.toLowerCase().includes(query),
              ),
            )
          : server.tools;
        return { ...server, tools, toolCount: tools.length };
      });
    return {
      servers,
      config_path: this.configPath,
      warnings: [...this.configWarnings],
    };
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
        let parsed: URL;
        try {
          parsed = new URL(url);
        } catch {
          throw new Error("Invalid URL");
        }
        if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
          throw new Error(`Disallowed URL scheme: ${parsed.protocol}`);
        }
        const response = await fetch(parsed.toString());
        const body = await response.text();
        return { url: parsed.toString(), status: response.status, body: body.slice(0, 1024 * 1024) };
      },
    );

    this._registerNativeTool(
      "device_browser_action",
      "Drive this device's browser surface (co-browser actions: open / navigate / snapshot / click / type / press / scroll / screenshot / evaluate / tabs.list / tabs.open / tabs.close / wait).",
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
        script: z.string().optional(),
        selector: z.string().optional(),
        wait_text: z.string().optional(),
        wait_url: z.string().optional(),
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

    // -- native desktop control tools (additive extension v1) ---------------------

    this._registerNativeTool(
      "desktop_screen_capture",
      "Capture this device's screen (optionally a region) with frame-diff suppression and content-addressed caching. Requires allow_screen.",
      {
        max_dim: z.number().int().positive().optional(),
        quality: z.number().int().min(1).max(100).optional(),
        diff_threshold: z.number().min(0).max(1).optional(),
        force_full: z.boolean().optional(),
        region: z
          .object({
            x: z.number(),
            y: z.number(),
            width: z.number().positive(),
            height: z.number().positive(),
          })
          .optional(),
      },
      async (args) => this.desktopController.handleTool("desktop_screen_capture", args),
    );

    this._registerNativeTool(
      "desktop_input_elements",
      "Read the accessibility/UI automation tree of the active desktop (password fields are filtered). Requires allow_screen.",
      {
        max_depth: z.number().int().positive().optional(),
        max_elements: z.number().int().positive().optional(),
      },
      async (args) => this.desktopController.handleTool("desktop_input_elements", args),
    );

    this._registerNativeTool(
      "desktop_input_click",
      "Click at normalized 0..1000 screen coordinates. Requires allow_input.",
      {
        x: z.number().min(0).max(1000),
        y: z.number().min(0).max(1000),
        button: z.enum(["left", "right", "middle"]).optional(),
        double: z.boolean().optional(),
        modifiers: z.array(z.string()).optional(),
        label: z.string().optional(),
      },
      async (args) => this.desktopController.handleTool("desktop_input_click", args),
    );

    this._registerNativeTool(
      "desktop_input_scroll",
      "Scroll at normalized 0..1000 screen coordinates. Requires allow_input.",
      {
        x: z.number().min(0).max(1000),
        y: z.number().min(0).max(1000),
        delta_x: z.number().optional(),
        delta_y: z.number(),
      },
      async (args) => this.desktopController.handleTool("desktop_input_scroll", args),
    );

    this._registerNativeTool(
      "desktop_input_type",
      "Type text into the focused application, optionally submitting with Return. Requires allow_input.",
      {
        text: z.string(),
        submit: z.boolean().optional(),
      },
      async (args) => this.desktopController.handleTool("desktop_input_type", args),
    );

    this._registerNativeTool(
      "desktop_input_hotkey",
      "Press a key combination (dangerous combos require device-side confirmation). Requires allow_input.",
      {
        keys: z.array(z.string()).min(1),
        confirmed: z.boolean().optional(),
      },
      async (args) => this.desktopController.handleTool("desktop_input_hotkey", args),
    );

    this._registerNativeTool(
      "desktop_fast_action",
      "Run a deterministic local desktop fast action (open_app / focus_window / media_play_pause / volume_mute / copy / paste / lock_screen). Requires allow_input.",
      {
        action: z.enum([
          "open_app",
          "focus_window",
          "media_play_pause",
          "volume_mute",
          "copy",
          "paste",
          "lock_screen",
        ]),
        target: z.string().optional(),
        confirmed: z.boolean().optional(),
      },
      async (args) => this.desktopController.handleTool("desktop_fast_action", args),
    );

    this._registerNativeTool(
      "device_mcp_list",
      "List local MCP servers configured in ~/.openoctopus/mcp.json (and mounted children) with their tools. Optionally filter by server or query, and refresh tool lists.",
      {
        query: z.string().optional(),
        server: z.string().optional(),
        refresh: z.boolean().optional(),
      },
      async (args) => {
        if (args.refresh === true) {
          const serverArg = strArg(args.server).trim();
          await this.refreshTools(serverArg.length > 0 ? serverArg : undefined);
        }
        return this.deviceMcpList(args);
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

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function mapTools(
  serverName: string,
  tools: Array<{
    name: string;
    description?: string;
    inputSchema?: unknown;
  }>,
): CachedToolInfo[] {
  return tools.map((tool) => ({
    name: tool.name,
    qualified_name: `${serverName}__${tool.name}`,
    description: tool.description ?? "",
    inputSchema: isPlainObject(tool.inputSchema)
      ? (tool.inputSchema as Record<string, unknown>)
      : { type: "object", properties: {} },
  }));
}

function projectServer(
  name: string,
  transport: LocalServerTransport,
  status: LocalServerStatus,
  tools: CachedToolInfo[],
  error?: string,
  authUrl?: string,
): LocalServerInfo {
  const safeTools = tools.map((tool) => ({
    ...tool,
    inputSchema: { ...tool.inputSchema },
  }));
  return {
    name,
    transport,
    status,
    ...(error ? { error } : {}),
    ...(authUrl ? { authUrl } : {}),
    toolCount: safeTools.length,
    tools: safeTools,
  };
}

function transportForEntry(entry: LocalMcpServerEntry): LocalServerTransport {
  if (isRemoteEntry(entry)) {
    return entry.transport === "sse" ? "sse" : "http";
  }
  return "stdio";
}

function buildEnv(extra?: Record<string, string>): Record<string, string> {
  const inherited = Object.fromEntries(
    Object.entries(process.env).filter(
      (pair): pair is [string, string] =>
        typeof pair[1] === "string" && !pair[0].toUpperCase().startsWith("OVO_"),
    ),
  );
  return { ...inherited, ...(extra ?? {}) };
}

function stableStringify(value: unknown): string {
  if (Array.isArray(value)) {
    return `[${value.map((item) => stableStringify(item)).join(",")}]`;
  }
  if (isPlainObject(value)) {
    const keys = Object.keys(value)
      .filter((key) => value[key] !== undefined)
      .sort();
    return `{${keys
      .map((key) => `${JSON.stringify(key)}:${stableStringify(value[key])}`)
      .join(",")}}`;
  }
  return JSON.stringify(value) ?? "undefined";
}

function sanitizeError(error: unknown, entry?: LocalMcpServerEntry): string {
  let message = error instanceof Error ? error.message : String(error);
  if (entry && isRemoteEntry(entry) && entry.headers) {
    for (const value of Object.values(entry.headers)) {
      if (value && value.length >= 3) {
        message = message.split(value).join("[redacted]");
      }
    }
  }
  message = message.replace(/Bearer\s+[A-Za-z0-9._~+/=-]+/gi, "Bearer [redacted]");
  message = message.replace(
    /(access_token|refresh_token|client_secret|id_token|token|api_key)=([^&\s]+)/gi,
    "$1=[redacted]",
  );
  message = message.replace(/(authorization|cookie)\s*[:=]\s*[^\s,;]+/gi, "$1: [redacted]");
  return message.slice(0, 500);
}

async function safeClose(client: Client | null, transport: Transport | null): Promise<void> {
  if (client) {
    await client.close().catch(() => undefined);
  }
  if (transport) {
    await transport.close().catch(() => undefined);
  }
}
