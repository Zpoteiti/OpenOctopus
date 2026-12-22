/**
 * Selective Chrome/Chromium cookie import — 100% synthetic fixtures inside
 * `os.tmpdir()`. NEVER touches the developer's real browser databases or
 * OS keyring; all secrets/keys below are synthetic test values.
 */

import { spawnSync } from "node:child_process";
import { createCipheriv, createHash, pbkdf2Sync } from "node:crypto";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  statSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  clearPartitionCookies,
  createDefaultSecretResolver,
  decryptChromiumCookieValue,
  discoverChromiumProfiles,
  importProfileCookies,
  loadImportedCookieMeta,
  mapChromiumCookieToElectronDetails,
  matchesSelectedDomains,
  parseGdbusByteArrays,
  resolveLinuxChromeSecret,
  resolveMacChromeSecret,
  resolveWindowsMasterKey,
  saveImportedCookieMeta,
  stripHostKeyHashPrefix,
  type ChromiumBrowserRoot,
  type ElectronCookieDetails,
  type ElectronCookiesLike,
  type KeyringRunner,
  type RawChromiumCookieRow,
} from "../src/main/cobrowser/cookie-import";

const CHROME_EPOCH_OFFSET_SECONDS = 11644473600n;

function chromeExpiresUnix(seconds: number): bigint {
  return (BigInt(seconds) + CHROME_EPOCH_OFFSET_SECONDS) * 1_000_000n;
}

function withHostHash(plain: string, hostKey: string): Buffer {
  const digest = createHash("sha256").update(hostKey, "utf8").digest();
  return Buffer.concat([digest, Buffer.from(plain, "utf8")]);
}

function encryptCbc(
  key: Buffer,
  plain: string,
  hostKey: string,
  prefix: "v10" | "v11",
  hostHash = true,
): Buffer {
  const payload = hostHash
    ? withHostHash(plain, hostKey)
    : Buffer.from(plain, "utf8");
  const cipher = createCipheriv("aes-128-cbc", key, Buffer.alloc(16, 0x20));
  const ciphertext = Buffer.concat([cipher.update(payload), cipher.final()]);
  return Buffer.concat([Buffer.from(prefix, "ascii"), ciphertext]);
}

function encryptLinuxV10(plain: string, hostKey: string): Buffer {
  const key = pbkdf2Sync("peanuts", "saltysalt", 1, 16, "sha1");
  return encryptCbc(key, plain, hostKey, "v10");
}

function encryptLinuxV11(secret: string, plain: string, hostKey: string): Buffer {
  const key = pbkdf2Sync(secret, "saltysalt", 1, 16, "sha1");
  return encryptCbc(key, plain, hostKey, "v11");
}

function encryptMacV10(secret: string, plain: string, hostKey: string): Buffer {
  const key = pbkdf2Sync(secret, "saltysalt", 1003, 16, "sha1");
  return encryptCbc(key, plain, hostKey, "v10");
}

function encryptWindowsV10(
  masterKey: Buffer,
  plain: string,
  hostKey: string,
  nonce: Buffer = Buffer.alloc(12, 0x11),
): Buffer {
  const cipher = createCipheriv("aes-256-gcm", masterKey, nonce);
  const ciphertext = Buffer.concat([
    cipher.update(withHostHash(plain, hostKey)),
    cipher.final(),
  ]);
  const tag = cipher.getAuthTag();
  return Buffer.concat([
    Buffer.from("v10", "ascii"),
    nonce,
    ciphertext,
    tag,
  ]);
}

function makeBrowserRoot(rootDir: string): ChromiumBrowserRoot {
  return {
    browserId: "chrome",
    browserName: "Google Chrome",
    rootDir,
    secretApp: "chrome",
    keychainService: "Chrome Safe Storage",
  };
}

interface FixtureCookieInput {
  host_key: string;
  name: string;
  value?: string;
  encrypted_value?: Uint8Array | Buffer | null;
  path?: string;
  expires_utc?: number | bigint;
  is_secure?: number;
  is_httponly?: number;
  has_expires?: number;
  samesite?: number;
}

