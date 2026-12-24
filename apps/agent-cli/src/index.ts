/**
 * ovo-agent — the OpenOctopus v2 headless Linux CLI (4th client form
 * factor). ZERO Electron/X11/Wayland; 100% of the device capabilities come
 * from the shared @ovo/device-agent engine (identical to the graphical
 * desktop client).
 *
 *   ovo-agent pair   --server <url> --code <code> --name <name> [--token <t>] [--platform <p>] [--file-root <path>]
 *   ovo-agent start
 *   ovo-agent status
 *   ovo-agent unpair
 *   ovo-agent install-service [--service-name <n>] [--install]
 */

import { parseArgs as nodeParseArgs } from "node:util";

import {
  CommandExecutor,
  DeviceAgent,
  DeviceMcpManager,
  FileExecutor,
  FileOAuthSecretStore,
  defaultMcpConfigPath,
  defaultOAuthTokensPath,
  type DeviceAgentOptions,
  type DeviceAgentStatus,
} from "@ovo/device-agent";

import {
  installServiceCommand,
  mcpAddCommand,
  mcpAuthCommand,
  mcpListCommand,
  mcpRemoveCommand,
  pairCommand,
  startCommand,
  statusCommand,
  unpairCommand,
  type CommandDeps,
} from "./commands";
import { ConfigStore, defaultConfigPath } from "./config";

interface ParsedArgs {
  command: string;
  flags: Record<string, string>;
  booleanFlags: Set<string>;
  positionals: string[];
}

const CLI_OPTIONS = {
  server: { type: "string" },
  code: { type: "string" },
  name: { type: "string" },
  token: { type: "string" },
  platform: { type: "string" },
  "file-root": { type: "string" },
  "service-name": { type: "string" },
  install: { type: "boolean" },
  config: { type: "string" },
  command: { type: "string" },
  args: { type: "string" },
  env: { type: "string" },
  cwd: { type: "string" },
  url: { type: "string" },
  transport: { type: "string" },
  oauth: { type: "boolean" },
  timeout: { type: "string" },
} as const;

export function parseArgs(argv: string[]): ParsedArgs {
  const command = argv[0] ?? "";
  const flags: Record<string, string> = {};
  const booleanFlags = new Set<string>();
  const { values, positionals } = nodeParseArgs({
    args: argv.slice(1),
    options: CLI_OPTIONS,
    allowPositionals: true,
    strict: false,
  });
  for (const [key, value] of Object.entries(values)) {
    if (typeof value === "string") {
      flags[key] = value;
    } else if (value === true) {
      booleanFlags.add(key);
    }
  }
  return { command, flags, booleanFlags, positionals };
}

export function renderHelp(): string {
  return [
    "ovo-agent — OpenOctopus v2 headless Linux device client",
    "",
    "Usage:",
    "  ovo-agent pair --server <url> --code <code> --name <name> [--token <t>] [--platform <p>] [--file-root <path>]",
    "                pair with the one-time code alone (no --token needed); a persistent",
    "                device credential bound to (device_id, team_id) is stored for restarts.",
    "  ovo-agent start                              run the device engine in the foreground",
    "  ovo-agent status                             local config + server-side online state",
    "  ovo-agent unpair                             forget the local configuration",
    "  ovo-agent install-service [--service-name <n>] [--install]   systemd --user unit",
    "  ovo-agent mcp list [--config <path>]         list local mcp.json servers (secrets masked)",
    "  ovo-agent mcp add --name <n> (--command <cmd> [--args <json|words>] [--env <json|K=V,...>] [--cwd <dir>]",
    "                               | --url <url> [--transport http|sse] [--oauth]) [--config <path>]",
    "  ovo-agent mcp remove --name <n> [--config <path>]   remove one local MCP server",
    "  ovo-agent mcp auth --name <n> [--config <path>] [--timeout <ms>]   loopback OAuth 2.1 login",
    "",
    "The headless client declares browser: false (no co-browser); file /",
    "terminal / Device MCP capabilities are identical to the desktop client.",
  ].join("\n");
}

