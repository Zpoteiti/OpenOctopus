/**
 * DeviceAgent — the Protocol v4 WSS tentacle engine (pure Node, zero
 * Electron/X11 dependencies; the Electron desktop and the headless Linux CLI
 * share it 100%).
 *
 * Lifecycle state machine:
 *
 *   idle ──start()──▶ pairing ──paired frame──▶ online
 *                        │                       │
 *                        │ pair_failed           │ connection dropped
 *                        ▼                       ▼
 *                 needs_pairing ◀──no refresh── reconnecting (exp backoff)
 *                        │                       │
 *                        └─setPairingCode()──────┘ (re-pair, loop continues)
 *
 * Iron laws:
 * - The first frame of every connection is a v4 `pair` frame (one-time code);
 *   heartbeats keep `last_seen_at` fresh inside the server's online window.
 * - Exponential-backoff reconnection with token-based automatic code refresh
 *   (REST: personal space -> fresh pairing code), degrading to `needs_pairing`
 *   when no refresh is possible.
 * - Every `rpc.request` is answered with a v4 `rpc.response`; unknown ops and
 *   executor failures surface as structured device errors.
 */

import type {
  DeviceCapabilities,
  PairRequest,
  PairResponse,
} from "@ovo/protocol";
import WebSocket from "ws";

import { NullBrowserHandler, type BrowserHandler } from "./browser-handler";
import { CommandExecutor } from "./command-executor";
import { DEVICE_RPC_PROTOCOL_V4 } from "./contract";
import type { DeviceCapabilitiesExt, PartialDeviceCapabilities } from "./desktop/types";
import { FileExecutor } from "./file-executor";
import type { DeviceMcpManager } from "./mcp-manager";
import {
  InsecureServerUrlError,
  ServerIdentityMismatchError,
  validateServerUrl,
  verifyServerIdentity,
} from "./server-trust";

/** Minimal WebSocket surface (the `ws` package satisfies it; tests inject fakes). */
export interface WebSocketLike {
  send(data: string): void;
  close(code?: number, reason?: string): void;
  on(type: "open" | "message" | "close" | "error", listener: (...args: never[]) => void): void;
}

export type DeviceAgentStatus =
  | "idle"
  | "pairing"
  | "online"
  | "reconnecting"
  | "needs_pairing"
  | "error";

export interface DeviceAgentOptions {
  /** HTTP(S) base URL of an ovo-server (e.g. http://127.0.0.1:8090). */
  serverUrl: string;
  /** JWT or PAT — authenticates the device WebSocket (optional when a
   *  persistent device credential is present, or for pure code-only pairing). */
  token: string;
  /** Persistent device credential (`ovo_dev_...`) issued at pairing time;
   *  reconnects resume the SAME (device_id, team_id) — never Personal-Space
   *  drift, never duplicate device records (QA P1-5). */
  deviceCredential?: string;
  /** Saved device/team binding (restores identity across restarts). */
  deviceId?: string;
  teamId?: string;
  /** Current one-time pairing code (10-minute TTL, hash-stored server-side). */
  pairingCode: string;
  deviceName: string;
  platform?: string;
  capabilities?: PartialDeviceCapabilities;
  /** Local desktop control capability switches (default false). */
  allowScreen?: boolean;
  allowInput?: boolean;
  /** Local filesystem root exposed to the server (default: process cwd). */
  fileRoot?: string;
  /** Working directory for `exec.run` (default: fileRoot). */
  execCwd?: string;
  heartbeatIntervalMs?: number;
  reconnectBaseMs?: number;
  reconnectMaxMs?: number;
  /** Token-based automatic re-pairing (default: REST provider below). Only
   *  used when NO device credential is available (legacy --token flows). */
  fetchFreshPairingCode?: () => Promise<string>;
  /** Injectable WebSocket factory (tests inject a fake; production uses `ws`). */
  wsFactory?: (url: string) => WebSocketLike;
  /** Co-browser surface (P3-PR3 injects the Electron WebContentsView driver). */
  browserHandler?: BrowserHandler;
  /** Local Device MCP manager (local mcp.json servers + native desktop tools). */
  mcpManager?: DeviceMcpManager;
  /** Optional local confirmation callback invoked before `exec.run` executes. */
  confirmExecLocally?: (request: {
    toolName: string;
    arguments: Record<string, unknown>;
    reason?: string;
  }) => Promise<{ approved: boolean; reason?: string } | boolean>;
  onStatusChange?: (status: DeviceAgentStatus, detail?: string) => void;
  onLog?: (message: string) => void;
  /** Pinned Ed25519 public key (base64) of the server this device trusts
   *  (M4 server identity). Any other key is a hard stop — see server-trust.ts. */
  serverPublicKey?: string | null;
  /** Refuse to connect to a server that cannot prove its identity
   *  (no identity endpoint / unreachable). Default: tolerate legacy servers
   *  until a key has been pinned. */
  requireServerIdentity?: boolean;
  /** Allow plain http/ws to a loopback server (default true). Set false to
   *  require TLS even locally. */
  allowInsecureLocal?: boolean;
  /** Injectable fetch used ONLY for the identity challenge (tests inject a fake). */
  identityFetch?: typeof fetch;
  /** Called when the server's key was verified and pinned for the first time. */
  onServerIdentityPinned?: (info: { publicKeyB64: string; fingerprint: string }) => void;
}

