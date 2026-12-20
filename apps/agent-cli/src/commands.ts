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

import { DeviceAgent, type DeviceAgentOptions, type DeviceAgentStatus } from "@ovo/device-agent";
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

function agentOptionsFrom(config: AgentCliConfig): DeviceAgentOptions {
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

  const agent = deps.agentFactory(agentOptionsFrom(config), onStatus ?? (() => undefined));
  const cycle = agent.start();

  const stop = () => {
    agent.stop();
  };
  signal?.addEventListener("abort", stop, { once: true });

  await cycle.catch(() => undefined);
  return { ok: true };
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
  const execStart =
    deps.execStart ?? `${process.execPath} ${process.argv[1] ?? "ovo-agent"} start`;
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
  return await new Promise((resolve) => {
    const child = spawn("bash", ["-c", command], { timeout: 30_000 });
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

export { DeviceAgent };