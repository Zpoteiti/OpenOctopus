/**
 * Local Device MCP configuration (`~/.openoctopus/mcp.json`, or
 * `OVO_MCP_CONFIG`) shared by Desktop and the headless CLI.
 *
 * The file is Claude Desktop / Cursor compatible:
 *
 * ```json
 * {
 *   "mcpServers": {
 *     "filesystem": { "command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"] },
 *     "remote-http": { "url": "https://mcp.example.com/mcp", "transport": "http", "oauth": true }
 *   }
 * }
 * ```
 *
 * Validation never throws for one malformed entry: bad entries are skipped
 * with descriptive warnings so a single broken server cannot take down the
 * rest of the local MCP surface.
 */

import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { randomBytes } from "node:crypto";

export interface LocalStdioMcpConfig {
  command: string;
  args?: string[];
  env?: Record<string, string>;
  cwd?: string;
  disabled?: boolean;
}

export interface LocalRemoteMcpConfig {
  url: string;
  /** Default "http" (Streamable HTTP). */
  transport?: "http" | "sse";
  headers?: Record<string, string>;
  oauth?: boolean;
  disabled?: boolean;
}

export type LocalMcpServerEntry = LocalStdioMcpConfig | LocalRemoteMcpConfig;

export interface LocalMcpConfigFile {
  mcpServers: Record<string, LocalMcpServerEntry>;
}

export interface LoadedMcpConfig {
  config: LocalMcpConfigFile;
  warnings: string[];
  path: string;
}

export function defaultMcpConfigPath(): string {
  return process.env.OVO_MCP_CONFIG || join(homedir(), ".openoctopus", "mcp.json");
}

export function defaultOAuthTokensPath(): string {
  return join(homedir(), ".openoctopus", "mcp-oauth-tokens.json");
}

export function isStdioEntry(entry: LocalMcpServerEntry): entry is LocalStdioMcpConfig {
  return typeof (entry as Partial<LocalStdioMcpConfig>).command === "string";
}