interface CycleResult {
  paired: boolean;
  pairError: string | null;
}

const DEFAULT_HEARTBEAT_MS = 20_000;
const DEFAULT_RECONNECT_BASE_MS = 1_000;
const DEFAULT_RECONNECT_MAX_MS = 30_000;
const MAX_WEB_FETCH_BYTES = 1024 * 1024;

export class DeviceAgent {
  readonly fileExecutor: FileExecutor;
  readonly commandExecutor: CommandExecutor;

  private readonly options: DeviceAgentOptions;
  private readonly browserHandler: BrowserHandler;
  private readonly mcpManager: DeviceMcpManager | null;

  private _status: DeviceAgentStatus = "idle";
  private _deviceId: string | null;
  private _teamId: string | null;
  private _deviceName: string | null = null;
  private _capabilities: DeviceCapabilitiesExt | null = null;
  private readonly _localAllowScreen: boolean | undefined;
  private readonly _localAllowInput: boolean | undefined;
  private _deviceCredential: string | null;

  private _stopped = true;
  private _reconnectAttempt = 0;
  private _credentialRetryFailures = 0;
  private _heartbeatTimer: ReturnType<typeof setInterval> | null = null;
  private _pairingCodeWaiter: ((code: string) => void) | null = null;
  private _pairingCode: string;
  private _activeWs: WebSocketLike | null = null;
  /** Key verified against the server so far this session (TOFU within a session:
   *  a key change between reconnects is treated as a mismatch). */
  private _trustedPublicKey: string | null;

  constructor(options: DeviceAgentOptions) {
    this.options = options;
    this._pairingCode = options.pairingCode;
    // QA P1-5: restore the saved identity so restarts resume the SAME device
    // record in the SAME team (no Personal-Space drift, no duplicates).
    this._deviceId = options.deviceId ?? null;
    this._teamId = options.teamId ?? null;
    this._deviceCredential = options.deviceCredential ?? null;
    this._trustedPublicKey = options.serverPublicKey ?? null;
    this._localAllowScreen =
      options.allowScreen ??
      options.capabilities?.allowScreen ??
      options.capabilities?.allow_screen;
    this._localAllowInput =
      options.allowInput ??
      options.capabilities?.allowInput ??
      options.capabilities?.allow_input;
    const root = options.fileRoot ?? process.cwd();
    this.fileExecutor = new FileExecutor(root);
    this.commandExecutor = new CommandExecutor(options.execCwd ?? root);
    this.browserHandler = options.browserHandler ?? new NullBrowserHandler();
    this.mcpManager = options.mcpManager ?? null;
    if (
      this.mcpManager &&
      typeof this.mcpManager.setCapabilities === "function" &&
      (this._localAllowScreen !== undefined || this._localAllowInput !== undefined)
    ) {
      this.mcpManager.setCapabilities({
        ...(this._localAllowScreen !== undefined
          ? { allowScreen: this._localAllowScreen, allow_screen: this._localAllowScreen }
          : {}),
        ...(this._localAllowInput !== undefined
          ? { allowInput: this._localAllowInput, allow_input: this._localAllowInput }
          : {}),
      });
    }
  }

  get status(): DeviceAgentStatus {
    return this._status;
  }

  get deviceId(): string | null {
    return this._deviceId;
  }

