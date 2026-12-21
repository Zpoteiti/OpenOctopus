/**
 * Config store — pure, injectable token encryption for the desktop config
 * file. When Electron's safeStorage (OS keyring) is available the device
 * token is encrypted into `tokenEncrypted` (base64); otherwise the token is
 * stored as plaintext (e.g. headless Linux without a keyring) with a console
 * warning. Legacy plaintext configs are read transparently for smooth
 * migration. The token is never logged.
 *
 * No Electron imports here — the main process injects `safeStorage`, tests
 * inject a fake (unit-tested without a display / keyring).
 */

import type { DeviceConfig } from "../device/bridge";

/** Structural subset of Electron's safeStorage (injectable for tests). */
export interface SafeStorageLike {
  isEncryptionAvailable(): boolean;
  encryptString(s: string): Buffer;
  decryptString(b: Buffer): string;
}

/** On-disk shape: the token moves to `tokenEncrypted` (base64) when the OS
 *  keyring is available; legacy plaintext configs keep `token`. */
interface StoredConfig {
  serverUrl?: string;
  token?: string;
  tokenEncrypted?: string;
  deviceName?: string;
  pairingCode?: string;
  fileRoot?: string;
}

function isString(value: unknown): value is string {
  return typeof value === "string";
}

/** Serialize a DeviceConfig for disk, encrypting the token when possible. */
export function serializeConfig(config: DeviceConfig, safeStorage: SafeStorageLike | null): string {
  if (safeStorage && safeStorage.isEncryptionAvailable()) {
    const stored = {
      ...config,
      token: undefined,
      tokenEncrypted: safeStorage.encryptString(config.token).toString("base64"),
    };
    return JSON.stringify(stored, null, 2);
  }
  console.warn("[ovo-desktop] safeStorage unavailable — device token stored in plaintext");
  return JSON.stringify(config, null, 2);
}

/** Parse a stored config; decrypts `tokenEncrypted`, migrates legacy plaintext. */
export function parseConfig(raw: string, safeStorage: SafeStorageLike | null): DeviceConfig | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!parsed || typeof parsed !== "object") return null;

  const stored = parsed as StoredConfig;
  if (!isString(stored.serverUrl)) return null;

  const token = resolveToken(stored, safeStorage);
  if (token === null) return null;

  return {
    serverUrl: stored.serverUrl,
    token,
    deviceName: isString(stored.deviceName) ? stored.deviceName : "",
    pairingCode: isString(stored.pairingCode) ? stored.pairingCode : "",
    fileRoot: isString(stored.fileRoot) ? stored.fileRoot : "",
  };
}

/** The encrypted token wins when decryptable; legacy plaintext is the
 *  fallback (smooth migration + keyring-less hosts). Never logs the token. */
function resolveToken(stored: StoredConfig, safeStorage: SafeStorageLike | null): string | null {
  if (isString(stored.tokenEncrypted) && stored.tokenEncrypted.length > 0) {
    if (safeStorage && safeStorage.isEncryptionAvailable()) {
      try {
        return safeStorage.decryptString(Buffer.from(stored.tokenEncrypted, "base64"));
      } catch {
        console.warn("[ovo-desktop] stored device token could not be decrypted");
      }
    } else {
      console.warn("[ovo-desktop] safeStorage unavailable — cannot decrypt stored device token");
    }
    return isString(stored.token) ? stored.token : null;
  }
  return isString(stored.token) ? stored.token : null;
}