function buildDeps(): CommandDeps {
  const config = new ConfigStore(defaultConfigPath());
  const saved = config.load();
  const root = saved?.fileRoot ?? process.cwd();
  const mcpManager = new DeviceMcpManager({
    fileExecutor: new FileExecutor(root),
    commandExecutor: new CommandExecutor(root),
    mcpConfigPath: defaultMcpConfigPath(),
    oauthSecretStore: new FileOAuthSecretStore(defaultOAuthTokensPath()),
  });
  return {
    config,
    agentFactory: (options: DeviceAgentOptions, onStatus) =>
      new DeviceAgent({ ...options, onStatusChange: onStatus }),
    mcpManager,
  };
}

function parseArgsFlag(raw?: string): string[] | undefined {
  if (raw === undefined) return undefined;
  const trimmed = raw.trim();
  if (!trimmed) return [];
  if (trimmed.startsWith("[")) {
    let parsed: unknown;
    try {
      parsed = JSON.parse(trimmed);
    } catch {
      throw new Error("--args must be a JSON string array or whitespace-separated words");
    }
    if (!Array.isArray(parsed) || parsed.some((item) => typeof item !== "string")) {
      throw new Error("--args must be a JSON string array or whitespace-separated words");
    }
    return parsed as string[];
  }
  return trimmed.split(/\s+/).filter((part) => part.length > 0);
}

function parseEnvFlag(raw?: string): Record<string, string> | undefined {
  if (raw === undefined) return undefined;
  const trimmed = raw.trim();
  if (!trimmed) return {};
  if (trimmed.startsWith("{")) {
    let parsed: unknown;
    try {
      parsed = JSON.parse(trimmed);
    } catch {
      throw new Error('--env must be a JSON object of strings or "KEY=VALUE,KEY2=VALUE2"');
    }
    if (
      typeof parsed !== "object" ||
      parsed === null ||
      Array.isArray(parsed) ||
      Object.values(parsed).some((value) => typeof value !== "string")
    ) {
      throw new Error('--env must be a JSON object of strings or "KEY=VALUE,KEY2=VALUE2"');
    }
    return parsed as Record<string, string>;
  }
  const out: Record<string, string> = {};
  for (const part of trimmed.split(",")) {
    const eq = part.indexOf("=");
    if (eq <= 0) {
      throw new Error('--env entries must look like KEY=VALUE');
    }
    out[part.slice(0, eq).trim()] = part.slice(eq + 1);
  }
  return out;
}