  get teamId(): string | null {
    return this._teamId;
  }

  /** The persistent device credential (QA P1-5); set once pairing succeeds. */
  get deviceCredential(): string | null {
    return this._deviceCredential;
  }

  get deviceName(): string | null {
    return this._deviceName;
  }

  get capabilities(): DeviceCapabilitiesExt | null {
    return this._capabilities;
  }

  /** Start the connection cycle (pair -> online -> keep-alive -> reconnect). */
  async start(): Promise<void> {
    this._stopped = false;
    this._reconnectAttempt = 0;
    this._setStatus("pairing");
    await this._runCycle();
  }

  /** Stop everything (idempotent). */
  stop(): void {
    this._stopped = true;
    this._stopHeartbeat();
    const waiter = this._pairingCodeWaiter;
    this._pairingCodeWaiter = null;
    if (waiter) waiter("");
    // Closing the active connection unblocks the cycle loop, which then exits.
    const active = this._activeWs;
    this._activeWs = null;
    if (active) {
      try {
        active.close();
      } catch {
        // already closed
      }
    }
    this._setStatus("idle");
  }

  /** Provide a fresh pairing code (UI action); resumes a `needs_pairing` loop. */
  setPairingCode(code: string): void {
    this._pairingCode = code;
    const waiter = this._pairingCodeWaiter;
    if (waiter) {
      this._pairingCodeWaiter = null;
      waiter(code);
    }
  }

  // -- connection cycle ----------------------------------------------------------

  private async _runCycle(): Promise<void> {
    while (!this._stopped) {
      const result = await this._attemptConnection();
      if (this._stopped) return;

      if (result.paired) {
        this._reconnectAttempt = 0;
        this._credentialRetryFailures = 0;
        // The connection was online and just dropped -> fall through to the
        // exponential-backoff reconnect below (status -> "reconnecting").
      } else if (result.pairError !== null) {
        // QA P1-5: with a persistent device credential, reconnect DIRECTLY
        // with it — the server rebinds the SAME (device_id, team_id) record.
        // No REST code refresh here, so the device never drifts into the
        // Personal Space and never duplicates its device row. After a few
        // credential failures (revoked credential / wiped server DB) fall
        // back to the legacy token-refresh path.
        if (this._deviceCredential) {
          this._credentialRetryFailures += 1;
          if (this._credentialRetryFailures <= 3) {
            this._setStatus("pairing", "reconnecting with device credential");
            continue;
          }
          this._credentialRetryFailures = 0;
        }
        const refreshed = await this._tryRefreshPairingCode();
        if (this._stopped) return;
        if (refreshed) {
          this._setStatus("pairing");
          continue;
        }
        this._setStatus("needs_pairing");
        await this._waitForPairingCode();
        continue;
      }

      // Exponential backoff, then retry.
      const delay = Math.min(
        (this.options.reconnectBaseMs ?? DEFAULT_RECONNECT_BASE_MS) *
          2 ** this._reconnectAttempt,
        this.options.reconnectMaxMs ?? DEFAULT_RECONNECT_MAX_MS,
      );
      this._reconnectAttempt += 1;
      this._setStatus("reconnecting", `retry in ${Math.round(delay)}ms`);
      await sleep(delay);
    }
  }

  /**
   * One connection attempt: prove the server is trustworthy (transport policy +
   * Ed25519 identity) BEFORE any socket is opened, then pair. A trust failure
   * halts the agent for good — it never reconnects and never sends credentials.
   */
  private async _attemptConnection(): Promise<CycleResult> {
    const detail = await this._verifyServerTrust();
    if (this._stopped) {
      // Halted for good: surface the reason so the UI can show it, and never
      // fall into the reconnect / code-refresh paths below.
      this._setStatus("error", detail ?? undefined);
      return { paired: false, pairError: detail };
    }
    return this._openSocket();
  }

