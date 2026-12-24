/**
 * Headless CLI commands — PURE logic with injected dependencies (config
 * store, agent factory, REST fetcher, systemd installer), fully unit-tested
 * without spawning anything.
 *
 * `device.hello` contract (blueprint P3-PR4): the headless client declares
 * `browser: false` explicitly (no co-browser surface); file / terminal /
 * Device MCP capabilities are 100% identical to the graphical desktop client
 * because both run the SAME @ovo/device-agent engine.
 */

import {
  CommandExecutor,
  DeviceAgent,
  DeviceMcpManager,
  FileExecutor,
  FileOAuthSecretStore,
  defaultMcpConfigPath,
  defaultOAuthTokensPath,
  isRemoteEntry,
  isStdioEntry,
  loadMcpConfig,
  saveMcpConfig,
  type DeviceAgentOptions,
  type DeviceAgentStatus,
  type LocalMcpConfigFile,
  type LocalMcpServerEntry,
  type LocalRemoteMcpConfig,
  type LocalServerInfo,
  type LocalStdioMcpConfig,
  type OAuthSecretStore,
} from "@ovo/device-agent";
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";

import { type AgentCliConfig, ConfigStore } from "./config";
import {
  DEFAULT_SERVICE_NAME,
  renderSystemdUnit,
  systemdCommands,
  userUnitPath,
} from "./systemd";

/** Structural agent surface used by the commands (DeviceAgent satisfies it). */
export interface AgentLike {
  start(): Promise<void>;
  stop(): void;
  setPairingCode(code: string): void;
  readonly status: DeviceAgentStatus;
  readonly deviceId: string | null;
  readonly teamId: string | null;
  /** Persistent device credential issued at pairing (QA P1-5). */
  readonly deviceCredential: string | null;
}

export interface CommandDeps {
  config: ConfigStore;
  agentFactory: (
    options: DeviceAgentOptions,
    onStatus: (status: DeviceAgentStatus, detail?: string) => void,
  ) => AgentLike;
  /** REST fetcher for status queries (defaults to global fetch). */
  rest?: (url: string, init?: RequestInit) => Promise<Response>;
  /** Write the systemd unit file (injected in tests). */
  writeUnit?: (path: string, content: string) => void;
  /** Run a shell command (systemctl; injected in tests). */
  run?: (command: string) => Promise<{ ok: boolean; output: string }>;
  /** Resolve the CLI entry command for the unit's ExecStart. */
  execStart?: string;
  /** Local Device MCP manager wired into `start` (created in index.ts). */
  mcpManager?: DeviceMcpManager;
  /** Optional lazy factory (keeps unit tests that inject fake agents spawn-free). */
  mcpManagerFactory?: () => DeviceMcpManager;
  now?: () => Date;
}

export interface PairResult {
  ok: boolean;
  deviceId?: string;
  teamId?: string;
  deviceName?: string;
  error?: string;
}

export interface StatusResult {
  configured: boolean;
  serverUrl?: string;
  deviceName?: string;
  deviceId?: string | null;
  online?: boolean;
  detail?: string;
}

export interface InstallServiceResult {
  ok: boolean;
  unitPath?: string;
  instructions: string[];
  error?: string;
}

/** The headless `device.hello` capability declaration — browser: false. */
export function headlessCapabilities(): {
  allow_exec: boolean;
  allow_file_write: boolean;
  allow_web_fetch: boolean;
  allow_browser: boolean;
} {
  return {
    allow_exec: true,
    allow_file_write: true,
    allow_web_fetch: true,
    allow_browser: false, // no co-browser on a headless Linux client
  };
}

function agentOptionsFrom(
  config: AgentCliConfig,
  mcpManager?: DeviceMcpManager,
): DeviceAgentOptions {
  return {
    serverUrl: config.serverUrl,
    token: config.token,
    // QA P1-5: carry the saved identity + credential so restarts resume the
    // SAME device record in the SAME team (no Personal-Space drift).
    deviceCredential: config.deviceCredential ?? undefined,
    deviceId: config.deviceId ?? undefined,
    teamId: config.teamId ?? undefined,
    pairingCode: config.pairingCode,
    deviceName: config.deviceName,
    platform: config.platform,
    fileRoot: config.fileRoot,
    capabilities: headlessCapabilities(),
    heartbeatIntervalMs: 20_000,
    ...(mcpManager ? { mcpManager } : {}),
  };
}

