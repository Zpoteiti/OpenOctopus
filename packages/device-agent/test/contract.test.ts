/**
 * Contract sync: the engine mirrors the FROZEN packages/protocol v4 contract
 * (types.ts + schema/device_rpc_v4.schema.json) exactly — one const value,
 * one op enum.
 */

import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";

import { DEVICE_RPC_OPS, DEVICE_RPC_PROTOCOL_V4 } from "../src/contract";

const here = path.dirname(fileURLToPath(import.meta.url));
const protocolRoot = path.resolve(here, "../../protocol");

describe("v4 contract sync (frozen package)", () => {
  it("re-exports the frozen protocol constant verbatim", () => {
    expect(DEVICE_RPC_PROTOCOL_V4).toBe("ovo-device-rpc/v4");
    const typesSource = readFileSync(path.join(protocolRoot, "types.ts"), "utf-8");
    expect(typesSource).toContain('export const DEVICE_RPC_PROTOCOL_V4 = "ovo-device-rpc/v4"');
  });

  it("op enum matches the JSON Schema op enum exactly", () => {
    const schema = JSON.parse(
      readFileSync(path.join(protocolRoot, "schema", "device_rpc_v4.schema.json"), "utf-8"),
    ) as Record<string, unknown>;
    const opEnum = findOpEnum(schema);
    expect(opEnum).not.toBeNull();
    expect([...DEVICE_RPC_OPS].sort()).toEqual((opEnum as string[]).sort());
  });
});

/** Locate the op enum inside the fully-inlined JSON Schema. */
function findOpEnum(node: unknown): string[] | null {
  if (node === null || typeof node !== "object") return null;
  if (Array.isArray(node)) {
    for (const item of node) {
      const found = findOpEnum(item);
      if (found) return found;
    }
    return null;
  }
  const record = node as Record<string, unknown>;
  // Preferred: properties.op.enum (the nats_rpc_request / rpc_request shape).
  const properties = record.properties as Record<string, unknown> | undefined;
  const opProperty = properties?.op as Record<string, unknown> | undefined;
  if (opProperty && Array.isArray(opProperty.enum)) {
    return opProperty.enum as string[];
  }
  // Fallback: any enum array that contains a registered op.
  if (Array.isArray(record.enum) && (record.enum as unknown[]).includes("exec.run")) {
    return record.enum as string[];
  }
  for (const value of Object.values(record)) {
    const found = findOpEnum(value);
    if (found) return found;
  }
  return null;
}