  /** Returns an error detail when the server must not be contacted. */
  private async _verifyServerTrust(): Promise<string | null> {
    const options = this.options;
    const mustValidate =
      !options.wsFactory ||
      options.identityFetch !== undefined ||
      options.requireServerIdentity === true;
    if (!mustValidate && !options.serverPublicKey) return null;
    try {
      if (mustValidate) {
        validateServerUrl(options.serverUrl, { allowInsecureLocal: options.allowInsecureLocal });
      }
      const result = await verifyServerIdentity({
        serverUrl: options.serverUrl,
        pinnedPublicKeyB64: this._trustedPublicKey,
        requireServerIdentity: options.requireServerIdentity,
        fetchImpl: options.identityFetch,
        allowInsecureLocal: options.allowInsecureLocal,
      });
      if (result.verified) {
        if (result.newlyPinned) {
          options.onServerIdentityPinned?.({
            publicKeyB64: result.publicKeyB64,
            fingerprint: result.fingerprint,
          });
        }
        this._trustedPublicKey = result.publicKeyB64;
      }
      return null;
    } catch (error) {
      this._stopped = true;
      if (error instanceof ServerIdentityMismatchError) {
        return `server_identity_mismatch: ${error.message}`;
      }
      if (error instanceof InsecureServerUrlError) {
        return `insecure_server_url: ${error.message}`;
      }
      throw error;
    }
  }

  private _openSocket(): Promise<CycleResult> {
    return new Promise<CycleResult>((resolve) => {
      // QA P1-5: authenticate with the persistent device credential when
      // present (resumes the same device/team); fall back to the user token;
      // no token at all -> pure one-time pairing-code redemption.
      const authToken = this._deviceCredential ?? this.options.token;
      const url = buildDeviceWsUrl(this.options.serverUrl, authToken);
      const ws = (this.options.wsFactory ?? defaultWsFactory)(url);
      this._activeWs = ws;
      let paired = false;
      let pairError: string | null = null;
      let settled = false;

      const finish = (outcome: CycleResult) => {
        if (settled) return;
        settled = true;
        this._stopHeartbeat();
        if (this._activeWs === ws) this._activeWs = null;
        try {
          ws.close();
        } catch {
          // already closed
        }
        resolve(outcome);
      };

      const pairFrame: PairRequest = {
        type: "pair",
        pairing_code: this._pairingCode,
        device_name: this.options.deviceName,
        platform: this.options.platform ?? defaultPlatform(),
        capabilities: toWireCapabilities(this.options.capabilities),
        // QA P1-5: declare the saved device record so the server rebinds the
        // SAME row instead of minting a new one (omitted on first pairing).
        ...(this._deviceId !== null ? { device_id: this._deviceId } : {}),
      };

      ws.on("open", () => {
        ws.send(JSON.stringify(pairFrame));
      });

      ws.on("message", (raw: never) => {
        let frame: Record<string, unknown>;
        try {
          frame = JSON.parse(String(raw)) as Record<string, unknown>;
        } catch {
          return;
        }
        if (frame.type === "paired") {
          const response = frame as unknown as PairResponse;
          paired = true;
          this._deviceId = response.device_id;
          this._teamId = response.team_id;
          this._deviceName = response.name;
          const mergedCapabilities: DeviceCapabilitiesExt = {
            ...(response.capabilities as DeviceCapabilitiesExt),
            ...(this._localAllowScreen !== undefined
              ? { allowScreen: this._localAllowScreen, allow_screen: this._localAllowScreen }
              : {}),
            ...(this._localAllowInput !== undefined
              ? { allowInput: this._localAllowInput, allow_input: this._localAllowInput }
              : {}),
          };
          this._capabilities = mergedCapabilities;
          if (
            this.mcpManager &&
            response.capabilities &&
            typeof this.mcpManager.setCapabilities === "function"
          ) {
            this.mcpManager.setCapabilities(mergedCapabilities);
          }
          // QA P1-5: keep the freshly minted credential for every later
          // reconnect (shown once by the server; never re-minted afterwards).
          if (typeof response.device_credential === "string" && response.device_credential) {
            this._deviceCredential = response.device_credential;
          }
          this._startHeartbeat(ws);
          this._setStatus("online");
        } else if (frame.type === "pair_failed") {
          const error = (frame.error as { message?: string } | undefined) ?? {};
          pairError = error.message ?? "pairing failed";
          this.options.onLog?.(`pair failed: ${pairError}`);
          finish({ paired: false, pairError });
        } else if (frame.type === "rpc.request") {
          void this._handleRpc(ws, frame);
        }
        // pong / event frames: nothing to do device-side.
      });

      ws.on("close", () => {
        finish({ paired, pairError });
      });

      ws.on("error", () => {
        // `close` always follows an error; the close handler settles.
      });
    });
  }

