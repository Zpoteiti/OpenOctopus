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

import { normalizeServerOrigin } from "../main/config-store";
import type {
  DesktopControlHooks,
  DesktopControllerLike,
} from "../main/desktop/controller";
import type {
  LocalConfirmRequest,
  LocalConfirmResult,
} from "../main/desktop/confirm";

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
  /** Pinned Ed25519 public key (base64) of THIS server (M4 server identity). */
  serverPublicKey?: string | null;
  /** Human-readable fingerprint of the pinned key. */
  serverFingerprint?: string | null;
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
  /** Load the saved profile of another server origin, so switching servers
   *  restores THAT server's own credentials instead of the previous one's. */
  loadServerProfile?: (serverUrl: string) => DeviceConfig | null;
  /** Refuse servers that cannot prove their identity (managed deployments). */
  requireServerIdentity?: boolean;
  /** The server's key was verified and pinned for the first time. */
  onServerIdentityPinned?: (info: {
    serverUrl: string;
    publicKeyB64: string;
    fingerprint: string;
  }) => void;
  /** Local desktop-control hooks (allowScreen/allowInput/confirmCallback/
   *  onStatus/stop) wired into the engine during the M4 merge. */
  desktopControl?: DesktopControlHooks;
  /** Optional local confirmExecLocally hook for exec / desktop actions. */
  confirmExecLocally?: (
    request: LocalConfirmRequest,
  ) => Promise<LocalConfirmResult>;
  /** Optional DesktopController adapter (PR #147) wired after construction. */
  desktopController?: DesktopControllerLike;
}

export class DeviceBridge {
  private readonly deps: DeviceBridgeDeps;
  private agent: DeviceAgentLike | null = null;
  private config: DeviceConfig | null = null;
  private lastError: string | null = null;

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
      serverPublicKey: this.config?.serverPublicKey ?? null,
      serverFingerprint: this.config?.serverFingerprint ?? null,
      /** Detail of the latest "error" status; cleared again once online. */
      lastError: this.lastError,
    };
  }

  /** Start the engine when a saved configuration exists. */
  async startIfConfigured(): Promise<void> {
    if (!this.config) return;
    await this._startAgent(this.config);
  }

  /** Pair (or re-pair) with a fresh code; persists the configuration. */
  async pair(code: string, serverUrl: string, token: string, deviceName: string, fileRoot: string): Promise<void> {
    // Pairing against a DIFFERENT server than the running engine talks to
    // needs a restart: the engine is bound to one server URL.
    const originChanged =
      this.config !== null &&
      normalizeServerOrigin(this.config.serverUrl) !== normalizeServerOrigin(serverUrl);
    // Keep the last known device identity while re-pairing AGAINST THE SAME
    // SERVER: it can rebind the SAME record. Pairing against a different
    // server never carries another server's credentials, identity or key.
    this.config = {
      serverUrl,
      token,
      deviceName,
      pairingCode: code,
      fileRoot,
      ...this._serverBoundFields(serverUrl),
    };
    this.deps.saveConfig(this.config);
    if (this.agent && !originChanged) {
      this.agent.setPairingCode(code);
      return;
    }
    if (this.agent) {
      this.agent.stop();
      this.agent = null;
    }
    await this._startAgent(this.config);
  }

  /**
   * Update server/token without touching the pairing code. Switching to a
   * DIFFERENT server origin starts from that server's own saved profile: the
   * device credential, device/team ids and pinned key belong to exactly one
   * server and are never sent to another.
   */
  async setServer(serverUrl: string, token: string): Promise<void> {
    const previous = this.config;
    this.config = {
      serverUrl,
      token,
      deviceName: previous ? previous.deviceName : "ovo-device",
      pairingCode: previous?.pairingCode ?? "",
      fileRoot: previous?.fileRoot ?? process.cwd(),
      ...this._serverBoundFields(serverUrl),
    };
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

  /** Local confirmExecLocally hook for exec / desktop actions. */
  async confirmExecLocally(
    request: LocalConfirmRequest,
  ): Promise<LocalConfirmResult> {
    const hook =
      this.deps.confirmExecLocally ??
      this.deps.desktopControl?.confirmCallback;
    if (!hook) return { approved: true, reason: "approved" };
    return hook(request);
  }

  /** Stop local GUI automation (kill-switch / UI Stop). */
  stopDesktopControl(): void {
    this.deps.desktopControl?.stop();
  }

  /**
   * Fields of the current config that are bound to `serverUrl`'s origin: the
   * device credential, device/team ids and the pinned server key. When the
   * origin differs, the saved profile of THAT origin supplies them instead
   * (when a profile loader is injected), so nothing crosses servers.
   */
  private _serverBoundFields(serverUrl: string): Partial<DeviceConfig> {
    const origin = normalizeServerOrigin(serverUrl);
    const current = this.config;
    const sameServer = current !== null && normalizeServerOrigin(current.serverUrl) === origin;
    const source = sameServer ? current : (this.deps.loadServerProfile?.(serverUrl) ?? null);
    if (source === null) return {};
    return {
      ...(source.deviceCredential ? { deviceCredential: source.deviceCredential } : {}),
      ...(source.deviceId ? { deviceId: source.deviceId } : {}),
      ...(source.teamId ? { teamId: source.teamId } : {}),
      ...(source.serverPublicKey ? { serverPublicKey: source.serverPublicKey } : {}),
      ...(source.serverFingerprint ? { serverFingerprint: source.serverFingerprint } : {}),
    };
  }

  private async _startAgent(config: DeviceConfig): Promise<void> {
    const desktopHooks = this.deps.desktopControl;
    const options: DeviceAgentOptions = {
      serverUrl: config.serverUrl,
      token: config.token,
      pairingCode: config.pairingCode,
      deviceName: config.deviceName,
      fileRoot: config.fileRoot,
      deviceCredential: config.deviceCredential ?? undefined,
      deviceId: config.deviceId ?? undefined,
      teamId: config.teamId ?? undefined,
      serverPublicKey: config.serverPublicKey ?? undefined,
      requireServerIdentity: this.deps.requireServerIdentity,
      onServerIdentityPinned: (info) => {
        // Persist the pinned key at once: the next start must REQUIRE it.
        const latest = this.config ?? config;
        const next: DeviceConfig = {
          ...latest,
          serverPublicKey: info.publicKeyB64,
          serverFingerprint: info.fingerprint,
        };
        this.config = next;
        this.deps.saveConfig(next);
        this.deps.onServerIdentityPinned?.({
          serverUrl: next.serverUrl,
          publicKeyB64: info.publicKeyB64,
          fingerprint: info.fingerprint,
        });
      },
      platform: process.platform,
      capabilities: {
        allow_exec: true,
        allow_file_write: true,
        allow_web_fetch: true,
        allow_browser: true,
      },
      ...(desktopHooks
        ? {
            allowScreen: desktopHooks.allowScreen(),
            allowInput: desktopHooks.allowInput(),
            confirmExecLocally: (request) =>
              this.confirmExecLocally({
                toolName: request.toolName,
                arguments: request.arguments,
              }),
          }
        : this.deps.confirmExecLocally
          ? {
              confirmExecLocally: (request) =>
                this.confirmExecLocally({
                  toolName: request.toolName,
                  arguments: request.arguments,
                }),
            }
          : {}),
    };
    this.agent = this.deps.agentFactory(options, (status, detail) => {
      if (status === "error") this.lastError = detail ?? "unknown error";
      else if (status === "online") {
        this.lastError = null;
        this._persistIdentity();
      }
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
