/** Local mcp.json parsing, validation, defaults and atomic 0o600 persistence. */

import { mkdtemp, readdir, rm, stat, writeFile } from "node:fs/promises";
import { existsSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";

import { afterEach, beforeEach, describe, expect, it } from "vitest";

import {
  defaultMcpConfigPath,
  defaultOAuthTokensPath,
  isRemoteEntry,
  isStdioEntry,
  loadMcpConfig,
  saveMcpConfig,
  validateMcpConfig,
  type LocalMcpConfigFile,
} from "../mcp-config";

describe("mcp-config", () => {
  let dir: string;
  let configPath: string;

  beforeEach(async () => {
    dir = await mkdtemp(path.join(tmpdir(), "ovo-mcp-config-"));
    configPath = path.join(dir, "nested", "mcp.json");
  });

  afterEach(async () => {
    await rm(dir, { recursive: true, force: true });
  });

  it("resolves default paths (with OVO_MCP_CONFIG override)", () => {
    const original = process.env.OVO_MCP_CONFIG;
    try {
      delete process.env.OVO_MCP_CONFIG;
      expect(defaultMcpConfigPath()).toContain(path.join(".openoctopus", "mcp.json"));
      expect(defaultOAuthTokensPath()).toContain(
        path.join(".openoctopus", "mcp-oauth-tokens.json"),
      );
      process.env.OVO_MCP_CONFIG = "/custom/mcp.json";
      expect(defaultMcpConfigPath()).toBe("/custom/mcp.json");
    } finally {
      if (original === undefined) delete process.env.OVO_MCP_CONFIG;
      else process.env.OVO_MCP_CONFIG = original;
    }
  });

  it("returns an empty config without warnings when the file is missing", () => {
    const loaded = loadMcpConfig(configPath);
    expect(loaded.path).toBe(configPath);
    expect(loaded.warnings).toEqual([]);
    expect(loaded.config).toEqual({ mcpServers: {} });
  });

  it("returns an empty config with a warning for invalid JSON", async () => {
    const fs = await import("node:fs/promises");
    await fs.mkdir(path.dirname(configPath), { recursive: true });
    await writeFile(configPath, "{not valid json", "utf-8");
    const loaded = loadMcpConfig(configPath);
    expect(loaded.config).toEqual({ mcpServers: {} });
    expect(loaded.warnings[0]).toContain("not valid JSON");
  });

  it("validates stdio, http and sse entries + preserves disabled", () => {
    const { config, warnings } = validateMcpConfig({
      mcpServers: {
        fs: {
          command: "npx",
          args: ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"],
          env: { DEBUG: "1" },
          cwd: "/tmp",
          disabled: true,
        },
        remoteHttp: {
          url: "https://mcp.example.com/mcp",
          transport: "http",
          headers: { Authorization: "Bearer secret" },
          oauth: true,
        },
        remoteSse: {
          url: "https://sse.example.com/sse",
          transport: "sse",
        },
      },
    });
    expect(warnings).toEqual([]);
    expect(Object.keys(config.mcpServers)).toEqual(["fs", "remoteHttp", "remoteSse"]);

    const fsEntry = config.mcpServers.fs!;
    expect(isStdioEntry(fsEntry)).toBe(true);
    expect(isRemoteEntry(fsEntry)).toBe(false);
    if (isStdioEntry(fsEntry)) {
      expect(fsEntry.command).toBe("npx");
      expect(fsEntry.args).toHaveLength(3);
      expect(fsEntry.env).toEqual({ DEBUG: "1" });
      expect(fsEntry.cwd).toBe("/tmp");
      expect(fsEntry.disabled).toBe(true);
    }

    const remote = config.mcpServers.remoteHttp!;
    expect(isRemoteEntry(remote)).toBe(true);
    expect(isStdioEntry(remote)).toBe(false);
    if (isRemoteEntry(remote)) {
      expect(remote.transport).toBe("http");
      expect(remote.headers).toEqual({ Authorization: "Bearer secret" });
      expect(remote.oauth).toBe(true);
    }
    const sse = config.mcpServers.remoteSse!;
    expect(isRemoteEntry(sse) && sse.transport).toBe("sse");
  });

  it("skips malformed entries with descriptive warnings without throwing", () => {
    const { config, warnings } = validateMcpConfig({
      mcpServers: {
        both: { command: "x", url: "https://example.com/mcp" },
        neither: { args: ["x"] },
        badCommand: { command: 42 },
        badArgs: { command: "node", args: [1, 2] },
        badEnv: { command: "node", env: { A: 5 } },
        badUrl: { url: "not a url" },
        badScheme: { url: "file:///tmp/mcp" },
        badTransport: { url: "https://example.com/mcp", transport: "websocket" },
        badHeaders: { url: "https://example.com/mcp", headers: { X: 1 } },
        notObject: "nope",
        good: { command: "node", args: ["server.js"] },
      },
    });
    expect(Object.keys(config.mcpServers)).toEqual(["good"]);
    expect(warnings.length).toBeGreaterThanOrEqual(10);
    expect(warnings.some((warning) => warning.includes('"both"'))).toBe(true);
    expect(warnings.some((warning) => warning.includes('"neither"'))).toBe(true);
    expect(warnings.some((warning) => warning.includes('"badUrl"'))).toBe(true);
    expect(warnings.some((warning) => warning.includes('"badTransport"'))).toBe(true);
    expect(warnings.some((warning) => warning.includes('"notObject"'))).toBe(true);
    // Partial field warnings keep the otherwise-valid entry.
    expect(warnings.some((warning) => warning.includes('"badArgs"'))).toBe(true);
    expect(warnings.some((warning) => warning.includes('"badEnv"'))).toBe(true);
    expect(warnings.some((warning) => warning.includes('"badHeaders"'))).toBe(true);
  });

  it("rejects non-object roots and missing mcpServers with warnings", () => {
    expect(validateMcpConfig(null).warnings[0]).toContain("JSON object");
    expect(validateMcpConfig([]).warnings[0]).toContain("JSON object");
    const missing = validateMcpConfig({});
    expect(missing.config.mcpServers).toEqual({});
    expect(missing.warnings[0]).toContain("mcpServers");
    const wrong = validateMcpConfig({ mcpServers: [] });
    expect(wrong.config.mcpServers).toEqual({});
    expect(wrong.warnings[0]).toContain("mcpServers");
  });

  it("saves atomically with mode 0o600 and round-trips", async () => {
    const config: LocalMcpConfigFile = {
      mcpServers: {
        local: { command: "node", args: ["server.js"], env: { TOKEN: "top-secret" } },
        remote: { url: "https://example.com/mcp", oauth: true },
      },
    };
    saveMcpConfig(configPath, config);
    const stats = await stat(configPath);
    expect(stats.mode & 0o777).toBe(0o600);
    expect(existsSync(configPath)).toBe(true);

    const loaded = loadMcpConfig(configPath);
    expect(loaded.warnings).toEqual([]);
    expect(loaded.config).toEqual(config);

    // No temp files left behind.
    const files = await readdir(path.dirname(configPath));
    expect(files).toEqual(["mcp.json"]);

    // Overwrite keeps 0o600.
    saveMcpConfig(configPath, { mcpServers: { only: { command: "echo" } } });
    expect(((await stat(configPath)).mode & 0o777)).toBe(0o600);
    expect(loadMcpConfig(configPath).config).toEqual({
      mcpServers: { only: { command: "echo" } },
    });
  });
});