function createProfileFixture(options: {
  rootDir: string;
  profileDir?: string;
  profileName?: string;
  cookies: FixtureCookieInput[];
  legacyCookiesPath?: boolean;
  localStateExtra?: Record<string, unknown>;
}): { profileDir: string; cookiesPath: string } {
  const profileDirName = options.profileDir ?? "Default";
  const profileDir = join(options.rootDir, profileDirName);
  const cookiesDir = options.legacyCookiesPath
    ? profileDir
    : join(profileDir, "Network");
  mkdirSync(cookiesDir, { recursive: true });
  const localStatePath = join(options.rootDir, "Local State");
  let existingState: Record<string, unknown> = {};
  try {
    const parsed = JSON.parse(readFileSync(localStatePath, "utf-8")) as Record<
      string,
      unknown
    >;
    if (parsed && typeof parsed === "object") existingState = parsed;
  } catch {
    existingState = {};
  }
  const existingProfile = (existingState.profile ?? {}) as Record<string, unknown>;
  const existingInfoCache = (existingProfile.info_cache ?? {}) as Record<
    string,
    unknown
  >;
  writeFileSync(
    localStatePath,
    JSON.stringify({
      ...existingState,
      profile: {
        ...existingProfile,
        info_cache: {
          ...existingInfoCache,
          [profileDirName]: { name: options.profileName ?? "Person 1" },
        },
      },
      ...(options.localStateExtra ?? {}),
    }),
  );
  const cookiesPath = join(cookiesDir, "Cookies");
  const db = new DatabaseSync(cookiesPath);
  db.exec(
    `CREATE TABLE cookies (
      host_key TEXT,
      name TEXT,
      value TEXT,
      encrypted_value BLOB,
      path TEXT,
      expires_utc INTEGER,
      is_secure INTEGER,
      is_httponly INTEGER,
      has_expires INTEGER,
      samesite INTEGER
    )`,
  );
  const insert = db.prepare(
    `INSERT INTO cookies (host_key, name, value, encrypted_value, path, expires_utc, is_secure, is_httponly, has_expires, samesite)
     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
  );
  for (const cookie of options.cookies) {
    insert.run(
      cookie.host_key,
      cookie.name,
      cookie.value ?? "",
      cookie.encrypted_value ?? null,
      cookie.path ?? "/",
      cookie.expires_utc ?? 0,
      cookie.is_secure ?? 0,
      cookie.is_httponly ?? 0,
      cookie.has_expires ?? 0,
      cookie.samesite ?? -1,
    );
  }
  db.close();
  return { profileDir, cookiesPath };
}

interface FakeCookies extends ElectronCookiesLike {
  store: Map<string, ElectronCookieDetails>;
  flushCount: number;
  setCalls: ElectronCookieDetails[];
}

function makeFakeCookies(): FakeCookies {
  const store = new Map<string, ElectronCookieDetails>();
  const setCalls: ElectronCookieDetails[] = [];
  const hostOf = (cookie: ElectronCookieDetails): string =>
    cookie.domain
      ? cookie.domain.replace(/^\.+/, "").toLowerCase()
      : new URL(cookie.url).hostname.toLowerCase();
  const keyOf = (host: string, name: string): string => `${host}|${name}`;
  const fake: FakeCookies = {
    store,
    flushCount: 0,
    setCalls,
    async set(details) {
      setCalls.push({ ...details });
      store.set(keyOf(hostOf(details), details.name), { ...details });
    },
    async get() {
      return [...store.values()].map((details) => ({
        name: details.name,
        domain: hostOf(details),
        path: details.path ?? "/",
        secure: details.secure ?? false,
      }));
    },
    async remove(url, name) {
      const host = new URL(url).hostname.toLowerCase();
      for (const [key, details] of [...store.entries()]) {
        if (details.name === name && hostOf(details) === host) {
          store.delete(key);
        }
      }
    },
    async flushStore() {
      fake.flushCount += 1;
    },
  };
  return fake;
}

let tempDir: string;

beforeEach(() => {
  tempDir = mkdtempSync(join(tmpdir(), "ovo-cookie-import-test-"));
});

afterEach(() => {
  rmSync(tempDir, { recursive: true, force: true });
});

describe("stripHostKeyHashPrefix", () => {
  it("strips the Chrome 130+ SHA-256(host_key) prefix", () => {
    const hostKey = ".example.com";
    const plaintext = withHostHash("cookie-value", hostKey);
    expect(stripHostKeyHashPrefix(plaintext, hostKey)).toBe("cookie-value");
  });

  it("leaves plaintext without the host hash prefix untouched", () => {
    expect(
      stripHostKeyHashPrefix(Buffer.from("plain-value", "utf8"), "example.com"),
    ).toBe("plain-value");
  });

  it("does not strip a digest for a different host", () => {
    const plaintext = withHostHash("cookie-value", "other.com");
    const decoded = stripHostKeyHashPrefix(plaintext, "example.com");
    expect(decoded).not.toBe("cookie-value");
    expect(decoded.endsWith("cookie-value")).toBe(true);
  });
});

describe("decryptChromiumCookieValue", () => {
  const hostKey = ".example.com";

  it("returns plaintext non-empty values directly", () => {
    const result = decryptChromiumCookieValue({
      encryptedValue: null,
      plainValue: "plain-cookie",
      hostKey,
      platform: "linux",
      keyMaterial: null,
    });
    expect(result).toEqual({ ok: true, value: "plain-cookie" });
  });

  it("decrypts Linux v10 (peanuts) AES-128-CBC with host hash prefix", () => {
    const encryptedValue = encryptLinuxV10("linux-v10-secret", hostKey);
    const result = decryptChromiumCookieValue({
      encryptedValue,
      plainValue: "",
      hostKey,
      platform: "linux",
      keyMaterial: null,
    });
    expect(result).toEqual({ ok: true, value: "linux-v10-secret" });
  });

  it("decrypts Linux v11 with the resolved keyring secret", () => {
    const encryptedValue = encryptLinuxV11("linux-keyring-secret", "linux-v11-secret", hostKey);
    const result = decryptChromiumCookieValue({
      encryptedValue,
      plainValue: "",
      hostKey,
      platform: "linux",
      keyMaterial: "linux-keyring-secret",
    });
    expect(result).toEqual({ ok: true, value: "linux-v11-secret" });
  });

  it("fails Linux v11 without key material", () => {
    const encryptedValue = encryptLinuxV11("linux-keyring-secret", "linux-v11-secret", hostKey);
    const result = decryptChromiumCookieValue({
      encryptedValue,
      plainValue: "",
      hostKey,
      platform: "linux",
      keyMaterial: null,
    });
    expect(result.ok).toBe(false);
  });

  it("decrypts macOS v10 with 1003 PBKDF2 iterations", () => {
    const encryptedValue = encryptMacV10("mac-keyring-secret", "mac-v10-secret", hostKey);
    const result = decryptChromiumCookieValue({
      encryptedValue,
      plainValue: "",
      hostKey,
      platform: "darwin",
      keyMaterial: "mac-keyring-secret",
    });
    expect(result).toEqual({ ok: true, value: "mac-v10-secret" });
  });

  it("decrypts Windows v10 AES-256-GCM with the master key buffer", () => {
    const masterKey = Buffer.alloc(32, 0x42);
    const encryptedValue = encryptWindowsV10(masterKey, "win-v10-secret", hostKey);
    const result = decryptChromiumCookieValue({
      encryptedValue,
      plainValue: "",
      hostKey,
      platform: "win32",
      keyMaterial: masterKey,
    });
    expect(result).toEqual({ ok: true, value: "win-v10-secret" });
  });

  it("detects v20 App-Bound Encryption on any OS and never silently decrypts", () => {
    const encryptedValue = Buffer.concat([
      Buffer.from("v20", "ascii"),
      Buffer.from("opaque-app-bound-blob"),
    ]);
    for (const platform of ["win32", "linux", "darwin"] as const) {
      const result = decryptChromiumCookieValue({
        encryptedValue,
        plainValue: "",
        hostKey,
        platform,
        keyMaterial: Buffer.alloc(32, 1),
      });
      expect(result).toEqual({
        ok: false,
        skippedV20: true,
        error: "app_bound_encryption_v20",
      });
    }
  });
});

describe("discoverChromiumProfiles", () => {
  it("reads Local State, counts normalized domains + encryption stats, and leaks no values", () => {
    const rootDir = join(tempDir, "chrome-root");
    createProfileFixture({
      rootDir,
      profileName: "Work Profile",
      cookies: [
        {
          host_key: ".example.com",
          name: "session",
          value: "SECRET_COOKIE_VALUE_123",
          path: "/",
          samesite: 1,
        },
        {
          host_key: "sub.example.com",
          name: "plain",
          value: "SECRET_COOKIE_VALUE_456",
        },
        {
          host_key: "other.org",
          name: "v10",
          encrypted_value: encryptLinuxV10("hidden", "other.org"),
        },
        {
          host_key: "other.org",
          name: "v11",
          encrypted_value: encryptLinuxV11("secret", "hidden", "other.org"),
        },
        {
          host_key: "v20.example",
          name: "v20",
          encrypted_value: Buffer.concat([Buffer.from("v20"), Buffer.from([1, 2, 3])]),
        },
      ],
    });

    const profiles = discoverChromiumProfiles({
      platform: "linux",
      browserRoots: [makeBrowserRoot(rootDir)],
    });

    expect(profiles).toHaveLength(1);
    const profile = profiles[0]!;
    expect(profile.id).toBe("chrome:Default");
    expect(profile.browserId).toBe("chrome");
    expect(profile.browserName).toBe("Google Chrome");
    expect(profile.profileDir).toBe(join(rootDir, "Default"));
    expect(profile.profileName).toBe("Work Profile");
    expect(profile.cookieCount).toBe(5);
    expect(profile.domains).toEqual([
      { domain: "other.org", count: 2 },
      { domain: "example.com", count: 1 },
      { domain: "sub.example.com", count: 1 },
      { domain: "v20.example", count: 1 },
    ]);
    expect(profile.encryption).toEqual({ plain: 2, v10: 1, v11: 1, v20: 1 });
    expect(profile.importable).toBe(true);
    expect(profile.warning).toBeUndefined();

    const serialized = JSON.stringify(profiles);
    expect(serialized).not.toContain("SECRET_COOKIE_VALUE_123");
    expect(serialized).not.toContain("SECRET_COOKIE_VALUE_456");
    expect(serialized).not.toContain("session");
    expect(serialized).not.toContain("hidden");
  });

  it("sets an honest Windows v20 App-Bound Encryption warning", () => {
    const rootDir = join(tempDir, "edge-root");
    createProfileFixture({
      rootDir,
      cookies: [
        {
          host_key: ".example.com",
          name: "a",
          encrypted_value: Buffer.concat([Buffer.from("v20"), Buffer.from([1])]),
        },
        {
          host_key: ".example.com",
          name: "b",
          encrypted_value: Buffer.concat([Buffer.from("v20"), Buffer.from([2])]),
        },
      ],
    });

    const profiles = discoverChromiumProfiles({
      platform: "win32",
      browserRoots: [makeBrowserRoot(rootDir)],
    });
    expect(profiles).toHaveLength(1);
    const profile = profiles[0]!;
    expect(profile.encryption.v20).toBe(2);
    expect(profile.importable).toBe(false);
    expect(profile.warning).toContain("v20");
    expect(profile.warning?.toLowerCase()).toContain("app-bound");
  });

  it("supports the legacy <profile>/Cookies layout and multiple profile dirs", () => {
    const rootDir = join(tempDir, "legacy-root");
    createProfileFixture({
      rootDir,
      profileDir: "Default",
      profileName: "Default Person",
      legacyCookiesPath: true,
      cookies: [{ host_key: "example.com", name: "a", value: "1" }],
    });
    createProfileFixture({
      rootDir,
      profileDir: "Profile 1",
      profileName: "Profile One",
      cookies: [{ host_key: "example.org", name: "b", value: "2" }],
    });

    const profiles = discoverChromiumProfiles({
      platform: "linux",
      browserRoots: [makeBrowserRoot(rootDir)],
    });
    expect(profiles.map((p) => p.id)).toEqual(["chrome:Default", "chrome:Profile 1"]);
    expect(profiles.map((p) => p.profileName)).toEqual([
      "Default Person",
      "Profile One",
    ]);
  });

  it("uses the python3 sqlite fallback when node:sqlite is unavailable", () => {
    const pythonAvailable =
      spawnSync("python3", ["-c", "import sqlite3"], { encoding: "utf-8" }).status === 0;
    if (!pythonAvailable) return;

    const rootDir = join(tempDir, "python-root");
    createProfileFixture({
      rootDir,
      cookies: [
        {
          host_key: ".example.com",
          name: "py",
          value: "fallback-value",
          expires_utc: chromeExpiresUnix(2_000_000_000),
          has_expires: 1,
          samesite: 1,
        },
      ],
    });

    const profiles = discoverChromiumProfiles({
      platform: "linux",
      browserRoots: [makeBrowserRoot(rootDir)],
      sqliteLoader: () => null,
    });
    expect(profiles).toHaveLength(1);
    expect(profiles[0]!.cookieCount).toBe(1);
    expect(profiles[0]!.encryption.plain).toBe(1);
    expect(JSON.stringify(profiles)).not.toContain("fallback-value");
  });
});

describe("OS keyring resolvers", () => {
  it("Linux: tries secret-tool, then single-connection Python D-Bus, then kwallet-query", () => {
    const secretToolCalls: Array<{ command: string; args: string[] }> = [];
    const secretToolRunner: KeyringRunner = (command, args) => {
      secretToolCalls.push({ command, args });
      if (command === "secret-tool" && args.join(" ") === "lookup application chrome") {
        return { ok: true, stdout: "secret-tool-password\n" };
      }
      return { ok: false, stdout: "" };
    };
    expect(resolveLinuxChromeSecret("chrome", secretToolRunner)).toBe(
      "secret-tool-password",
    );
    expect(secretToolCalls[0]).toEqual({
      command: "secret-tool",
      args: ["lookup", "application", "chrome"],
    });

    const dbusCalls: Array<{ command: string; args: string[] }> = [];
    const pythonDbusRunner: KeyringRunner = (command, args) => {
      dbusCalls.push({ command, args });
      if (command === "/usr/bin/python3" && args[0] === "-c" && args[2] === "chrome") {
        return { ok: true, stdout: "dbus-secret" };
      }
      return { ok: false, stdout: "" };
    };
    expect(resolveLinuxChromeSecret("chrome", pythonDbusRunner)).toBe("dbus-secret");
    expect(dbusCalls[0]?.command).toBe("secret-tool");
    expect(dbusCalls[1]?.command).toBe("/usr/bin/python3");
    expect(dbusCalls[1]?.args[2]).toBe("chrome");

    const fallbackCalls: string[] = [];
    const pythonFallbackRunner: KeyringRunner = (command, args) => {
      fallbackCalls.push(command);
      if (command === "python3" && args[0] === "-c" && args[2] === "chrome") {
        return { ok: true, stdout: "path-python-secret\n" };
      }
      return { ok: false, stdout: "" };
    };
    expect(resolveLinuxChromeSecret("chrome", pythonFallbackRunner)).toBe(
      "path-python-secret",
    );
    expect(fallbackCalls).toEqual(["secret-tool", "/usr/bin/python3", "python3"]);

    const kwalletRunner: KeyringRunner = (command, args) => {
      if (command === "kwallet-query") {
        expect(args).toEqual([
          "-r",
          "Chrome Safe Storage",
          "-f",
          "Chrome",
          "kdewallet",
        ]);
        return { ok: true, stdout: "kwallet-password\n" };
      }
      return { ok: false, stdout: "" };
    };
    expect(resolveLinuxChromeSecret("chrome", kwalletRunner)).toBe(
      "kwallet-password",
    );
  });

  it("Linux: returns null when every keyring backend is unavailable or locked", () => {
    const runner: KeyringRunner = () => ({ ok: false, stdout: "" });
    expect(resolveLinuxChromeSecret("chrome", runner)).toBeNull();
  });

  it("parses gdbus byte arrays safely (hex arrays and byte-string literals)", () => {
    const buffers = parseGdbusByteArrays(
      "(@ay [], @ay [0x61, 0x62], b'cd')",
    );
    expect(buffers.map((buf) => buf.toString("utf8"))).toContain("ab");
    expect(buffers.map((buf) => buf.toString("utf8"))).toContain("cd");
  });

  it("macOS: calls security find-generic-password with argv (no shell)", () => {
    const calls: Array<{ command: string; args: string[] }> = [];
    const runner: KeyringRunner = (command, args) => {
      calls.push({ command, args });
      return { ok: true, stdout: "mac-password\n" };
    };
    expect(resolveMacChromeSecret("Chrome Safe Storage", runner)).toBe(
      "mac-password",
    );
    expect(calls).toEqual([
      {
        command: "security",
        args: ["find-generic-password", "-w", "-s", "Chrome Safe Storage"],
      },
    ]);
  });

  it("Windows: unprotects the DPAPI Local State key via env var, never argv", () => {
    const rootDir = join(tempDir, "win-root");
    mkdirSync(rootDir, { recursive: true });
    const dpapiBlob = Buffer.from("synthetic-dpapi-blob-bytes");
    const encryptedKey = Buffer.concat([
      Buffer.from("DPAPI", "ascii"),
      dpapiBlob,
    ]).toString("base64");
    writeFileSync(
      join(rootDir, "Local State"),
      JSON.stringify({ os_crypt: { encrypted_key: encryptedKey } }),
    );

    const masterKey = Buffer.alloc(32, 0x5a);
    let captured: {
      command: string;
      args: string[];
      env?: NodeJS.ProcessEnv;
    } | null = null;
    const runner: KeyringRunner = (command, args, options) => {
      captured = { command, args, env: options?.env };
      return { ok: true, stdout: masterKey.toString("base64") };
    };

    const resolved = resolveWindowsMasterKey(rootDir, runner);
    expect(resolved?.equals(masterKey)).toBe(true);
    expect(captured).not.toBeNull();
    const info = captured as unknown as {
      command: string;
      args: string[];
      env?: NodeJS.ProcessEnv;
    };
    expect(info.command).toBe("powershell.exe");
    expect(info.args.join(" ")).not.toContain(dpapiBlob.toString("base64"));
    expect(info.args.join(" ")).not.toContain(encryptedKey);
    expect(info.env?.OVO_DPAPI_BLOB).toBe(dpapiBlob.toString("base64"));
  });

  it("createDefaultSecretResolver dispatches by platform", () => {
    const resolver = createDefaultSecretResolver({
      platform: "linux",
      runner: (command, args) => {
        if (command === "secret-tool" && args[2] === "chrome") {
          return { ok: true, stdout: "pw\n" };
        }
        return { ok: false, stdout: "" };
      },
    });
    const secret = resolver({
      platform: "linux",
      browser: makeBrowserRoot("/unused"),
      rootDir: "/unused",
      profileDir: "/unused/Default",
    });
    expect(secret).toBe("pw");
  });
});

describe("mapChromiumCookieToElectronDetails", () => {
  function row(overrides: Partial<RawChromiumCookieRow> = {}): RawChromiumCookieRow {
    return {
      host_key: "example.com",
      name: "sid",
      value: "",
      encrypted_value: null,
      path: "/app",
      expires_utc: 0,
      is_secure: 1,
      is_httponly: 1,
      has_expires: 0,
      samesite: -1,
      ...overrides,
    };
  }

  it("converts Chrome 1601 microseconds to Unix seconds and keeps persistent expiry", () => {
    const details = mapChromiumCookieToElectronDetails(
      row({
        has_expires: 1,
        expires_utc: chromeExpiresUnix(2_000_000_000),
      }),
      "value",
      1_900_000_000,
    );
    expect(details).not.toBeNull();
    expect(details!.expirationDate).toBe(2_000_000_000);
  });

  it("omits expirationDate for session cookies and skips expired cookies", () => {
    const session = mapChromiumCookieToElectronDetails(
      row({ has_expires: 0, expires_utc: 0 }),
      "value",
      1_900_000_000,
    );
    expect(session).not.toBeNull();
    expect("expirationDate" in session!).toBe(false);

    const expired = mapChromiumCookieToElectronDetails(
      row({
        has_expires: 1,
        expires_utc: chromeExpiresUnix(1_800_000_000),
      }),
      "value",
      1_900_000_000,
    );
    expect(expired).toBeNull();
  });

  it("maps sameSite values and host-only vs .domain cookies", () => {
    const mapping: Array<[number, string]> = [
      [-1, "unspecified"],
      [0, "no_restriction"],
      [1, "lax"],
      [2, "strict"],
    ];
    for (const [raw, expected] of mapping) {
      const details = mapChromiumCookieToElectronDetails(
        row({ samesite: raw }),
        "v",
        1_900_000_000,
      );
      expect(details!.sameSite).toBe(expected);
    }

    const hostOnly = mapChromiumCookieToElectronDetails(row(), "v", 1_900_000_000)!;
    expect("domain" in hostOnly).toBe(false);
    expect(hostOnly.url).toBe("https://example.com/app");
    expect(hostOnly.secure).toBe(true);
    expect(hostOnly.httpOnly).toBe(true);

    const subdomain = mapChromiumCookieToElectronDetails(
      row({ host_key: ".example.com", is_secure: 0, path: "/" }),
      "v",
      1_900_000_000,
    )!;
    expect(subdomain.domain).toBe(".example.com");
    expect(subdomain.url).toBe("http://example.com/");
  });
});

describe("matchesSelectedDomains", () => {
  it("matches exact and subdomain cookies, normalized case + leading dot", () => {
    expect(matchesSelectedDomains(".Example.COM", ["example.com"])).toBe(true);
    expect(matchesSelectedDomains("api.example.com", ["example.com"])).toBe(true);
    expect(matchesSelectedDomains("example.com", [".EXAMPLE.com"])).toBe(true);
    expect(matchesSelectedDomains("notexample.com", ["example.com"])).toBe(false);
    expect(matchesSelectedDomains("example.com.evil.com", ["example.com"])).toBe(false);
    expect(matchesSelectedDomains("example.com", [])).toBe(false);
  });
});

describe("importProfileCookies", () => {
  it("refuses without explicit consent", async () => {
    const rootDir = join(tempDir, "consent-root");
    createProfileFixture({
      rootDir,
      cookies: [{ host_key: "example.com", name: "sid", value: "secret" }],
    });
    const cookies = makeFakeCookies();
    const metadataPath = join(tempDir, "imports.json");

    const result = await importProfileCookies({
      profileId: "chrome:Default",
      domains: ["example.com"],
      consent: false,
      cookies,
      metadataPath,
      discoverOptions: {
        platform: "linux",
        browserRoots: [makeBrowserRoot(rootDir)],
      },
    });
    expect(result.ok).toBe(false);
    expect(result.error).toBe("explicit_consent_required");
    expect(result.imported).toBe(0);
    expect(cookies.store.size).toBe(0);
    expect(cookies.flushCount).toBe(0);
    expect(existsSync(metadataPath)).toBe(false);
  });

  it("refuses when no domains are selected", async () => {
    const rootDir = join(tempDir, "domains-root");
    createProfileFixture({
      rootDir,
      cookies: [{ host_key: "example.com", name: "sid", value: "secret" }],
    });
    const cookies = makeFakeCookies();
    const result = await importProfileCookies({
      profileId: "chrome:Default",
      domains: [],
      consent: true,
      cookies,
      metadataPath: join(tempDir, "imports.json"),
      discoverOptions: {
        platform: "linux",
        browserRoots: [makeBrowserRoot(rootDir)],
      },
    });
    expect(result.ok).toBe(false);
    expect(result.error).toBe("no_domains_selected");
    expect(cookies.store.size).toBe(0);
  });

  it("imports only selected domains, flushes, and writes value-free 0600 metadata", async () => {
    const rootDir = join(tempDir, "filter-root");
    createProfileFixture({
      rootDir,
      cookies: [
        {
          host_key: ".example.com",
          name: "session",
          value: "SECRET_IMPORTED_VALUE",
          is_secure: 1,
          samesite: 1,
        },
        {
          host_key: "sub.example.com",
          name: "sub",
          value: "SECRET_SUB_VALUE",
        },
        {
          host_key: ".other.com",
          name: "other",
          value: "SECRET_OTHER_VALUE",
        },
        {
          host_key: ".expired.com",
          name: "old",
          value: "SECRET_EXPIRED_VALUE",
          expires_utc: chromeExpiresUnix(1_000_000),
          has_expires: 1,
        },
      ],
    });
    const cookies = makeFakeCookies();
    const metadataPath = join(tempDir, "imports.json");

    const result = await importProfileCookies({
      profileId: "chrome:Default",
      domains: ["example.com", "expired.com"],
      consent: true,
      cookies,
      metadataPath,
      nowUnixSeconds: 1_900_000_000,
      discoverOptions: {
        platform: "linux",
        browserRoots: [makeBrowserRoot(rootDir)],
      },
    });

    expect(result.ok).toBe(true);
    expect(result.imported).toBe(2);
    expect(result.skippedExpired).toBe(1);
    expect(result.skippedV20).toBe(0);
    expect(result.failed).toBe(0);
    expect(result.skipped).toBe(1);
    expect(result.importedDomains).toEqual(["example.com", "sub.example.com"]);
    expect(cookies.flushCount).toBe(1);
    expect(cookies.setCalls.map((call) => call.name).sort()).toEqual(["session", "sub"]);
    expect(cookies.setCalls.find((call) => call.name === "session")?.domain).toBe(
      ".example.com",
    );
    expect(cookies.setCalls.find((call) => call.name === "sub")?.domain).toBeUndefined();

    expect(statSync(metadataPath).mode & 0o777).toBe(0o600);
    const rawMeta = readFileSync(metadataPath, "utf-8");
    expect(rawMeta).not.toContain("SECRET_IMPORTED_VALUE");
    expect(rawMeta).not.toContain("SECRET_SUB_VALUE");
    expect(rawMeta).not.toContain("SECRET_OTHER_VALUE");
    const meta = loadImportedCookieMeta(metadataPath);
    expect(meta.domains).toEqual(["example.com", "sub.example.com"]);
    expect(meta.count).toBe(2);
    expect(meta.importedAt.length).toBeGreaterThan(0);
  });

  it("resolves key material once and decrypts Linux v11 cookies", async () => {
    const rootDir = join(tempDir, "linux-v11-root");
    createProfileFixture({
      rootDir,
      cookies: [
        {
          host_key: ".example.com",
          name: "a",
          encrypted_value: encryptLinuxV11(
            "linux-keyring-secret",
            "first-decrypted",
            ".example.com",
          ),
        },
        {
          host_key: ".example.com",
          name: "b",
          encrypted_value: encryptLinuxV11(
            "linux-keyring-secret",
            "second-decrypted",
            ".example.com",
          ),
        },
      ],
    });
    const cookies = makeFakeCookies();
    const secretResolver = vi.fn(() => "linux-keyring-secret");
    const result = await importProfileCookies({
      profileId: "chrome:Default",
      domains: ["example.com"],
      consent: true,
      cookies,
      metadataPath: join(tempDir, "imports.json"),
      secretResolver,
      discoverOptions: {
        platform: "linux",
        browserRoots: [makeBrowserRoot(rootDir)],
      },
    });
    expect(result.ok).toBe(true);
    expect(result.imported).toBe(2);
    expect(secretResolver).toHaveBeenCalledTimes(1);
    const values = cookies.setCalls.map((call) => call.value).sort();
    expect(values).toEqual(["first-decrypted", "second-decrypted"]);
  });

  it("returns a clear Linux keyring error when the keyring is unavailable/locked", async () => {
    const rootDir = join(tempDir, "linux-locked-root");
    createProfileFixture({
      rootDir,
      cookies: [
        {
          host_key: ".example.com",
          name: "a",
          encrypted_value: encryptLinuxV11("secret", "hidden", ".example.com"),
        },
      ],
    });
    const cookies = makeFakeCookies();
    const result = await importProfileCookies({
      profileId: "chrome:Default",
      domains: ["example.com"],
      consent: true,
      cookies,
      metadataPath: join(tempDir, "imports.json"),
      secretResolver: () => null,
      discoverOptions: {
        platform: "linux",
        browserRoots: [makeBrowserRoot(rootDir)],
      },
    });
    expect(result.ok).toBe(false);
    expect(result.error).toBe("Linux keyring unavailable or locked");
    expect(cookies.store.size).toBe(0);
  });

  it("skips Windows v20 cookies honestly without calling the key resolver", async () => {
    const rootDir = join(tempDir, "win-v20-root");
    createProfileFixture({
      rootDir,
      cookies: [
        {
          host_key: ".example.com",
          name: "abe",
          encrypted_value: Buffer.concat([
            Buffer.from("v20", "ascii"),
            Buffer.from("opaque"),
          ]),
        },
      ],
    });
    const cookies = makeFakeCookies();
    const secretResolver = vi.fn(() => Buffer.alloc(32, 1));
    const result = await importProfileCookies({
      profileId: "chrome:Default",
      domains: ["example.com"],
      consent: true,
      cookies,
      metadataPath: join(tempDir, "imports.json"),
      secretResolver,
      discoverOptions: {
        platform: "win32",
        browserRoots: [makeBrowserRoot(rootDir)],
      },
    });
    expect(result.ok).toBe(true);
    expect(result.imported).toBe(0);
    expect(result.skippedV20).toBe(1);
    expect(result.skipped).toBe(1);
    expect(result.warning).toContain("v20");
    expect(secretResolver).not.toHaveBeenCalled();
  });

  it("imports Windows v10 cookies with the DPAPI master key from secretResolver", async () => {
    const rootDir = join(tempDir, "win-v10-root");
    const masterKey = Buffer.alloc(32, 0x33);
    createProfileFixture({
      rootDir,
      cookies: [
        {
          host_key: ".example.com",
          name: "win",
          encrypted_value: encryptWindowsV10(masterKey, "win-decrypted", ".example.com"),
        },
      ],
    });
    const cookies = makeFakeCookies();
    const result = await importProfileCookies({
      profileId: "chrome:Default",
      domains: ["example.com"],
      consent: true,
      cookies,
      metadataPath: join(tempDir, "imports.json"),
      secretResolver: () => masterKey,
      discoverOptions: {
        platform: "win32",
        browserRoots: [makeBrowserRoot(rootDir)],
      },
    });
    expect(result.ok).toBe(true);
    expect(result.imported).toBe(1);
    expect(cookies.setCalls[0]?.value).toBe("win-decrypted");
  });

  it("returns profile_not_found for an unknown profile id", async () => {
    const rootDir = join(tempDir, "missing-root");
    createProfileFixture({
      rootDir,
      cookies: [{ host_key: "example.com", name: "a", value: "1" }],
    });
    const result = await importProfileCookies({
      profileId: "chrome:DoesNotExist",
      domains: ["example.com"],
      consent: true,
      cookies: makeFakeCookies(),
      metadataPath: join(tempDir, "imports.json"),
      discoverOptions: {
        platform: "linux",
        browserRoots: [makeBrowserRoot(rootDir)],
      },
    });
    expect(result.ok).toBe(false);
    expect(result.error).toBe("profile_not_found");
  });
});

describe("metadata + clearPartitionCookies", () => {
  it("load/save metadata round-trips domains only with 0600 permissions", () => {
    const metadataPath = join(tempDir, "nested", "imports.json");
    saveImportedCookieMeta(metadataPath, {
      domains: [".Example.com", "other.org", "example.com"],
      importedAt: "2026-01-01T00:00:00.000Z",
      count: 3,
    });
    expect(statSync(metadataPath).mode & 0o777).toBe(0o600);
    expect(loadImportedCookieMeta(metadataPath)).toEqual({
      domains: ["example.com", "other.org"],
      importedAt: "2026-01-01T00:00:00.000Z",
      count: 3,
    });
    expect(loadImportedCookieMeta(join(tempDir, "missing.json"))).toEqual({
      domains: [],
      importedAt: "",
      count: 0,
    });
  });

  it("clears only imported domains for scope=imported and everything for scope=all", async () => {
    const rootDir = join(tempDir, "clear-root");
    createProfileFixture({
      rootDir,
      cookies: [
        { host_key: ".example.com", name: "imported", value: "1" },
        { host_key: ".other.com", name: "not-selected", value: "2" },
      ],
    });
    const cookies = makeFakeCookies();
    const metadataPath = join(tempDir, "imports.json");
    const imported = await importProfileCookies({
      profileId: "chrome:Default",
      domains: ["example.com"],
      consent: true,
      cookies,
      metadataPath,
      discoverOptions: {
        platform: "linux",
        browserRoots: [makeBrowserRoot(rootDir)],
      },
    });
    expect(imported.imported).toBe(1);

    // A manually created cookie outside the imported metadata domains.
    await cookies.set({
      url: "https://unrelated.dev/",
      name: "manual",
      value: "keep-me",
    });

    const clearedImported = await clearPartitionCookies({
      scope: "imported",
      cookies,
      metadataPath,
    });
    expect(clearedImported.ok).toBe(true);
    expect(clearedImported.removed).toBe(1);
    expect(loadImportedCookieMeta(metadataPath).domains).toEqual([]);
    expect([...cookies.store.values()].map((cookie) => cookie.name)).toEqual([
      "manual",
    ]);

    const clearedAll = await clearPartitionCookies({
      scope: "all",
      cookies,
      metadataPath,
    });
    expect(clearedAll.ok).toBe(true);
    expect(clearedAll.removed).toBe(1);
    expect(cookies.store.size).toBe(0);
    expect(loadImportedCookieMeta(metadataPath).domains).toEqual([]);
    expect(cookies.flushCount).toBeGreaterThanOrEqual(3);
  });
});
