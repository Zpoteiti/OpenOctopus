/** config-store: encrypted token round-trip, legacy migration, fallback + corrupt data. */

import { describe, expect, it, vi } from "vitest";

import type { DeviceConfig } from "../src/device/bridge";
import { parseConfig, serializeConfig, type SafeStorageLike } from "../src/main/config-store";

const CONFIG: DeviceConfig = {
  serverUrl: "http://127.0.0.1:8090",
  token: "super-secret-token",
  deviceName: "macbook-pro",
  pairingCode: "ABCD1234",
  fileRoot: "/home/ovo",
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
  it("encrypts the token on save and round-trips it on load", () => {
    const safeStorage = fakeSafeStorage();
    const raw = serializeConfig(CONFIG, safeStorage);

    const stored = JSON.parse(raw) as Record<string, unknown>;
    expect(stored.tokenEncrypted).toBe(
      Buffer.from(`enc:${CONFIG.token}`, "utf-8").toString("base64"),
    );
    expect(stored.token).toBeUndefined();
    expect(raw).not.toContain(CONFIG.token); // the token never sits on disk in plaintext

    expect(parseConfig(raw, safeStorage)).toEqual(CONFIG);
  });

  it("reads a legacy plaintext config transparently (smooth migration)", () => {
    const legacy = JSON.stringify(CONFIG); // old shape: plaintext token
    expect(parseConfig(legacy, fakeSafeStorage())).toEqual(CONFIG);
  });

  it("falls back to plaintext when safeStorage is unavailable, with a warning", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    try {
      // Save without a keyring: plaintext token + warning.
      const raw = serializeConfig(CONFIG, null);
      expect(JSON.parse(raw).token).toBe(CONFIG.token);
      expect(warn).toHaveBeenCalledTimes(1);

      // Read it back without a keyring: transparent plaintext.
      warn.mockClear();
      expect(parseConfig(raw, null)).toEqual(CONFIG);
      expect(warn).not.toHaveBeenCalled();

      // Encrypted blob but no keyring: cannot decrypt -> warn + null.
      const encrypted = serializeConfig(CONFIG, fakeSafeStorage());
      warn.mockClear();
      expect(parseConfig(encrypted, null)).toBeNull();
      expect(warn).toHaveBeenCalledTimes(1);

      // Mixed state (encrypted + legacy plaintext) without a keyring: plaintext wins.
      const mixed = JSON.stringify({ ...CONFIG, tokenEncrypted: "ZW5jOnhodGVyLXNlY3JldC10b2tlbg==" });
      warn.mockClear();
      expect(parseConfig(mixed, null)).toEqual(CONFIG);
      expect(warn).toHaveBeenCalledTimes(1);

      // The token value itself is never logged.
      for (const call of warn.mock.calls) {
        expect(String(call[0])).not.toContain(CONFIG.token);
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