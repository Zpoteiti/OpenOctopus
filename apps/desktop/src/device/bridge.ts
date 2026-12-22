/**
 * DeviceBridge — wires the shared @ovo/device-agent engine into the desktop
 * shell. PURE logic with injected factories (unit-tested without Electron);
 * the main process injects the real DeviceAgent + persistence.
 */

import {
  DeviceAgent,
  type DeviceAgentOptions,
  type DeviceAgentStatus,
} from "@ovo/device-agent";

export interface DeviceConfig {
  serverUrl: string;
  token: string;
  deviceName: string;
  pairingCode: string;
  fileRoot: string;
  /** Persistent device credential (`ovo_dev_...`) minted at pairing time. */
  deviceCredential?: string | null;
  /** Saved device/team binding so restarts resume the exact same record. */
  deviceId?: string | null;
  teamId?: string | null;
}

/** Structural subset of DeviceAgent used by the bridge (tests inject fakes). */
export interface DeviceAgentLike {
  start(): Promise<void>;
  stop(): void;
  setPairingCode(code: string): void;
  readonly status: DeviceAgentStatus;
  readonly deviceId: string | null;
  readonly teamId: string | null;
  readonly deviceName: string | null;
  readonly deviceCredential?: string | null;
}

export interface DeviceBridgeDeps {
  agentFactory: (options: DeviceAgentOptions, onStatus: (status: DeviceAgentStatus, detail?: string) => void) => DeviceAgentLike;
  loadConfig: () => DeviceConfig | null;
  saveConfig: (config: DeviceConfig) => void;
  clearConfig: () => void;
  onStatus: (status: DeviceAgentStatus, detail?: string) => void;
}

export class DeviceBridge {
  private readonly deps: DeviceBridgeDeps;
  private agent: DeviceAgentLike | null = null;
  private config: DeviceConfig | null = null;

  constructor(deps: DeviceBridgeDeps) {
    this.deps = deps;
    this.config = deps.loadConfig();
  }

  getStatus(): DeviceAgentStatus {
    return this.agent?.status ?? "idle";
  }

  getSnapshot() {
    return {
      status: this.getStatus(),
      deviceName: this.agent?.deviceName ?? this.config?.deviceName ?? null,
      deviceId: this.agent?.deviceId ?? this.config?.deviceId ?? null,
      teamId: this.agent?.teamId ?? this.config?.teamId ?? null,
      serverUrl: this.config?.serverUrl ?? null,
      paired: this.getStatus() === "online",
    };
  }

  /** Start the engine when a saved configuration exists. */
  async startIfConfigured(): Promise<void> {
    if (!this.config) return;
    await this._startAgent(this.config);
  }

  /** Pair (or re-pair) with a fresh code; persists the configuration. */
  async pair(code: string, serverUrl: string, token: string, deviceName: string, fileRoot: string): Promise<void> {
    // Keep the last known device identity while re-pairing: the server can
    // rebind the SAME record and the agent keeps its credential in memory.
    this.config = {
      serverUrl,
      token,
      deviceName,
      pairingCode: code,
      fileRoot,
      ...(this.config?.deviceCredential
        ? { deviceCredential: this.config.deviceCredential }
        : {}),
      ...(this.config?.deviceId ? { deviceId: this.config.deviceId } : {}),
      ...(this.config?.teamId ? { teamId: this.config.teamId } : {}),
    };
    this.deps.saveConfig(this.config);
    if (this.agent) {
      this.agent.setPairingCode(code);
      return;
    }
    await this._startAgent(this.config);
  }

  /** Update server/token without touching the pairing code. */
  async setServer(serverUrl: string, token: string): Promise<void> {
    if (!this.config) {
      this.config = { serverUrl, token, deviceName: "ovo-device", pairingCode: "", fileRoot: process.cwd() };
    } else {
      this.config = { ...this.config, serverUrl, token };
    }
    this.deps.saveConfig(this.config);
    if (this.agent) {
      this.agent.stop();
      this.agent = null;
    }
    await this.startIfConfigured();
  }

  /** Stop the engine and forget the configuration. */
  async unpair(): Promise<void> {
    if (this.agent) {
      this.agent.stop();
      this.agent = null;
    }
    this.config = null;
    this.deps.clearConfig();
    this.deps.onStatus("idle");
  }

  stop(): void {
    this.agent?.stop();
    this.agent = null;
  }

  private async _startAgent(config: DeviceConfig): Promise<void> {
    const options: DeviceAgentOptions = {
      serverUrl: config.serverUrl,
      token: config.token,
      pairingCode: config.pairingCode,
      deviceName: config.deviceName,
      fileRoot: config.fileRoot,
      deviceCredential: config.deviceCredential ?? undefined,
      deviceId: config.deviceId ?? undefined,
      teamId: config.teamId ?? undefined,
      platform: process.platform,
      capabilities: {
        allow_exec: true,
        allow_file_write: true,
        allow_web_fetch: true,
        allow_browser: true,
      },
    };
    this.agent = this.deps.agentFactory(options, (status, detail) => {
      if (status === "online") this._persistIdentity();
      this.deps.onStatus(status, detail);
    });
    // Fire-and-forget: the engine owns its own reconnect loop.
    void this.agent.start().catch(() => {
      this.deps.onStatus("error");
    });
  }

  /**
   * Capture the persistent device credential + identity once the engine is
   * online and persist them back so restarts resume the exact same device
   * record without re-pairing. Only writes when something actually changed.
   */
  private _persistIdentity(): void {
    const agent = this.agent;
    const config = this.config;
    if (!agent || !config) return;

    const deviceCredential = agent.deviceCredential ?? config.deviceCredential ?? null;
    const deviceId = agent.deviceId ?? config.deviceId ?? null;
    const teamId = agent.teamId ?? config.teamId ?? null;

    const changed =
      (config.deviceCredential ?? null) !== deviceCredential ||
      (config.deviceId ?? null) !== deviceId ||
      (config.teamId ?? null) !== teamId;
    if (!changed) return;

    const next: DeviceConfig = {
      ...config,
      deviceCredential,
      deviceId,
      teamId,
    };
    this.config = next;
    this.deps.saveConfig(next);
  }
}

export { DeviceAgent };
