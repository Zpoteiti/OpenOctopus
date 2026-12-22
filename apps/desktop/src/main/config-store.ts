/**
 * Config store — pure, injectable token encryption for the desktop config
 * file. When Electron's safeStorage (OS keyring) is available the device
 * token and persistent device credential are encrypted into `tokenEncrypted`
 * / `deviceCredentialEncrypted` (base64); otherwise they are stored as
 * plaintext (e.g. headless Linux without a keyring) with a console warning.
 * Secrets are never logged.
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

/** On-disk shape: secrets are stored encrypted (base64) when the OS keyring is
 *  available; headless hosts without a keyring keep the plaintext fields. */
interface StoredConfig {
  serverUrl?: string;
  token?: string;
  tokenEncrypted?: string;
  deviceName?: string;
  pairingCode?: string;
  fileRoot?: string;
  deviceCredential?: string;
  deviceCredentialEncrypted?: string;
  deviceId?: string | null;
  teamId?: string | null;
}

function isString(value: unknown): value is string {
  return typeof value === "string";
}

function isNonEmptyString(value: unknown): value is string {
  return isString(value) && value.length > 0;
}

/** Serialize a DeviceConfig for disk, encrypting secrets when possible. */
export function serializeConfig(config: DeviceConfig, safeStorage: SafeStorageLike | null): string {
  if (safeStorage && safeStorage.isEncryptionAvailable()) {
    const stored: Record<string, unknown> = {
      ...config,
      token: undefined,
      tokenEncrypted: safeStorage.encryptString(config.token).toString("base64"),
    };
    if (isNonEmptyString(config.deviceCredential)) {
      stored.deviceCredential = undefined;
      stored.deviceCredentialEncrypted = safeStorage
        .encryptString(config.deviceCredential)
        .toString("base64");
    } else {
      stored.deviceCredentialEncrypted = undefined;
    }
    return JSON.stringify(stored, null, 2);
  }
  console.warn("[ovo-desktop] safeStorage unavailable — device secrets stored in plaintext");
  return JSON.stringify(config, null, 2);
}

/** Parse a stored config; decrypts encrypted secrets or reads plaintext fallback. */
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

  const config: DeviceConfig = {
    serverUrl: stored.serverUrl,
    token,
    deviceName: isString(stored.deviceName) ? stored.deviceName : "",
    pairingCode: isString(stored.pairingCode) ? stored.pairingCode : "",
    fileRoot: isString(stored.fileRoot) ? stored.fileRoot : "",
  };

  const hasOwn = (key: keyof StoredConfig): boolean =>
    Object.prototype.hasOwnProperty.call(stored, key);
  if (hasOwn("deviceCredentialEncrypted") || hasOwn("deviceCredential")) {
    config.deviceCredential = resolveDeviceCredential(stored, safeStorage);
  }
  if (hasOwn("deviceId")) config.deviceId = isString(stored.deviceId) ? stored.deviceId : null;
  if (hasOwn("teamId")) config.teamId = isString(stored.teamId) ? stored.teamId : null;
  return config;
}

/** The encrypted token wins when decryptable; plaintext is the fallback on
 *  keyring-less hosts. Never logs the token. */
function resolveToken(stored: StoredConfig, safeStorage: SafeStorageLike | null): string | null {
  if (isNonEmptyString(stored.tokenEncrypted)) {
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

/** The encrypted device credential wins when decryptable; plaintext is the
 *  fallback on keyring-less hosts. Never logs the credential. */
function resolveDeviceCredential(
  stored: StoredConfig,
  safeStorage: SafeStorageLike | null,
): string | null {
  if (isNonEmptyString(stored.deviceCredentialEncrypted)) {
    if (safeStorage && safeStorage.isEncryptionAvailable()) {
      try {
        return safeStorage.decryptString(Buffer.from(stored.deviceCredentialEncrypted, "base64"));
      } catch {
        console.warn("[ovo-desktop] stored device credential could not be decrypted");
      }
    } else {
      console.warn(
        "[ovo-desktop] safeStorage unavailable — cannot decrypt stored device credential",
      );
    }
    return isString(stored.deviceCredential) ? stored.deviceCredential : null;
  }
  return isString(stored.deviceCredential) ? stored.deviceCredential : null;
}