  private async _tryRefreshPairingCode(): Promise<boolean> {
    const provider =
      this.options.fetchFreshPairingCode ??
      (() => restFetchFreshPairingCode(this.options.serverUrl, this.options.token));
    try {
      this._pairingCode = await provider();
      this.options.onLog?.("pairing code refreshed via REST");
      return true;
    } catch (error) {
      this.options.onLog?.(`pairing code refresh failed: ${String(error)}`);
      return false;
    }
  }

  private _waitForPairingCode(): Promise<void> {
    return new Promise<void>((resolve) => {
      this._pairingCodeWaiter = () => resolve();
    });
  }

  // -- keep-alive ------------------------------------------------------------------

  private _startHeartbeat(ws: WebSocketLike): void {
    this._stopHeartbeat();
    const interval = this.options.heartbeatIntervalMs ?? DEFAULT_HEARTBEAT_MS;
    this._heartbeatTimer = setInterval(() => {
      try {
        ws.send(JSON.stringify({ type: "heartbeat" }));
      } catch {
        this._stopHeartbeat();
      }
    }, interval);
  }

  private _stopHeartbeat(): void {
    if (this._heartbeatTimer !== null) {
      clearInterval(this._heartbeatTimer);
      this._heartbeatTimer = null;
    }
  }

  // -- RPC dispatch ----------------------------------------------------------------

  private async _handleRpc(ws: WebSocketLike, frame: Record<string, unknown>): Promise<void> {
    const requestId = String(frame.request_id ?? "");
    const op = String(frame.op ?? "");
    const payload = (frame.payload as Record<string, unknown> | undefined) ?? {};
    try {
      const result = await this._dispatch(op, payload);
      ws.send(
        JSON.stringify({
          type: "rpc.response",
          request_id: requestId,
          ok: true,
          result,
        }),
      );
    } catch (error) {
      const code =
        typeof (error as { rpcCode?: string }).rpcCode === "string"
          ? (error as { rpcCode: string }).rpcCode
          : "device_error";
      ws.send(
        JSON.stringify({
          type: "rpc.response",
          request_id: requestId,
          ok: false,
          result: null,
          error: { code, message: error instanceof Error ? error.message : String(error) },
        }),
      );
    }
  }

  private async _dispatch(
    op: string,
    payload: Record<string, unknown>,
  ): Promise<object> {
    switch (op) {
      case "ping":
        return { pong: true, at: new Date().toISOString() };
      case "file.list":
        return { entries: await this.fileExecutor.list(str(payload.path)) };
      case "file.read":
        return await this.fileExecutor.read(
          str(payload.path),
          num(payload.offset) ?? 0,
          num(payload.limit) ?? 2000,
        );
      case "file.write":
        return this.fileExecutor.write(str(payload.path), str(payload.content));
      case "file.delete":
        return this.fileExecutor.delete(str(payload.path));
      case "file.glob":
        return this.fileExecutor.glob(str(payload.pattern ?? "*"), payload.path ? str(payload.path) : null);
      case "file.grep":
        return this.fileExecutor.grep(
          str(payload.pattern ?? ""),
          payload.path ? str(payload.path) : null,
          payload.glob ? str(payload.glob) : null,
          num(payload.max_count) ?? 200,
          Boolean(payload.ignore_case),
        );
      case "exec.run": {
        const command = str(payload.command ?? "");
        const timeout = num(payload.timeout) ?? null;
        if (this.options.confirmExecLocally) {
          const verdict = await this.options.confirmExecLocally({
            toolName: "device_exec",
            arguments: { command, timeout },
            reason: "confirmExecLocally",
          });
          const approved = typeof verdict === "boolean" ? verdict : verdict.approved;
          if (!approved) {
            throw withCode(
              new Error(
                typeof verdict === "object" && verdict.reason
                  ? `local confirmation denied: ${verdict.reason}`
                  : "local confirmation denied",
              ),
              "confirmation_denied",
            );
          }
        }
        return this.commandExecutor.run(command, timeout);
      }
      case "web.fetch": {
        const url = str(payload.url ?? "");
        const response = await fetch(url);
        const body = await response.text();
        return {
          url,
          status: response.status,
          body: body.slice(0, MAX_WEB_FETCH_BYTES),
        };
      }
      case "browser.open":
      case "browser.navigate":
      case "browser.snapshot":
      case "browser.action": {
        // P3-PR3: `browser.action` carries the full co-browser vocabulary;
        // the legacy ops map to their matching action name.
        const action =
          op === "browser.action" ? str(payload.action ?? "") : op.slice("browser.".length);
        const outcome = await this.browserHandler.action(action, payload);
        if (!outcome.ok) {
          throw withCode(
            new Error(outcome.error?.message ?? "browser action failed"),
            outcome.error?.code ?? "browser_error",
          );
        }
        return outcome.result;
      }
      case "device.mcp_call": {
        // P3-PR3: invoke a tool of an MCP server mounted on this device or one
        // of the native desktop control tools (through `target_device` routing).
        if (!this.mcpManager) {
          throw withCode(new Error("no MCP manager mounted on this device"), "mcp_unavailable");
        }
        const tool = str(payload.tool ?? "");
        const args =
          payload.arguments !== null && typeof payload.arguments === "object"
            ? (payload.arguments as Record<string, unknown>)
            : {};
        return await this.mcpManager.callTool(tool, args);
      }
      default:
        throw withCode(new Error(`unsupported op: ${op}`), "unknown_op");
    }
  }

