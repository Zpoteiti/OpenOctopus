/** Mirror of the frozen v4 contract constant (packages/protocol/types.ts). */

import { DEVICE_RPC_PROTOCOL_V4 as PROTOCOL_V4 } from "@ovo/protocol";

/**
 * Re-exported so runtime code (compiled JS) never has to import the
 * TypeScript source directly — the value is identical to the frozen
 * `packages/protocol` contract by construction (this re-export IS the
 * contract value).
 */
export const DEVICE_RPC_PROTOCOL_V4 = PROTOCOL_V4;

/** Registered Device RPC v4 operations (mirrors the JSON Schema op enum). */
export const DEVICE_RPC_OPS = [
  "ping",
  "file.list",
  "file.read",
  "file.write",
  "file.delete",
  "file.glob",
  "file.grep",
  "exec.run",
  "web.fetch",
  "browser.open",
  "browser.navigate",
  "browser.snapshot",
  "browser.action",
  "device.mcp_call",
] as const;

export type DeviceRpcOp = (typeof DEVICE_RPC_OPS)[number];