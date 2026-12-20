/**
 * OpenOctopus v2 — Device RPC v4 TypeScript contract.
 *
 * TypeScript mirror of `schema/device_rpc_v4.schema.json` (Pydantic mirror:
 * apps/server/src/ovo_server/protocol/device_rpc.py). Consumed by the Phase 3
 * Electron desktop app and any web client that talks to the device gateway.
 *
 * Wire subjects (single source of truth — blueprint §2.1):
 *   ovo.device.{team_id}.{device_id}.rpc       — request/reply (NATS)
 *   ovo.device.{team_id}.{device_id}.presence  — online/offline/heartbeat
 *
 * Iron law: every object is closed (`additionalProperties: false` in the JSON
 * Schema); these interfaces intentionally have no index signatures.
 */

export const DEVICE_RPC_PROTOCOL_V4 = "ovo-device-rpc/v4" as const;

/** Registered Device RPC v4 operations. */
export type DeviceRpcOp =
  | "ping"
  | "file.list"
  | "file.read"
  | "file.write"
  | "file.delete"
  | "file.glob"
  | "file.grep"
  | "exec.run"
  | "web.fetch"
  | "browser.open"
  | "browser.navigate"
  | "browser.snapshot"
  | "browser.action"
  | "device.mcp_call";

/** Hard capability switches enforced server-side (devices table). */
export interface DeviceCapabilities {
  allow_exec: boolean;
  allow_file_write: boolean;
  allow_web_fetch: boolean;
  allow_browser: boolean;
}

/** Structured error carried in every failed envelope. */
export interface RpcError {
  code: string;
  message: string;
}

// -- WebSocket frames (device <-> server) ------------------------------------

export interface PairRequest {
  type: "pair";
  pairing_code: string;
  device_name?: string;
  platform?: string;
  capabilities?: Partial<DeviceCapabilities>;
  /** QA P1-5: a reconnecting engine declares the device record it holds. */
  device_id?: string; // uuid
}

export interface PairResponse {
  type: "paired";
  device_id: string; // uuid
  team_id: string; // uuid
  name: string;
  platform: string;
  capabilities: DeviceCapabilities;
  /** QA P1-5: persistent device credential (`ovo_dev_...`), shown once at pairing. */
  device_credential?: string;
}

export interface PairError {
  type: "pair_failed";
  error: RpcError;
}

export interface HeartbeatFrame {
  type: "heartbeat";
  at?: string; // ISO-8601 date-time
}

export interface RpcRequestFrame {
  type: "rpc.request";
  request_id: string; // uuid
  op: DeviceRpcOp;
  payload: Record<string, unknown>;
}

export interface RpcResponseFrame {
  type: "rpc.response";
  request_id: string; // uuid
  ok: boolean;
  result?: Record<string, unknown>;
  error?: RpcError;
}

export interface DeviceEventFrame {
  type: "event";
  event: string;
  data?: Record<string, unknown>;
}

export interface PongFrame {
  type: "pong";
  at?: string; // ISO-8601 date-time
}

/** Any frame a device may send over the WebSocket. */
export type DeviceUpstreamFrame =
  | PairRequest
  | HeartbeatFrame
  | RpcResponseFrame
  | DeviceEventFrame;

/** Any frame the server may send over the WebSocket. */
export type DeviceDownstreamFrame =
  | PairResponse
  | PairError
  | RpcRequestFrame
  | PongFrame;

// -- NATS envelopes (replica <-> WS-holding replica) --------------------------

export interface NatsRpcRequest {
  protocol: typeof DEVICE_RPC_PROTOCOL_V4;
  request_id: string; // uuid
  op: DeviceRpcOp;
  payload: Record<string, unknown>;
  caller_team_id: string; // uuid
  caller_user_id: string; // uuid
}

export interface NatsRpcResponse {
  protocol: typeof DEVICE_RPC_PROTOCOL_V4;
  request_id: string; // uuid
  ok: boolean;
  result?: Record<string, unknown>;
  error?: RpcError;
}

export interface PresenceEvent {
  protocol: typeof DEVICE_RPC_PROTOCOL_V4;
  state: "online" | "offline";
  team_id: string; // uuid
  device_id: string; // uuid
  replica_id: string; // uuid
  at: string; // ISO-8601 date-time
}

// -- Per-op payload contracts (documented in packages/protocol/README.md) ----

export interface FileListPayload {
  /** Directory path. "" / undefined / "/" all normalize to "." server-side. */
  path?: string;
}

export interface FileListResult {
  entries: Array<{
    path: string;
    is_dir: boolean;
    size: number;
    modified_at: string; // ISO-8601
  }>;
}

export interface FileReadPayload {
  path: string;
  offset?: number; // 0-indexed first line
  limit?: number; // max lines (0 = no pagination fields)
}

export interface FileReadResult {
  file_data?: { content: string; encoding: string };
  start_line?: number; // 1-indexed
  end_line?: number;
  total_lines?: number;
  next_offset?: number | null;
  no_lines_requested?: boolean;
}

export interface FileWritePayload {
  path: string;
  content: string;
}

export interface FileDeletePayload {
  path: string;
}

export interface FileGlobPayload {
  pattern: string;
  path?: string;
}

export interface FileGrepPayload {
  pattern: string;
  path?: string;
  glob?: string;
  max_count?: number;
  ignore_case?: boolean;
}

export interface ExecRunPayload {
  command: string;
  timeout?: number; // seconds
}

export interface ExecRunResult {
  output: string;
  exit_code: number;
  truncated: boolean;
}

export interface WebFetchPayload {
  url: string;
}

/**
 * `browser.action` — the generic browser op (Phase 3 P3-PR3 co-browser).
 * Additive v4 extension: one closed branch carrying an `action` discriminator
 * plus per-action parameters. The Electron co-browser answers it over CDP
 * (`webContents.debugger`); zero system permissions, never steals the mouse.
 */
export interface BrowserActionPayload {
  action:
    | "open"
    | "navigate"
    | "snapshot"
    | "click"
    | "type"
    | "press"
    | "scroll"
    | "screenshot"
    | "tabs.list"
    | "tabs.open"
    | "tabs.close"
    | "wait";
  url?: string;
  x?: number;
  y?: number;
  text?: string;
  key?: string;
  deltaX?: number;
  deltaY?: number;
  ms?: number;
  tabId?: string;
}

/**
 * `device.mcp_call` — generic invocation of a tool exposed by an MCP server
 * mounted on the device (Phase 3 P3-PR3: Freefall-enhanced Computer Use is
 * mounted as a child MCP server and reached by the cloud Agent through
 * `target_device` routing). `arguments` is free-form JSON.
 */
export interface DeviceMcpCallPayload {
  tool: string;
  arguments?: Record<string, unknown>;
}