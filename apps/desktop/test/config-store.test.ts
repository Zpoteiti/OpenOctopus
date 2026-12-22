/** config-store: encrypted token/credential round-trip, legacy migration, fallback + corrupt data. */

import { describe, expect, it, vi } from "vitest";

import type { DeviceConfig } from "../src/device/bridge";
import { parseConfig, serializeConfig, type SafeStorageLike } from "../src/main/config-store";

const CONFIG: DeviceConfig = {
  serverUrl: "http://127.0.0.1:8090",
  token: "super-secret-token",
  deviceName: "macbook-pro",
  pairingCode: "ABCD1234",
  fileRoot: "/home/ovo",
  deviceCredential: "ovo_dev_super_secret_credential",
  deviceId: "device-uuid",
  teamId: "team-uuid",
};

/** Deterministic fake keyring: encrypt prefixes "enc:", decrypt reverses it. */
function fakeSafeStorage(): SafeStorageLike {
  return {
    isEncryptionAvailable: () => true,
    encryptString: (s) => Buffer.from(`enc:${s}`, "utf-8"),
    decryptString: (b) => {
      const raw = b.toString("utf-8");
      if (!raw.startsWith("enc:")) throw new Error("not an encrypted blob");
      return raw.slice("enc:".length);
    },
  };
}

describe("config-store", () => {
  it("encrypts token + device credential on save and round-trips them on load", () => {
    const safeStorage = fakeSafeStorage();
    const raw = serializeConfig(CONFIG, safeStorage);

    const stored = JSON.parse(raw) as Record<string, unknown>;
    expect(stored.tokenEncrypted).toBe(
      Buffer.from(`enc:${CONFIG.token}`, "utf-8").toString("base64"),
    );
    expect(stored.token).toBeUndefined();
    expect(stored.deviceCredentialEncrypted).toBe(
      Buffer.from(`enc:${CONFIG.deviceCredential}`, "utf-8").toString("base64"),
    );
    expect(stored.deviceCredential).toBeUndefined();
    expect(stored.deviceId).toBe(CONFIG.deviceId);
    expect(stored.teamId).toBe(CONFIG.teamId);
    expect(raw).not.toContain(CONFIG.token as string); // never plaintext on disk
    expect(raw).not.toContain(CONFIG.deviceCredential as string);

    expect(parseConfig(raw, safeStorage)).toEqual(CONFIG);
  });

  it("reads a legacy plaintext config transparently (smooth migration)", () => {
    const legacy = JSON.stringify(CONFIG); // old shape: plaintext token/credential
    expect(parseConfig(legacy, fakeSafeStorage())).toEqual(CONFIG);

    const oldShape = JSON.stringify({
      serverUrl: CONFIG.serverUrl,
      token: CONFIG.token,
      deviceName: CONFIG.deviceName,
      pairingCode: CONFIG.pairingCode,
      fileRoot: CONFIG.fileRoot,
    });
    expect(parseConfig(oldShape, fakeSafeStorage())).toEqual({
      serverUrl: CONFIG.serverUrl,
      token: CONFIG.token,
      deviceName: CONFIG.deviceName,
      pairingCode: CONFIG.pairingCode,
      fileRoot: CONFIG.fileRoot,
    });
  });

  it("falls back to plaintext when safeStorage is unavailable, with a warning", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    try {
      // Save without a keyring: plaintext token + credential + warning.
      const raw = serializeConfig(CONFIG, null);
      expect(JSON.parse(raw).token).toBe(CONFIG.token);
      expect(JSON.parse(raw).deviceCredential).toBe(CONFIG.deviceCredential);
      expect(warn).toHaveBeenCalledTimes(1);

      // Read it back without a keyring: transparent plaintext.
      warn.mockClear();
      expect(parseConfig(raw, null)).toEqual(CONFIG);
      expect(warn).not.toHaveBeenCalled();

      // Encrypted blob but no keyring: cannot decrypt token -> warn + null.
      const encrypted = serializeConfig(CONFIG, fakeSafeStorage());
      warn.mockClear();
      expect(parseConfig(encrypted, null)).toBeNull();
      expect(warn).toHaveBeenCalledTimes(1);

      // Mixed state (encrypted + legacy plaintext) without a keyring: plaintext wins.
      const mixed = JSON.stringify({ ...CONFIG, tokenEncrypted: "ZW5jOnhodGVyLXNlY3JldC10b2tlbg==" });
      warn.mockClear();
      expect(parseConfig(mixed, null)).toEqual(CONFIG);
      expect(warn).toHaveBeenCalledTimes(1);

      // The secrets themselves are never logged.
      for (const call of warn.mock.calls) {
        const message = String(call[0]);
        expect(message).not.toContain(CONFIG.token as string);
        expect(message).not.toContain(CONFIG.deviceCredential as string);
      }
    } finally {
      warn.mockRestore();
    }
  });

  it("falls back to plaintext credential when safeStorage disappears after encryption", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    try {
      const withBoth = JSON.stringify({
        serverUrl: CONFIG.serverUrl,
        token: CONFIG.token,
        deviceName: CONFIG.deviceName,
        pairingCode: CONFIG.pairingCode,
        fileRoot: CONFIG.fileRoot,
        deviceCredential: CONFIG.deviceCredential,
        deviceCredentialEncrypted: Buffer.from("enc:ignored", "utf-8").toString("base64"),
        deviceId: CONFIG.deviceId,
        teamId: CONFIG.teamId,
      });
      warn.mockClear();
      const parsed = parseConfig(withBoth, null);
      expect(parsed?.deviceCredential).toBe(CONFIG.deviceCredential);
      expect(parsed?.deviceId).toBe(CONFIG.deviceId);
      expect(parsed?.teamId).toBe(CONFIG.teamId);
      expect(warn).toHaveBeenCalled();
      for (const call of warn.mock.calls) {
        expect(String(call[0])).not.toContain(CONFIG.deviceCredential as string);
      }
    } finally {
      warn.mockRestore();
    }
  });

  it("returns null for missing or corrupt data", () => {
    const safeStorage = fakeSafeStorage();

    expect(parseConfig("not json {", safeStorage)).toBeNull(); // malformed JSON
    expect(parseConfig('"just a string"', safeStorage)).toBeNull(); // non-object
    expect(parseConfig(JSON.stringify({ token: "t" }), safeStorage)).toBeNull(); // missing serverUrl
    expect(parseConfig(JSON.stringify({ serverUrl: "http://x" }), safeStorage)).toBeNull(); // missing token

    const corrupt = JSON.stringify({
      serverUrl: CONFIG.serverUrl,
      tokenEncrypted: Buffer.from("garbage-not-encrypted", "utf-8").toString("base64"),
    });
    expect(parseConfig(corrupt, safeStorage)).toBeNull(); // undecryptable blob
  });
});
