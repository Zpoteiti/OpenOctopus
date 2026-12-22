/**
 * Security policy — an optional, admin-controlled JSON file that constrains the
 * desktop app beyond what a user may change in the UI (M4 remote-control
 * security baseline).
 *
 *   {
 *     "lockedServerUrl": "https://cloud.example.com",   // only server allowed
 *     "requireServerIdentity": true,                    // refuse unverifiable servers
 *     "confirmExecLocally": true                        // confirm exec on the device
 *   }
 *
 * Pure + injectable: the platform, the environment and the file reader are
 * parameters so the module is unit-testable without a real filesystem. A
 * missing or unreadable policy file is NOT an error — it simply means "no
 * restrictions" (personal installs). No Electron imports.
 */

import { readFileSync } from "node:fs";

import { isLocalLoopbackHost } from "@ovo/device-agent";

export interface SecurityPolicy {
  /** The only server origin the app may connect to (managed deployments). */
  lockedServerUrl?: string;
  /** Refuse to connect when the server cannot prove its Ed25519 identity. */
  requireServerIdentity?: boolean;
  /** Ask the person at the device before running remote commands. */
  confirmExecLocally?: boolean;
}

/** Reads a file to text; injectable so tests never touch the real filesystem. */
export type PolicyReader = (path: string) => string;

const defaultReader: PolicyReader = (path) => readFileSync(path, "utf-8");

/** Where the managed policy lives, unless `OVO_POLICY_FILE` points elsewhere. */
export function defaultPolicyPath(
  platform: NodeJS.Platform = process.platform,
  env: NodeJS.ProcessEnv = process.env,
): string {
  const override = env.OVO_POLICY_FILE?.trim();
  if (override) return override;
  switch (platform) {
    case "darwin":
      return "/Library/Application Support/OpenOctopus/policy.json";
    case "win32":
      return `${env.ProgramData?.trim() || "C:\\ProgramData"}\\OpenOctopus\\policy.json`;
    default:
      return "/etc/openoctopus/policy.json";
  }
}

/**
 * Parse policy JSON. Unknown or malformed fields are ignored (never fatal):
 * a broken policy file must not brick the app, and a bad `lockedServerUrl`
 * must not silently redirect the app somewhere unintended.
 */
export function parseSecurityPolicy(raw: string): SecurityPolicy {
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    console.warn("[ovo-desktop] security policy is not valid JSON — ignored");
    return {};
  }
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
    console.warn("[ovo-desktop] security policy is not a JSON object — ignored");
    return {};
  }
  const source = parsed as Record<string, unknown>;
  const policy: SecurityPolicy = {};

  if (source.lockedServerUrl !== undefined) {
    const locked = normalizeLockedServerUrl(source.lockedServerUrl);
    if (locked !== null) policy.lockedServerUrl = locked;
    else console.warn("[ovo-desktop] security policy lockedServerUrl is invalid — ignored");
  }
  if (source.requireServerIdentity === true) policy.requireServerIdentity = true;
  if (source.confirmExecLocally === true) policy.confirmExecLocally = true;
  return policy;
}

/** Accepts `https://` anywhere, or `http://` on a loopback host; else `null`. */
function normalizeLockedServerUrl(value: unknown): string | null {
  if (typeof value !== "string" || value.trim() === "") return null;
  let url: URL;
  try {
    url = new URL(value.trim());
  } catch {
    return null;
  }
  if (url.username || url.password) return null;
  const secure = url.protocol === "https:";
  const localPlain = url.protocol === "http:" && isLocalLoopbackHost(url.hostname);
  if (!secure && !localPlain) return null;
  return url.origin;
}

/**
 * Load the security policy from `path` (default: the platform's managed
 * location). Returns `{}` when the file is missing or unreadable.
 */
export function loadSecurityPolicy(path?: string, readFile?: PolicyReader): SecurityPolicy {
  const target = path ?? defaultPolicyPath();
  let raw: string;
  try {
    raw = (readFile ?? defaultReader)(target);
  } catch {
    return {};
  }
  return parseSecurityPolicy(raw);
}

/**
 * Enterprise floor for local exec confirmation: a managed policy that sets
 * `confirmExecLocally: true` can never be turned off by the local user.
 */
export function resolveConfirmExecLocally(
  policy: SecurityPolicy,
  userPreference: boolean,
): { confirmExecLocally: boolean; locked: boolean } {
  if (policy.confirmExecLocally === true) {
    return { confirmExecLocally: true, locked: true };
  }
  return { confirmExecLocally: userPreference === true, locked: false };
}

/** True when `serverUrl` is permitted by the policy's `lockedServerUrl`. */
export function isServerUrlAllowed(policy: SecurityPolicy, serverUrl: string): boolean {
  if (!policy.lockedServerUrl) return true;
  try {
    return new URL(serverUrl).origin === policy.lockedServerUrl;
  } catch {
    return false;
  }
}