export async function main(argv: string[]): Promise<number> {
  const { command, flags, booleanFlags, positionals } = parseArgs(argv);

  if (command === "--help" || command === "-h" || command === "" || command === "help") {
    console.log(renderHelp());
    return 0;
  }

  if (command === "--version" || command === "-v") {
    console.log("ovo-agent 0.1.0 (openoctopus v2, device rpc v4)");
    return 0;
  }

  const deps = buildDeps();

  switch (command) {
    case "pair": {
      const server = flags.server;
      const code = flags.code;
      const name = flags.name;
      if (!server || !code || !name) {
        console.error("pair requires --server <url> --code <code> --name <name>");
        return 2;
      }
      const result = await pairCommand(deps, {
        server,
        code,
        name,
        token: flags.token,
        platform: flags.platform,
        fileRoot: flags["file-root"],
      });
      if (result.ok) {
        console.log(
          `paired: ${result.deviceName} (device_id=${result.deviceId} team_id=${result.teamId ?? "-"})`,
        );
        console.log("run `ovo-agent start` to stay online (or `ovo-agent install-service --install`).");
        return 0;
      }
      console.error(`pair failed: ${result.error ?? "unknown"}`);
      return 1;
    }

    case "start": {
      const controller = new AbortController();
      const onStatus = (status: DeviceAgentStatus, detail?: string) => {
        console.log(`[ovo-agent] ${status}${detail ? ` — ${detail}` : ""}`);
      };
      process.on("SIGINT", () => controller.abort());
      process.on("SIGTERM", () => controller.abort());
      const result = await startCommand(deps, onStatus, controller.signal);
      if (!result.ok) {
        console.error(`start failed: ${result.error ?? "unknown"}`);
        return 1;
      }
      return 0;
    }

    case "status": {
      const result = await statusCommand(deps);
      if (!result.configured) {
        console.log("not paired — run `ovo-agent pair` first");
        return 1;
      }
      console.log(JSON.stringify(result, null, 2));
      return result.online ? 0 : 1;
    }

    case "unpair": {
      await unpairCommand(deps);
      console.log("unpaired (local configuration removed)");
      return 0;
    }

    case "install-service": {
      const result = await installServiceCommand(deps, {
        serviceName: flags["service-name"],
        install: booleanFlags.has("install"),
      });
      for (const line of result.instructions) console.log(line);
      if (!result.ok) {
        console.error(`install failed: ${result.error ?? "unknown"}`);
        return 1;
      }
      console.log(result.unitPath ? `unit written: ${result.unitPath}` : "unit rendered (not installed)");
      return 0;
    }

    case "mcp": {
      const sub = positionals[0] ?? "";
      const configPath = flags.config;
      if (sub === "list") {
        const result = await mcpListCommand(configPath);
        return result.ok ? 0 : 1;
      }
      if (sub === "add") {
        const name = flags.name ?? positionals[1] ?? "";
        let args: string[] | undefined;
        let env: Record<string, string> | undefined;
        try {
          args = parseArgsFlag(flags.args);
          env = parseEnvFlag(flags.env);
        } catch (error) {
          console.error(error instanceof Error ? error.message : String(error));
          return 2;
        }
        const oauth = booleanFlags.has("oauth")
          ? true
          : flags.oauth === undefined
            ? undefined
            : flags.oauth === "true" || flags.oauth === "1";
        const result = await mcpAddCommand({
          name,
          command: flags.command,
          args,
          env,
          cwd: flags.cwd,
          url: flags.url,
          transport: flags.transport,
          oauth,
          configPath,
        });
        if (!result.ok) {
          console.error(`mcp add failed: ${result.error ?? "unknown"}`);
          return 1;
        }
        console.log(`added MCP server "${result.name}" to ${result.configPath}`);
        for (const warning of result.warnings) console.log(`warning: ${warning}`);
        return 0;
      }
      if (sub === "remove" || sub === "rm") {
        const name = flags.name ?? positionals[1] ?? "";
        const result = await mcpRemoveCommand({ name, configPath });
        if (!result.ok) {
          console.error(`mcp remove failed: ${result.error ?? "unknown"}`);
          return 1;
        }
        console.log(`removed MCP server "${result.name}" from ${result.configPath}`);
        return 0;
      }
      if (sub === "auth") {
        const name = flags.name ?? positionals[1] ?? "";
        if (!name) {
          console.error("mcp auth requires --name <name>");
          return 2;
        }
        const timeoutRaw = flags.timeout;
        const timeout = timeoutRaw !== undefined ? Number(timeoutRaw) : undefined;
        if (timeout !== undefined && (!Number.isFinite(timeout) || timeout <= 0)) {
          console.error("--timeout must be a positive number of milliseconds");
          return 2;
        }
        const result = await mcpAuthCommand({ name, configPath, timeoutMs: timeout });
        return result.ok ? 0 : 1;
      }
      console.error(`unknown mcp command: ${sub || "(missing)"}`);
      console.log(renderHelp());
      return 2;
    }

    default:
      console.error(`unknown command: ${command}`);
      console.log(renderHelp());
      return 2;
  }
}

// Entry point (bundled by esbuild into dist/cli.cjs; tests import main()
// directly without triggering it — the guard keys on the bundled filename).
const isBundledCli = process.argv[1]?.endsWith("cli.cjs") ?? false;
if (isBundledCli) {
  void main(process.argv.slice(2)).then((code) => {
    process.exitCode = code;
  });
}