/**
 * `ovo-agent pair --server <url> --code <code> --name <name> [--token <t>]`
 * Saves the configuration and performs ONE verification pairing attempt:
 * the engine connects over WSS, the server registers the device, and the
 * device id/team id + the persistent device credential are recorded. The
 * engine is then stopped (use `start` to run continuously / under systemd).
 *
 * QA P1-5: `--token` is OPTIONAL — the one-time pairing code alone is enough;
 * the server mints a persistent `ovo_dev_...` credential bound to
 * (device_id, team_id) that `start` reuses on every reconnect.
 */
export async function pairCommand(
  deps: CommandDeps,
  args: {
    server: string;
    code: string;
    name: string;
    token?: string;
    platform?: string;
    fileRoot?: string;
  },
  onlineTimeoutMs = 15_000,
): Promise<PairResult> {
  const existing = deps.config.load();
  const config: AgentCliConfig = {
    serverUrl: args.server,
    token: args.token ?? existing?.token ?? "",
    deviceCredential: existing?.deviceCredential ?? null,
    deviceName: args.name,
    pairingCode: args.code,
    platform: args.platform ?? "linux-headless",
    fileRoot: args.fileRoot ?? existing?.fileRoot ?? process.cwd(),
    deviceId: null,
    teamId: null,
    pairedAt: null,
  };

  const agent = deps.agentFactory(agentOptionsFrom(config), () => undefined);
  const cycle = agent.start();
  try {
    const deadline = Date.now() + onlineTimeoutMs;
    while (Date.now() < deadline) {
      if (agent.status === "online" && agent.deviceId) {
        config.deviceId = agent.deviceId;
        config.teamId = agent.teamId;
        // QA P1-5: persist the freshly minted device credential (shown once).
        if (agent.deviceCredential) {
          config.deviceCredential = agent.deviceCredential;
        }
        config.pairedAt = (deps.now?.() ?? new Date()).toISOString();
        deps.config.save(config);
        return {
          ok: true,
          deviceId: config.deviceId,
          teamId: config.teamId ?? undefined,
          deviceName: config.deviceName,
        };
      }
      if (agent.status === "needs_pairing") {
        return { ok: false, error: "pairing rejected (code used/expired?) — generate a fresh code" };
      }
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
    return { ok: false, error: `pairing timed out after ${onlineTimeoutMs}ms (status=${agent.status})` };
  } finally {
    agent.stop();
    await cycle.catch(() => undefined);
  }
}

/**
 * `ovo-agent start` — run the engine in the FOREGROUND until the abort
 * signal fires (systemd keeps the process alive; the engine owns its own
 * exponential-backoff reconnect loop internally).
 */
export async function startCommand(
  deps: CommandDeps,
  onStatus?: (status: DeviceAgentStatus, detail?: string) => void,
  signal?: AbortSignal,
): Promise<{ ok: boolean; error?: string }> {
  const config = deps.config.load();
  if (!config) return { ok: false, error: "not paired — run `ovo-agent pair` first" };

  const mcpManager = deps.mcpManager ?? deps.mcpManagerFactory?.();
  try {
    if (mcpManager) {
      await mcpManager.loadFromConfig().catch(() => undefined);
    }

    const agent = deps.agentFactory(
      agentOptionsFrom(config, mcpManager),
      onStatus ?? (() => undefined),
    );
    const cycle = agent.start();

    const stop = () => {
      agent.stop();
    };
    signal?.addEventListener("abort", stop, { once: true });

    try {
      await cycle.catch(() => undefined);
      return { ok: true };
    } finally {
      signal?.removeEventListener("abort", stop);
    }
  } finally {
    if (mcpManager) {
      await mcpManager.closeAll().catch(() => undefined);
    }
  }
}

/**
 * `ovo-agent status` — report the local configuration AND query the server
 * for the device's live online state.
 *
 * QA P1-5: with a persistent device credential the probe goes through
 * `/api/v2/devices/me` (no user JWT/PAT required, and the answer always
 * reflects the device's TRUE home team — never Personal Space). Without a
 * credential the legacy personal-space path is used (compat).
 */
export async function statusCommand(deps: CommandDeps): Promise<StatusResult> {
  const config = deps.config.load();
  if (!config) return { configured: false };

  const rest = deps.rest ?? ((url, init) => fetch(url, init));

  if (config.deviceCredential) {
    try {
      const response = await rest(`${config.serverUrl}/api/v2/devices/me`, {
        headers: { Authorization: `Bearer ${config.deviceCredential}` },
      });
      if (!response.ok) {
        return {
          configured: true,
          serverUrl: config.serverUrl,
          deviceName: config.deviceName,
          deviceId: config.deviceId,
          detail: `device probe failed (${response.status})`,
        };
      }
      const me = (await response.json()) as {
        device_id?: string;
        name?: string;
        online?: boolean;
      };
      return {
        configured: true,
        serverUrl: config.serverUrl,
        deviceName: me.name ?? config.deviceName,
        deviceId: me.device_id ?? config.deviceId,
        online: Boolean(me.online),
      };
    } catch (error) {
      return {
        configured: true,
        serverUrl: config.serverUrl,
        deviceName: config.deviceName,
        deviceId: config.deviceId,
        detail: error instanceof Error ? error.message : String(error),
      };
    }
  }

  try {
    const headers = { Authorization: `Bearer ${config.token}` };
    const spaceResponse = await rest(`${config.serverUrl}/api/v2/teams/me/space`, { headers });
    if (!spaceResponse.ok) {
      return {
        configured: true,
        serverUrl: config.serverUrl,
        deviceName: config.deviceName,
        deviceId: config.deviceId,
        detail: `server unreachable or token invalid (${spaceResponse.status})`,
      };
    }
    const space = (await spaceResponse.json()) as { id: string };
    const devicesResponse = await rest(
      `${config.serverUrl}/api/v2/teams/${space.id}/devices`,
      { headers },
    );
    const devices = (await devicesResponse.json()) as Array<{
      id: string;
      name: string;
      online: boolean;
    }>;
    const mine = devices.find((device) => device.id === config.deviceId)
      ?? devices.find((device) => device.name === config.deviceName);
    return {
      configured: true,
      serverUrl: config.serverUrl,
      deviceName: config.deviceName,
      deviceId: mine?.id ?? config.deviceId,
      online: mine?.online ?? false,
    };
  } catch (error) {
    return {
      configured: true,
      serverUrl: config.serverUrl,
      deviceName: config.deviceName,
      deviceId: config.deviceId,
      detail: error instanceof Error ? error.message : String(error),
    };
  }
}

/** `ovo-agent unpair` — stop and forget the local configuration. */
export async function unpairCommand(deps: CommandDeps): Promise<{ ok: boolean }> {
  deps.config.clear();
  return { ok: true };
}

/**
 * `ovo-agent install-service [--service-name <n>] [--install]`
 * Renders the systemd --user unit; with --install writes it to
 * ~/.config/systemd/user/ and enables it.
 */
export async function installServiceCommand(
  deps: CommandDeps,
  args: { serviceName?: string; install?: boolean } = {},
): Promise<InstallServiceResult> {
  const serviceName = args.serviceName ?? DEFAULT_SERVICE_NAME;
  const quoteArg = (value: string): string =>
    `"${value.replace(/\\/g, "\\\\").replace(/"/g, '\\"')}"`;
  const execStart =
    deps.execStart ?? `${quoteArg(process.execPath)} ${quoteArg(process.argv[1] ?? "ovo-agent")} start`;
  const unit = renderSystemdUnit({
    serviceName,
    execStart,
    workingDirectory: process.cwd(),
  });

  if (!args.install) {
    return { ok: true, instructions: [unit, ...systemdCommands(serviceName)] };
  }

  const path = userUnitPath(serviceName);
  try {
    if (deps.writeUnit) {
      deps.writeUnit(path, unit);
    } else {
      mkdirSync(dirname(path), { recursive: true });
      writeFileSync(path, unit, "utf-8");
    }
  } catch (error) {
    return {
      ok: false,
      unitPath: path,
      instructions: systemdCommands(serviceName),
      error: error instanceof Error ? error.message : String(error),
    };
  }

  const run = deps.run ?? defaultRun;
  const instructions: string[] = [];
  for (const command of systemdCommands(serviceName)) {
    const result = await run(command);
    instructions.push(
      `$ ${command}${result.ok ? "" : ` (exit issue: ${result.output.slice(0, 120)})`}`,
    );
  }
  return { ok: true, unitPath: path, instructions };
}

async function defaultRun(command: string): Promise<{ ok: boolean; output: string }> {
  const { spawn } = await import("node:child_process");
  const argv = command.trim().split(/\s+/).filter(Boolean);
  if (argv.length === 0) return { ok: false, output: "empty command" };
  return await new Promise((resolve) => {
    const child = spawn(argv[0], argv.slice(1), { timeout: 30_000, shell: false });
    let output = "";
    child.stdout.on("data", (chunk: Buffer) => {
      output += chunk.toString();
    });
    child.stderr.on("data", (chunk: Buffer) => {
      output += chunk.toString();
    });
    child.on("close", (code) => resolve({ ok: code === 0, output }));
    child.on("error", (error) => resolve({ ok: false, output: error.message }));
  });
}

// ---------------------------------------------------------------------------
// Local MCP (`~/.openoctopus/mcp.json`) management commands
// ---------------------------------------------------------------------------

export interface McpListedServer {
  name: string;
  transport: "stdio" | "http" | "sse";
  disabled: boolean;
  status: string;
  error?: string;
  authUrl?: string;
  toolCount?: number;
  command?: string;
  args?: string[];
  cwd?: string;
  /** Values are masked before leaving this module. */
  env?: Record<string, string>;
  url?: string;
  oauth?: boolean;
  /** Values are masked before leaving this module. */
  headers?: Record<string, string>;
}

export interface McpListResult {
  ok: boolean;
  path: string;
  configPath: string;
  warnings: string[];
  servers: McpListedServer[];
}

export type McpStatusOverrideValue =
  | LocalServerInfo["status"]
  | string
  | Partial<Pick<LocalServerInfo, "status" | "error" | "authUrl" | "toolCount">>;

interface ResolvedStatusOverride {
  status?: string;
  error?: string;
  authUrl?: string;
  toolCount?: number;
}

export type McpStatusOverride =
  | LocalServerInfo[]
  | Map<string, McpStatusOverrideValue>
  | Record<string, McpStatusOverrideValue>
  | ((name: string, entry: LocalMcpServerEntry) => McpStatusOverrideValue | undefined);

export interface McpAddArgs {
  name: string;
  command?: string;
  args?: string[];
  env?: Record<string, string>;
  cwd?: string;
  url?: string;
  transport?: string;
  oauth?: boolean;
  configPath?: string;
}

export interface McpMutationResult {
  ok: boolean;
  configPath: string;
  name: string;
  warnings: string[];
  error?: string;
}

export interface McpRemoveArgs {
  name: string;
  configPath?: string;
}

export interface McpAuthArgs {
  name: string;
  configPath?: string;
  oauthSecretStore?: OAuthSecretStore;
  openUrl?: (url: string) => void | Promise<void>;
  timeoutMs?: number;
}

export interface McpAuthCommandResult {
  ok: boolean;
  status: string;
  tools?: string[];
  authUrl?: string;
  error?: string;
}

function maskValues(values: Record<string, string>): Record<string, string> {
  return Object.fromEntries(Object.keys(values).map((key) => [key, "[redacted]"]));
}

function normalizeOverrideValue(
  value: McpStatusOverrideValue | undefined,
): ResolvedStatusOverride | undefined {
  if (value === undefined) return undefined;
  if (typeof value === "string") return { status: value };
  if (typeof value !== "object" || value === null) return undefined;
  const out: ResolvedStatusOverride = {};
  if (typeof value.status === "string") out.status = value.status;
  if (typeof value.error === "string") out.error = value.error;
  if (typeof value.authUrl === "string") out.authUrl = value.authUrl;
  if (typeof value.toolCount === "number") out.toolCount = value.toolCount;
  return out;
}

function resolveStatusOverride(
  override: McpStatusOverride | undefined,
  name: string,
  entry: LocalMcpServerEntry,
): ResolvedStatusOverride | undefined {
  if (!override) return undefined;
  if (typeof override === "function") {
    return normalizeOverrideValue(override(name, entry));
  }
  if (Array.isArray(override)) {
    const found = override.find(
      (server) => server.name === name || server.name.toLowerCase() === name.toLowerCase(),
    );
    if (!found) return undefined;
    return {
      status: found.status,
      ...(found.error ? { error: found.error } : {}),
      ...(found.authUrl ? { authUrl: found.authUrl } : {}),
      toolCount: found.toolCount,
    };
  }
  if (override instanceof Map) {
    const direct = override.get(name);
    if (direct !== undefined) return normalizeOverrideValue(direct);
    const lower = name.toLowerCase();
    for (const [key, value] of override.entries()) {
      if (key.toLowerCase() === lower) return normalizeOverrideValue(value);
    }
    return undefined;
  }
  const direct = override[name];
  if (direct !== undefined) return normalizeOverrideValue(direct);
  const lower = name.toLowerCase();
  for (const [key, value] of Object.entries(override)) {
    if (key.toLowerCase() === lower) return normalizeOverrideValue(value);
  }
  return undefined;
}

/**
 * `ovo-agent mcp list` — read `mcp.json`, print/return entries + warnings.
 * Header and env values are always masked.
 */
export async function mcpListCommand(
  configPath = defaultMcpConfigPath(),
  statusOverride?: McpStatusOverride,
): Promise<McpListResult> {
  const loaded = loadMcpConfig(configPath);
  const servers: McpListedServer[] = [];
  for (const name of Object.keys(loaded.config.mcpServers).sort()) {
    const entry = loaded.config.mcpServers[name]!;
    const override = resolveStatusOverride(statusOverride, name, entry);
    const disabled = entry.disabled === true;
    const base: McpListedServer = {
      name,
      transport: isRemoteEntry(entry) ? (entry.transport ?? "http") : "stdio",
      disabled,
      status: disabled ? "disabled" : (override?.status ?? "configured"),
      ...(override?.error ? { error: override.error } : {}),
      ...(override?.authUrl ? { authUrl: override.authUrl } : {}),
      ...(override?.toolCount !== undefined ? { toolCount: override.toolCount } : {}),
    };
    if (isRemoteEntry(entry)) {
      base.url = entry.url;
      if (entry.oauth !== undefined) base.oauth = entry.oauth;
      if (entry.headers) base.headers = maskValues(entry.headers);
    } else if (isStdioEntry(entry)) {
      base.command = entry.command;
      if (entry.args) base.args = [...entry.args];
      if (entry.cwd) base.cwd = entry.cwd;
      if (entry.env) base.env = maskValues(entry.env);
    }
    servers.push(base);
  }

  console.log(`MCP config: ${loaded.path}`);
  if (servers.length === 0) {
    console.log("  (no MCP servers configured)");
  }
  for (const server of servers) {
    const target =
      server.transport === "stdio"
        ? `${server.command ?? ""}${server.args?.length ? ` ${server.args.join(" ")}` : ""}`
        : (server.url ?? "");
    const details = [
      server.transport,
      server.status,
      server.toolCount !== undefined ? `${server.toolCount} tools` : "",
    ]
      .filter((part) => part.length > 0)
      .join(", ");
    console.log(`  ${server.name} (${details}) -> ${target}`);
  }
  for (const warning of loaded.warnings) {
    console.log(`  warning: ${warning}`);
  }

  return {
    ok: true,
    path: loaded.path,
    configPath: loaded.path,
    warnings: loaded.warnings,
    servers,
  };
}

/** `ovo-agent mcp add ...` — validate and persist one server entry. */
export async function mcpAddCommand(args: McpAddArgs): Promise<McpMutationResult> {
  const configPath = args.configPath ?? defaultMcpConfigPath();
  const name = args.name.trim();
  if (!name) {
    return { ok: false, configPath, name, warnings: [], error: "server name is required" };
  }
  const hasCommand = typeof args.command === "string" && args.command.trim().length > 0;
  const hasUrl = typeof args.url === "string" && args.url.trim().length > 0;
  if (hasCommand && hasUrl) {
    return {
      ok: false,
      configPath,
      name,
      warnings: [],
      error: "provide either --command (stdio) or --url (remote), not both",
    };
  }
  if (!hasCommand && !hasUrl) {
    return {
      ok: false,
      configPath,
      name,
      warnings: [],
      error: "provide --command (stdio) or --url (remote)",
    };
  }

  let entry: LocalMcpServerEntry;
  if (hasCommand) {
    if (args.args !== undefined && (!Array.isArray(args.args) || args.args.some((a) => typeof a !== "string"))) {
      return { ok: false, configPath, name, warnings: [], error: "args must be an array of strings" };
    }
    if (
      args.env !== undefined &&
      (typeof args.env !== "object" || args.env === null || Object.values(args.env).some((v) => typeof v !== "string"))
    ) {
      return { ok: false, configPath, name, warnings: [], error: "env must be an object of string values" };
    }
    const stdio: LocalStdioMcpConfig = { command: args.command!.trim() };
    if (args.args && args.args.length > 0) stdio.args = [...args.args];
    if (args.env && Object.keys(args.env).length > 0) stdio.env = { ...args.env };
    if (args.cwd && args.cwd.trim().length > 0) stdio.cwd = args.cwd;
    entry = stdio;
  } else {
    const rawUrl = args.url!.trim();
    let parsed: URL;
    try {
      parsed = new URL(rawUrl);
    } catch {
      return { ok: false, configPath, name, warnings: [], error: "url is not a valid URL" };
    }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return { ok: false, configPath, name, warnings: [], error: "url must use http or https" };
    }
    const transport = args.transport ?? "http";
    if (transport !== "http" && transport !== "sse") {
      return {
        ok: false,
        configPath,
        name,
        warnings: [],
        error: 'transport must be "http" or "sse"',
      };
    }
    const remote: LocalRemoteMcpConfig = { url: rawUrl, transport };
    if (args.oauth !== undefined) remote.oauth = Boolean(args.oauth);
    entry = remote;
  }

  const loaded = loadMcpConfig(configPath);
  if (
    loaded.warnings.some(
      (warning) => warning.includes("not valid JSON") || warning.includes("could not read"),
    )
  ) {
    return {
      ok: false,
      configPath,
      name,
      warnings: loaded.warnings,
      error: `existing MCP config at ${configPath} could not be parsed; refusing to overwrite it`,
    };
  }
  const config: LocalMcpConfigFile = {
    mcpServers: { ...loaded.config.mcpServers, [name]: entry },
  };
  try {
    saveMcpConfig(configPath, config);
  } catch (error) {
    return {
      ok: false,
      configPath,
      name,
      warnings: loaded.warnings,
      error: error instanceof Error ? error.message : String(error),
    };
  }
  return { ok: true, configPath, name, warnings: loaded.warnings };
}