  private _setStatus(status: DeviceAgentStatus, detail?: string): void {
    this._status = status;
    this.options.onStatusChange?.(status, detail);
  }
}

// ---------------------------------------------------------------------------
// Helpers.
// ---------------------------------------------------------------------------

function buildDeviceWsUrl(serverUrl: string, token: string): string {
  const url = new URL(serverUrl);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  url.pathname = "/api/v2/devices/ws";
  // QA P1-5: an empty token means pure code-only pairing — omit the query
  // parameter entirely so the gateway takes the no-token code path.
  if (token) {
    url.search = `?token=${encodeURIComponent(token)}`;
  }
  return url.toString();
}

function defaultWsFactory(url: string): WebSocketLike {
  const socket: WebSocket = new WebSocket(url);
  return {
    send: (data: string) => {
      socket.send(data);
    },
    close: (code?: number, reason?: string) => {
      socket.close(code, reason);
    },
    on: (type, listener) => {
      (socket.on as (event: string, fn: (...args: never[]) => void) => void)(type, listener);
    },
  };
}

/** Token-based automatic re-pairing against a running ovo-server. */
export async function restFetchFreshPairingCode(
  serverUrl: string,
  token: string,
): Promise<string> {
  const base = serverUrl.replace(/\/+$/, "");
  const headers = { Authorization: `Bearer ${token}` };
  const spaceResponse = await fetch(`${base}/api/v2/teams/me/space`, { headers });
  if (!spaceResponse.ok) {
    throw new Error(`teams/me/space failed (${spaceResponse.status})`);
  }
  const space = (await spaceResponse.json()) as { id: string };
  const codeResponse = await fetch(
    `${base}/api/v2/teams/${space.id}/devices/pairing-codes`,
    { method: "POST", headers: { ...headers, "Content-Type": "application/json" }, body: "{}" },
  );
  if (!codeResponse.ok) {
    throw new Error(`pairing-codes failed (${codeResponse.status})`);
  }
  const created = (await codeResponse.json()) as { code: string };
  return created.code;
}

function toWireCapabilities(
  capabilities: PartialDeviceCapabilities | undefined,
): Partial<DeviceCapabilities> | undefined {
  if (!capabilities) return undefined;
  // The frozen v4 PairRequest schema is closed (additionalProperties: false):
  // only the four wire capability flags travel in the pair frame. Desktop
  // flags stay local to this device.
  const wire: Partial<DeviceCapabilities> = {};
  if (capabilities.allow_exec !== undefined) wire.allow_exec = capabilities.allow_exec;
  if (capabilities.allow_file_write !== undefined) wire.allow_file_write = capabilities.allow_file_write;
  if (capabilities.allow_web_fetch !== undefined) wire.allow_web_fetch = capabilities.allow_web_fetch;
  if (capabilities.allow_browser !== undefined) wire.allow_browser = capabilities.allow_browser;
  return wire;
}

function defaultPlatform(): string {
  return process.platform || "unknown";
}

function str(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function num(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function withCode(error: Error, code: string): Error {
  return Object.assign(error, { rpcCode: code });
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export { DEVICE_RPC_PROTOCOL_V4 };