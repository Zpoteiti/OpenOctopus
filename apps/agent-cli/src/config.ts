/**
 * Headless CLI configuration persistence — `$XDG_CONFIG_HOME/ovo-agent/config.json`
 * (fallback `~/.config/ovo-agent/config.json`). Pure + injectable path for tests.
 */

import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";

export interface AgentCliConfig {
  serverUrl: string;
  /** JWT or PAT (optional: pure code-only pairing stores no user token). */
  token: string;
  /** Persistent device credential (`ovo_dev_...`) issued at pairing (QA P1-5). */
  deviceCredential: string | null;
  deviceName: string;
  pairingCode: string;
  platform: string;
  fileRoot: string;
  /** Filled after a successful pairing attempt. */
  deviceId: string | null;
  teamId: string | null;
  pairedAt: string | null;
}

export class ConfigStore {
  readonly path: string;

  constructor(path: string) {
    this.path = path;
  }

  load(): AgentCliConfig | null {
    try {
      const raw = readFileSync(this.path, "utf-8");
      const parsed = JSON.parse(raw) as Partial<AgentCliConfig>;
      if (typeof parsed.serverUrl !== "string") {
        return null;
      }
      return {
        serverUrl: parsed.serverUrl,
        token: typeof parsed.token === "string" ? parsed.token : "",
        deviceCredential:
          typeof parsed.deviceCredential === "string" ? parsed.deviceCredential : null,
        deviceName: parsed.deviceName ?? "ovo-agent",
        pairingCode: parsed.pairingCode ?? "",
        platform: parsed.platform ?? "linux",
        fileRoot: parsed.fileRoot ?? homedir(),
        deviceId: parsed.deviceId ?? null,
        teamId: parsed.teamId ?? null,
        pairedAt: parsed.pairedAt ?? null,
      };
    } catch {
      return null;
    }
  }

  save(config: AgentCliConfig): void {
    mkdirSync(dirname(this.path), { recursive: true });
    writeFileSync(this.path, JSON.stringify(config, null, 2), {
      encoding: "utf-8",
      mode: 0o600,
    });
  }

  clear(): void {
    try {
      rmSync(this.path, { force: true });
    } catch {
      // best effort
    }
  }

  exists(): boolean {
    return existsSync(this.path);
  }
}

export function defaultConfigPath(): string {
  const xdg = process.env.XDG_CONFIG_HOME;
  const base = xdg && xdg.length > 0 ? xdg : join(homedir(), ".config");
  return join(base, "ovo-agent", "config.json");
}