/** `ovo-agent mcp remove --name <name>` — delete one entry from `mcp.json`. */
export async function mcpRemoveCommand(args: McpRemoveArgs): Promise<McpMutationResult> {
  const configPath = args.configPath ?? defaultMcpConfigPath();
  const name = args.name.trim();
  if (!name) {
    return { ok: false, configPath, name, warnings: [], error: "server name is required" };
  }
  const loaded = loadMcpConfig(configPath);
  if (!(name in loaded.config.mcpServers)) {
    return {
      ok: false,
      configPath,
      name,
      warnings: loaded.warnings,
      error: `MCP server "${name}" not found in ${configPath}`,
    };
  }
  const mcpServers = { ...loaded.config.mcpServers };
  delete mcpServers[name];
  try {
    saveMcpConfig(configPath, { mcpServers });
  } catch (error) {
    return {
      ok: false,
      configPath,
      name,
      warnings: loaded.warnings,
      error: error instanceof Error ? error.message : String(error),
    };
  }
  return { ok: true, configPath, name, warnings: loaded.warnings };
}

/**
 * `ovo-agent mcp auth --name <name>` — run the loopback OAuth 2.1 flow for
 * one remote `oauth: true` server, printing the authorization URL and result.
 */
export async function mcpAuthCommand(args: McpAuthArgs): Promise<McpAuthCommandResult> {
  const configPath = args.configPath ?? defaultMcpConfigPath();
  const manager = new DeviceMcpManager({
    fileExecutor: new FileExecutor(process.cwd()),
    commandExecutor: new CommandExecutor(process.cwd()),
    mcpConfigPath: configPath,
    oauthSecretStore: args.oauthSecretStore ?? new FileOAuthSecretStore(defaultOAuthTokensPath()),
    openExternalUrl: async (url) => {
      console.log(`Authorize ${args.name} in your browser: ${url}`);
      if (args.openUrl) {
        await args.openUrl(url);
      }
    },
  });
  try {
    const result = await manager.authorizeServer(args.name, args.timeoutMs ?? 180_000);
    if (result.ok) {
      console.log(
        `MCP server "${args.name}" connected (${result.tools?.length ?? 0} tools)`,
      );
    } else {
      console.error(`MCP authorization failed: ${result.error ?? result.status}`);
    }
    return result;
  } finally {
    await manager.closeAll().catch(() => undefined);
  }
}

export { DeviceAgent };