export function isRemoteEntry(entry: LocalMcpServerEntry): entry is LocalRemoteMcpConfig {
  return typeof (entry as Partial<LocalRemoteMcpConfig>).url === "string";
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function parseStringRecord(
  value: unknown,
  label: string,
  warnings: string[],
): Record<string, string> | undefined {
  if (value === undefined) return undefined;
  if (!isPlainObject(value)) {
    warnings.push(`${label} must be an object of string values; ignoring it`);
    return undefined;
  }
  const out: Record<string, string> = {};
  for (const [key, item] of Object.entries(value)) {
    if (typeof item !== "string") {
      warnings.push(`${label}.${key} must be a string; ignoring it`);
      continue;
    }
    out[key] = item;
  }
  return out;
}

function validateEntry(raw: unknown, name: string): { entry?: LocalMcpServerEntry; warnings: string[] } {
  const warnings: string[] = [];
  const prefix = `MCP server "${name}"`;
  if (!isPlainObject(raw)) {
    return { warnings: [`${prefix}: entry must be an object`] };
  }

  const hasCommand = "command" in raw && raw.command !== undefined;
  const hasUrl = "url" in raw && raw.url !== undefined;
  if (hasCommand && hasUrl) {
    return { warnings: [`${prefix}: entry cannot define both "command" and "url"`] };
  }
  if (!hasCommand && !hasUrl) {
    return { warnings: [`${prefix}: entry must define either "command" (stdio) or "url" (remote)`] };
  }

  if (hasCommand) {
    if (typeof raw.command !== "string" || raw.command.trim().length === 0) {
      return { warnings: [`${prefix}: "command" must be a non-empty string`] };
    }
    const entry: LocalStdioMcpConfig = { command: raw.command };
    if (raw.args !== undefined) {
      if (!Array.isArray(raw.args) || raw.args.some((arg) => typeof arg !== "string")) {
        warnings.push(`${prefix}: "args" must be an array of strings; ignoring it`);
      } else {
        entry.args = raw.args as string[];
      }
    }
    if (raw.env !== undefined) {
      const env = parseStringRecord(raw.env, `${prefix}: "env"`, warnings);
      if (env !== undefined) entry.env = env;
    }
    if (raw.cwd !== undefined) {
      if (typeof raw.cwd !== "string") {
        warnings.push(`${prefix}: "cwd" must be a string; ignoring it`);
      } else {
        entry.cwd = raw.cwd;
      }
    }
    if (raw.disabled !== undefined) {
      if (typeof raw.disabled !== "boolean") {
        warnings.push(`${prefix}: "disabled" must be a boolean; ignoring it`);
      } else {
        entry.disabled = raw.disabled;
      }
    }
    return warnings.length > 0 ? { warnings } : { entry, warnings };
  }

  // Remote entry (http / sse).
  if (typeof raw.url !== "string" || raw.url.trim().length === 0) {
    return { warnings: [`${prefix}: "url" must be a non-empty string`] };
  }
  let parsedUrl: URL;
  try {
    parsedUrl = new URL(raw.url);
  } catch {
    return { warnings: [`${prefix}: "url" is not a valid URL`] };
  }
  if (parsedUrl.protocol !== "http:" && parsedUrl.protocol !== "https:") {
    return { warnings: [`${prefix}: "url" must use http or https`] };
  }

  const entry: LocalRemoteMcpConfig = { url: raw.url };
  if (raw.transport !== undefined) {
    if (raw.transport !== "http" && raw.transport !== "sse") {
      warnings.push(`${prefix}: "transport" must be "http" or "sse"; ignoring it`);
    } else {
      entry.transport = raw.transport;
    }
  }
  if (raw.headers !== undefined) {
    const headers = parseStringRecord(raw.headers, `${prefix}: "headers"`, warnings);
    if (headers !== undefined) entry.headers = headers;
  }
  if (raw.oauth !== undefined) {
    if (typeof raw.oauth !== "boolean") {
      warnings.push(`${prefix}: "oauth" must be a boolean; ignoring it`);
    } else {
      entry.oauth = raw.oauth;
    }
  }
  if (raw.disabled !== undefined) {
    if (typeof raw.disabled !== "boolean") {
      warnings.push(`${prefix}: "disabled" must be a boolean; ignoring it`);
    } else {
      entry.disabled = raw.disabled;
    }
  }
  return warnings.length > 0 ? { warnings } : { entry, warnings };
}

export function validateMcpConfig(raw: unknown): {
  config: LocalMcpConfigFile;
  warnings: string[];
} {
  const warnings: string[] = [];
  const config: LocalMcpConfigFile = { mcpServers: {} };
  if (!isPlainObject(raw)) {
    warnings.push("MCP config must be a JSON object");
    return { config, warnings };
  }
  const serversRaw = raw.mcpServers;
  if (serversRaw === undefined) {
    warnings.push('MCP config is missing the "mcpServers" object; treating it as empty');
    return { config, warnings };
  }
  if (!isPlainObject(serversRaw)) {
    warnings.push('MCP config "mcpServers" must be an object');
    return { config, warnings };
  }
  for (const [name, entryRaw] of Object.entries(serversRaw)) {
    if (name.trim().length === 0) {
      warnings.push('MCP server name must be a non-empty string; skipping entry');
      continue;
    }
    const result = validateEntry(entryRaw, name);
    warnings.push(...result.warnings);
    if (result.entry) config.mcpServers[name] = result.entry;
  }
  return { config, warnings };
}

export function loadMcpConfig(configPath = defaultMcpConfigPath()): LoadedMcpConfig {
  if (!existsSync(configPath)) {
    return { config: { mcpServers: {} }, warnings: [], path: configPath };
  }
  let text: string;
  try {
    text = readFileSync(configPath, "utf-8");
  } catch {
    return {
      config: { mcpServers: {} },
      warnings: [`could not read MCP config at ${configPath}`],
      path: configPath,
    };
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return {
      config: { mcpServers: {} },
      warnings: [`MCP config at ${configPath} is not valid JSON; treating it as empty`],
      path: configPath,
    };
  }
  const { config, warnings } = validateMcpConfig(parsed);
  return { config, warnings, path: configPath };
}

export function saveMcpConfig(configPath: string, config: LocalMcpConfigFile): void {
  mkdirSync(dirname(configPath), { recursive: true });
  const payload = `${JSON.stringify(config, null, 2)}\n`;
  const tempPath = `${configPath}.${process.pid}.${randomBytes(6).toString("hex")}.tmp`;
  try {
    writeFileSync(tempPath, payload, { encoding: "utf-8", mode: 0o600 });
    renameSync(tempPath, configPath);
  } catch (error) {
    rmSync(tempPath, { force: true });
    throw error;
  }
}
