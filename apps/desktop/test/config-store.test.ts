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

/** M4: version-2 multi-profile store — per-server credential isolation. */

import {
  defaultDesktopPreferences,
  emptyConfigStore,
  getActiveConfig,
  getDesktopPreferences,
  loadConfigStore,
  normalizeServerOrigin,
  serializeConfigStore,
  upsertDesktopPreferences,
  upsertServerProfile,
} from "../src/main/config-store";

const CLOUD: DeviceConfig = {
  serverUrl: "https://cloud.example.com",
  token: "cloud-token",
  deviceName: "macbook-pro",
  pairingCode: "",
  fileRoot: "/home/ovo",
  deviceCredential: "ovo_dev_cloud_credential",
  deviceId: "device-cloud",
  teamId: "team-cloud",
  serverPublicKey: "cloud-key-b64",
  serverFingerprint: "OVO-AAAA-BBBB-CCCC-DDDD",
};

const LOCAL: DeviceConfig = {
  serverUrl: "http://127.0.0.1:8090",
  token: "local-token",
  deviceName: "macbook-pro",
  pairingCode: "",
  fileRoot: "/home/ovo",
  deviceCredential: "ovo_dev_local_credential",
};

describe("config-store multi-profile (version 2)", () => {
  it("normalizeServerOrigin maps equivalent spellings to one origin", () => {
    expect(normalizeServerOrigin("https://cloud.example.com")).toBe("https://cloud.example.com");
    expect(normalizeServerOrigin("https://Cloud.Example.com:443/")).toBe("https://cloud.example.com");
    expect(normalizeServerOrigin("  http://127.0.0.1:8090/  ")).toBe("http://127.0.0.1:8090");
    expect(normalizeServerOrigin("wss://cloud.example.com:8443/ws")).toBe(
      "https://cloud.example.com:8443",
    );
    expect(normalizeServerOrigin("ws://localhost:9000")).toBe("http://localhost:9000");
    expect(normalizeServerOrigin("https://a.example")).not.toBe(normalizeServerOrigin("https://b.example"));
  });

  it("serializes and loads several profiles with every secret encrypted", () => {
    const safeStorage = fakeSafeStorage();
    const store = upsertServerProfile(
      upsertServerProfile(emptyConfigStore(), CLOUD),
      LOCAL,
    );
    const raw = serializeConfigStore(store, safeStorage);
    const onDisk = JSON.parse(raw) as {
      version: number;
      activeServerOrigin: string;
      profiles: Record<string, Record<string, unknown>>;
    };

    expect(onDisk.version).toBe(2);
    expect(onDisk.activeServerOrigin).toBe("http://127.0.0.1:8090");
    expect(Object.keys(onDisk.profiles).sort()).toEqual([
      "http://127.0.0.1:8090",
      "https://cloud.example.com",
    ]);
    // Secrets never appear in plaintext.
    expect(raw).not.toContain(CLOUD.token);
    expect(raw).not.toContain(CLOUD.deviceCredential as string);
    expect(raw).not.toContain(LOCAL.token);
    expect(raw).not.toContain(LOCAL.deviceCredential as string);
    // Non-secret per-profile fields survive.
    expect(onDisk.profiles["https://cloud.example.com"]?.serverPublicKey).toBe(CLOUD.serverPublicKey);
    expect(onDisk.profiles["https://cloud.example.com"]?.deviceId).toBe(CLOUD.deviceId);

    const loaded = loadConfigStore(raw, safeStorage);
    expect(loaded.profiles["https://cloud.example.com"]).toEqual(CLOUD);
    expect(loaded.profiles["http://127.0.0.1:8090"]).toEqual(LOCAL);
    expect(loaded.activeServerOrigin).toBe("http://127.0.0.1:8090");
    expect(getActiveConfig(loaded)).toEqual(LOCAL);
  });

  it("keeps profiles isolated and upsert never mutates its input", () => {
    const store = upsertServerProfile(emptyConfigStore(), CLOUD);
    const before = JSON.stringify(store);
    const next = upsertServerProfile(store, LOCAL);

    expect(JSON.stringify(store)).toBe(before); // input untouched
    expect(next.profiles["https://cloud.example.com"]).toEqual(CLOUD);
    expect(next.profiles["http://127.0.0.1:8090"]).toEqual(LOCAL);
    expect(next.activeServerOrigin).toBe("http://127.0.0.1:8090");
    expect(getActiveConfig(next)).toEqual(LOCAL);

    // Re-pairing the same server (different spelling) replaces THAT profile only.
    const repaired: DeviceConfig = { ...CLOUD, pairingCode: "NEWCODE", serverUrl: "https://cloud.example.com/" };
    const updated = upsertServerProfile(next, repaired);
    expect(Object.keys(updated.profiles)).toHaveLength(2);
    expect(updated.profiles["https://cloud.example.com"]?.pairingCode).toBe("NEWCODE");
    expect(updated.profiles["http://127.0.0.1:8090"]).toEqual(LOCAL);
  });

  it("wraps a legacy single-object file as the one profile of its server", () => {
    const legacy = JSON.stringify(CONFIG); // plaintext, no `profiles` map
    const store = loadConfigStore(legacy, fakeSafeStorage());
    expect(store.version).toBe(2);
    expect(store.activeServerOrigin).toBe("http://127.0.0.1:8090");
    expect(store.profiles).toEqual({ "http://127.0.0.1:8090": CONFIG });
  });

  it("parseConfig reads a version-2 file and returns the active profile", () => {
    const safeStorage = fakeSafeStorage();
    const store = upsertServerProfile(upsertServerProfile(emptyConfigStore(), LOCAL), CLOUD);
    const raw = serializeConfigStore(store, safeStorage);

    expect(parseConfig(raw, safeStorage)).toEqual(CLOUD); // CLOUD was made active

    const switched = serializeConfigStore({ ...store, activeServerOrigin: "http://127.0.0.1:8090" }, safeStorage);
    expect(parseConfig(switched, safeStorage)).toEqual(LOCAL);

    // An active origin without a profile falls back to the first profile.
    const orphan = serializeConfigStore({ ...store, activeServerOrigin: "https://gone.example" }, safeStorage);
    expect(parseConfig(orphan, safeStorage)).toBeTruthy();

    // Without a keyring, encrypted secrets cannot be read: no profile survives.
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    try {
      expect(loadConfigStore(raw, null).profiles).toEqual({});
    } finally {
      warn.mockRestore();
    }
  });

  it("skips unreadable profiles and survives corrupt version-2 files", () => {
    const safeStorage = fakeSafeStorage();
    const good = serializeConfig(CLOUD, safeStorage);
    const mixed = JSON.stringify({
      version: 2,
      activeServerOrigin: "https://cloud.example.com",
      profiles: {
        "https://cloud.example.com": JSON.parse(good),
        "https://broken.example": { deviceName: "no server url" },
        "https://undecryptable.example": {
          serverUrl: "https://undecryptable.example",
          tokenEncrypted: Buffer.from("garbage-not-encrypted", "utf-8").toString("base64"),
        },
      },
    });
    const store = loadConfigStore(mixed, safeStorage);
    expect(Object.keys(store.profiles)).toEqual(["https://cloud.example.com"]);
    expect(getActiveConfig(store)).toEqual(CLOUD);

    expect(loadConfigStore("not json {", safeStorage)).toEqual(emptyConfigStore());
    expect(loadConfigStore(JSON.stringify({ version: 2, profiles: [] }), safeStorage).profiles).toEqual({});
    expect(loadConfigStore(JSON.stringify({ token: "no server url" }), safeStorage).profiles).toEqual({});
  });

  it("serializeConfig still writes the legacy single-object shape", () => {
    const stored = JSON.parse(serializeConfig(CLOUD, fakeSafeStorage())) as Record<string, unknown>;
    expect(stored.profiles).toBeUndefined();
    expect(stored.version).toBeUndefined();
    expect(stored.serverUrl).toBe(CLOUD.serverUrl);
    expect(stored.serverPublicKey).toBe(CLOUD.serverPublicKey);
    expect(stored.serverFingerprint).toBe(CLOUD.serverFingerprint);
  });

  it("persists per-profile local desktop preferences with secure defaults", () => {
    const safeStorage = fakeSafeStorage();
    const store = upsertServerProfile(emptyConfigStore(), CLOUD);
    expect(getDesktopPreferences(store, CLOUD.serverUrl)).toEqual({
      allowScreen: false,
      allowInput: false,
      gameGuardEnabled: true,
      confirmExecLocally: false,
    });
    expect(defaultDesktopPreferences()).toEqual(getDesktopPreferences(store, CLOUD.serverUrl));

    const updated = upsertDesktopPreferences(store, CLOUD.serverUrl, {
      allowScreen: true,
      allowInput: true,
      confirmExecLocally: true,
    });
    // Input store untouched; other profiles keep their defaults.
    expect(getDesktopPreferences(store, CLOUD.serverUrl).allowScreen).toBe(false);
    expect(getDesktopPreferences(updated, LOCAL.serverUrl)).toEqual({
      allowScreen: false,
      allowInput: false,
      gameGuardEnabled: true,
      confirmExecLocally: false,
    });
    expect(getDesktopPreferences(updated, "https://cloud.example.com/")).toMatchObject({
      allowScreen: true,
      allowInput: true,
      gameGuardEnabled: true,
      confirmExecLocally: true,
    });

    const loaded = loadConfigStore(serializeConfigStore(updated, safeStorage), safeStorage);
    expect(getDesktopPreferences(loaded, CLOUD.serverUrl)).toMatchObject({
      allowScreen: true,
      allowInput: true,
      confirmExecLocally: true,
    });
  });
});
