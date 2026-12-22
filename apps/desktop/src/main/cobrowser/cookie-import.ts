/**
 * Optional, user-consented selective import of cookies from locally installed
 * Chrome / Chromium / Brave / Edge profiles into the desktop Co-Browser
 * partition.
 *
 * Design constraints (red lines):
 * - PURE Node (no Electron import) so every path is unit-testable with
 *   synthetic SQLite fixtures in `os.tmpdir()`.
 * - Cookie VALUES and keyring secrets are NEVER returned from discovery,
 *   persisted to metadata, logged, or embedded in error messages.
 * - Import refuses unless `consent === true` and at least one domain is
 *   selected.
 * - The user's real Cookies database is never opened in place: it is copied
 *   (with optional `-wal` / `-shm` siblings) into a private temp dir, opened
 *   read-only, and the temp dir is always removed in `finally`.
 */

import { execFileSync, spawnSync } from "node:child_process";
import { createDecipheriv, createHash, pbkdf2Sync } from "node:crypto";
import {
  chmodSync,
  copyFileSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  renameSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { createRequire } from "node:module";
import { homedir, tmpdir } from "node:os";
import { dirname, join } from "node:path";

import type {
  CookieImportClearResult,
  CookieImportDomainInfo,
  CookieImportEncryptionStats,
  CookieImportProfileInfo,
  CookieImportRunResult,
} from "../../shared/ipc-contract";

export type {
  CookieImportClearResult,
  CookieImportDomainInfo,
  CookieImportEncryptionStats,
  CookieImportProfileInfo,
  CookieImportRunResult,
};

// ---------------------------------------------------------------------------
// Public types
// ---------------------------------------------------------------------------

/** Non-secret bookkeeping for imported domains (NO cookie values). */
export interface ImportedCookieMeta {
  domains: string[];
  importedAt: string;
  count: number;
}

export interface ElectronCookieDetails {
  url: string;
  name: string;
  value: string;
  domain?: string;
  path?: string;
  secure?: boolean;
  httpOnly?: boolean;
  expirationDate?: number;
  sameSite?: "unspecified" | "no_restriction" | "lax" | "strict";
}

export interface ElectronCookieLike {
  name: string;
  domain?: string;
  path?: string;
  secure?: boolean;
}

export interface ElectronCookiesLike {
  set(details: ElectronCookieDetails): Promise<void>;
  get(filter: { domain?: string }): Promise<ElectronCookieLike[]>;
  remove(url: string, name: string): Promise<void>;
  flushStore(): Promise<void>;
}

export interface RawChromiumCookieRow {
  host_key: string;
  name: string;
  value: string;
  encrypted_value: Uint8Array | Buffer | null;
  path: string;
  expires_utc: number | bigint;
  is_secure: number;
  is_httponly: number;
  has_expires: number;
  samesite: number;
}

export interface ChromiumBrowserRoot {
  browserId: string;
  browserName: string;
  rootDir: string;
  /** Linux libsecret `application` attribute / KDE wallet folder hint. */
  secretApp?: string;
  /** macOS Keychain generic-password service / Linux wallet entry name. */
  keychainService?: string;
}

export interface DiscoverOptions {
  platform?: NodeJS.Platform;
  homeDir?: string;
  env?: NodeJS.ProcessEnv;
  /** Override the platform browser roots (tests). */
  browserRoots?: ChromiumBrowserRoot[];
  /** Override the SQLite loader (tests / python fallback verification). */
  sqliteLoader?: () => SqliteModuleLike | null;
  /** Override the keyring command runner (tests). */
  runner?: KeyringRunner;
}

export interface DecryptCookieValueInput {
  encryptedValue: Uint8Array | Buffer | null | undefined;
  plainValue?: string | null;
  hostKey: string;
  platform: NodeJS.Platform | string;
  /** Secret string (Linux v11 / macOS) or raw AES master key bytes (Windows). */
  keyMaterial?: Buffer | Uint8Array | string | null;
}

export type DecryptCookieValueResult =
  | { ok: true; value: string }
  | { ok: false; skippedV20?: boolean; error: string };

export interface KeyringRunnerOptions {
  input?: string;
  env?: NodeJS.ProcessEnv;
}

export interface KeyringRunnerResult {
  ok: boolean;
  stdout: string;
  error?: string;
}

export type KeyringRunner = (
  command: string,
  args: string[],
  options?: KeyringRunnerOptions,
) => KeyringRunnerResult;

export interface SecretResolverContext {
  platform: NodeJS.Platform | string;
  browser: ChromiumBrowserRoot;
  rootDir: string;
  profileDir: string;
  runner?: KeyringRunner;
}

export type SecretResolver = (
  context: SecretResolverContext,
) => string | Buffer | null | undefined;

export interface ImportProfileCookiesInput {
  profileId: string;
  domains: string[];
  consent: boolean;
  cookies: ElectronCookiesLike;
  metadataPath: string;
  discoverOptions?: DiscoverOptions;
  secretResolver?: SecretResolver;
  nowUnixSeconds?: number;
  runner?: KeyringRunner;
}

export interface ClearPartitionCookiesInput {
  scope: "imported" | "all";
  cookies: ElectronCookiesLike;
  metadataPath: string;
}

// ---------------------------------------------------------------------------
// Minimal node:sqlite surface (loaded dynamically so older runtimes / tests
// can fall back to python3).
// ---------------------------------------------------------------------------

interface SqliteStatementLike {
  all(...params: unknown[]): unknown[];
  setReadBigInts?(enabled: boolean): void;
}

interface SqliteDatabaseLike {
  prepare(sql: string): SqliteStatementLike;
  close(): void;
}

export interface SqliteModuleLike {
  DatabaseSync: new (
    path: string,
    options?: { readOnly?: boolean },
  ) => SqliteDatabaseLike;
}

function loadNodeSqlite(): SqliteModuleLike | null {
  try {
    const base =
      typeof __filename === "string" ? __filename : join(process.cwd(), "index.js");
    const requireFn = createRequire(base);
    const mod = requireFn("node:sqlite") as Partial<SqliteModuleLike> | null;
    if (mod && typeof mod.DatabaseSync === "function") {
      return mod as SqliteModuleLike;
    }
    return null;
  } catch {
    return null;
  }
}

// ---------------------------------------------------------------------------
// Paths & profile discovery
// ---------------------------------------------------------------------------

function defaultBrowserRoots(
  platform: NodeJS.Platform,
  home: string,
  env: NodeJS.ProcessEnv,
): ChromiumBrowserRoot[] {
  if (platform === "darwin") {
    return [
      {
        browserId: "chrome",
        browserName: "Google Chrome",
        rootDir: join(home, "Library", "Application Support", "Google", "Chrome"),
        secretApp: "chrome",
        keychainService: "Chrome Safe Storage",
      },
      {
        browserId: "chromium",
        browserName: "Chromium",
        rootDir: join(home, "Library", "Application Support", "Chromium"),
        secretApp: "chromium",
        keychainService: "Chromium Safe Storage",
      },
      {
        browserId: "brave",
        browserName: "Brave",
        rootDir: join(home, "Library", "Application Support", "BraveSoftware", "Brave-Browser"),
        secretApp: "brave",
        keychainService: "Brave Safe Storage",
      },
      {
        browserId: "microsoft-edge",
        browserName: "Microsoft Edge",
        rootDir: join(home, "Library", "Application Support", "Microsoft Edge"),
        secretApp: "microsoft-edge",
        keychainService: "Microsoft Edge Safe Storage",
      },
    ];
  }
  if (platform === "win32") {
    const localAppData = env.LOCALAPPDATA || join(home, "AppData", "Local");
    return [
      {
        browserId: "chrome",
        browserName: "Google Chrome",
        rootDir: join(localAppData, "Google", "Chrome", "User Data"),
        secretApp: "chrome",
        keychainService: "Chrome Safe Storage",
      },
      {
        browserId: "chromium",
        browserName: "Chromium",
        rootDir: join(localAppData, "Chromium", "User Data"),
        secretApp: "chromium",
        keychainService: "Chromium Safe Storage",
      },
      {
        browserId: "brave",
        browserName: "Brave",
        rootDir: join(localAppData, "BraveSoftware", "Brave-Browser", "User Data"),
        secretApp: "brave",
        keychainService: "Brave Safe Storage",
      },
      {
        browserId: "microsoft-edge",
        browserName: "Microsoft Edge",
        rootDir: join(localAppData, "Microsoft", "Edge", "User Data"),
        secretApp: "microsoft-edge",
        keychainService: "Microsoft Edge Safe Storage",
      },
    ];
  }
  return [
    {
      browserId: "chrome",
      browserName: "Google Chrome",
      rootDir: join(home, ".config", "google-chrome"),
      secretApp: "chrome",
      keychainService: "Chrome Safe Storage",
    },
    {
      browserId: "chromium",
      browserName: "Chromium",
      rootDir: join(home, ".config", "chromium"),
      secretApp: "chromium",
      keychainService: "Chromium Safe Storage",
    },
    {
      browserId: "brave",
      browserName: "Brave",
      rootDir: join(home, ".config", "BraveSoftware", "Brave-Browser"),
      secretApp: "brave",
      keychainService: "Brave Safe Storage",
    },
    {
      browserId: "microsoft-edge",
      browserName: "Microsoft Edge",
      rootDir: join(home, ".config", "microsoft-edge"),
      secretApp: "microsoft-edge",
      keychainService: "Microsoft Edge Safe Storage",
    },
  ];
}

function resolveRoots(options: DiscoverOptions): ChromiumBrowserRoot[] {
  if (options.browserRoots) return options.browserRoots;
  const platform = options.platform ?? process.platform;
  const home = options.homeDir ?? homedir();
  const env = options.env ?? process.env;
  return defaultBrowserRoots(platform, home, env);
}

interface LocalStateShape {
  profile?: {
    info_cache?: Record<string, { name?: string }>;
  };
  os_crypt?: {
    encrypted_key?: string;
  };
}

function readLocalState(rootDir: string): LocalStateShape | null {
  try {
    const raw = readFileSync(join(rootDir, "Local State"), "utf-8");
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== "object") return null;
    return parsed as LocalStateShape;
  } catch {
    return null;
  }
}

interface ProfileEntry {
  id: string;
  browser: ChromiumBrowserRoot;
  rootDir: string;
  profileDirName: string;
  profileDir: string;
  profileName: string;
  cookiesPath: string;
}

function locateCookieDatabase(profileDir: string): string | null {
  const networkCookies = join(profileDir, "Network", "Cookies");
  if (existsSync(networkCookies)) return networkCookies;
  const legacyCookies = join(profileDir, "Cookies");
  if (existsSync(legacyCookies)) return legacyCookies;
  return null;
}

function enumerateProfileEntries(options: DiscoverOptions): ProfileEntry[] {
  const roots = resolveRoots(options);
  const entries: ProfileEntry[] = [];
  for (const browser of roots) {
    const rootDir = browser.rootDir;
    if (!rootDir || !existsSync(rootDir)) continue;
    const localState = readLocalState(rootDir);
    const infoCache = localState?.profile?.info_cache ?? {};

    const profileDirNames = new Set<string>();
    for (const key of Object.keys(infoCache)) {
      if (key) profileDirNames.add(key);
    }
    try {
      for (const dirent of readdirSync(rootDir, { withFileTypes: true })) {
        if (
          dirent.isDirectory() &&
          (dirent.name === "Default" || /^Profile \d+$/.test(dirent.name))
        ) {
          profileDirNames.add(dirent.name);
        }
      }
    } catch {
      // Best effort: info_cache keys still work.
    }

    const sortedNames = [...profileDirNames].sort((a, b) => {
      if (a === "Default") return -1;
      if (b === "Default") return 1;
      return a.localeCompare(b);
    });

    for (const profileDirName of sortedNames) {
      const profileDir = join(rootDir, profileDirName);
      const cookiesPath = locateCookieDatabase(profileDir);
      if (!cookiesPath) continue;
      const cached = infoCache[profileDirName];
      const profileName =
        cached && typeof cached.name === "string" && cached.name.trim()
          ? cached.name.trim()
          : profileDirName;
      entries.push({
        id: `${browser.browserId}:${profileDirName}`,
        browser,
        rootDir,
        profileDirName,
        profileDir,
        profileName,
        cookiesPath,
      });
    }
  }
  return entries;
}

// ---------------------------------------------------------------------------
// Read-only temp copy + SQLite / python3 probing
// ---------------------------------------------------------------------------

function withTempCookieCopy<T>(cookiesPath: string, fn: (tmpDbPath: string) => T): T {
  const tmpDir = mkdtempSync(join(tmpdir(), "ovo-cookie-import-"));
  try {
    const tmpFile = join(tmpDir, "Cookies");
    copyFileSync(cookiesPath, tmpFile);
    for (const suffix of ["-wal", "-shm"]) {
      if (existsSync(cookiesPath + suffix)) {
        copyFileSync(cookiesPath + suffix, tmpFile + suffix);
      }
    }
    return fn(tmpFile);
  } finally {
    try {
      rmSync(tmpDir, { recursive: true, force: true });
    } catch {
      // Best effort cleanup.
    }
  }
}

function toUint8Array(value: unknown): Uint8Array | Buffer | null {
  if (value == null) return null;
  if (value instanceof Uint8Array) return value;
  if (value instanceof ArrayBuffer) return new Uint8Array(value);
  return null;
}

function normalizeRow(raw: Record<string, unknown>): RawChromiumCookieRow {
  const asNumber = (value: unknown, fallback: number): number => {
    if (typeof value === "number" && Number.isFinite(value)) return value;
    if (typeof value === "bigint") return Number(value);
    if (typeof value === "string" && value.trim() !== "") {
      const parsed = Number(value);
      if (Number.isFinite(parsed)) return parsed;
    }
    return fallback;
  };
  let expires: number | bigint = 0;
  const rawExpires = raw.expires_utc;
  if (typeof rawExpires === "bigint") expires = rawExpires;
  else if (typeof rawExpires === "number" && Number.isFinite(rawExpires)) expires = rawExpires;
  else if (typeof rawExpires === "string" && /^-?\d+$/.test(rawExpires.trim())) {
    expires = BigInt(rawExpires.trim());
  }
  return {
    host_key: typeof raw.host_key === "string" ? raw.host_key : "",
    name: typeof raw.name === "string" ? raw.name : "",
    value: typeof raw.value === "string" ? raw.value : "",
    encrypted_value: toUint8Array(raw.encrypted_value),
    path: typeof raw.path === "string" && raw.path ? raw.path : "/",
    expires_utc: expires,
    is_secure: asNumber(raw.is_secure, 0),
    is_httponly: asNumber(raw.is_httponly, 0),
    has_expires: asNumber(raw.has_expires, 0),
    samesite: asNumber(raw.samesite, -1),
  };
}

function readRowsWithSqlite(
  sqlite: SqliteModuleLike,
  dbPath: string,
): RawChromiumCookieRow[] {
  const db = new sqlite.DatabaseSync(dbPath, { readOnly: true });
  try {
    let columns: Set<string> | null = null;
    try {
      const info = db.prepare("PRAGMA table_info(cookies)").all() as Array<{
        name?: unknown;
      }>;
      if (Array.isArray(info) && info.length > 0) {
        columns = new Set(
          info
            .map((row) => (typeof row.name === "string" ? row.name : ""))
            .filter(Boolean),
        );
      }
    } catch {
      columns = null;
    }
    const col = (name: string, fallback: string): string => {
      if (columns && !columns.has(name)) return fallback;
      return `"${name}"`;
    };
    const sql = [
      "SELECT",
      `${col("host_key", "''")} AS host_key,`,
      `${col("name", "''")} AS name,`,
      `${col("value", "''")} AS value,`,
      `${col("encrypted_value", "NULL")} AS encrypted_value,`,
      `${col("path", "'/'")} AS path,`,
      `${col("expires_utc", "0")} AS expires_utc,`,
      `${col("is_secure", "0")} AS is_secure,`,
      `${col("is_httponly", "0")} AS is_httponly,`,
      `${col("has_expires", "0")} AS has_expires,`,
      `${col("samesite", "-1")} AS samesite`,
      "FROM cookies",
    ].join(" ");
    const stmt = db.prepare(sql);
    try {
      stmt.setReadBigInts?.(true);
    } catch {
      // Older SQLite bindings may not expose setReadBigInts.
    }
    const rows = stmt.all();
    return rows.map((row) =>
      normalizeRow((row ?? {}) as Record<string, unknown>),
    );
  } finally {
    try {
      db.close();
    } catch {
      // ignore
    }
  }
}

const PYTHON_COOKIE_READER = `
import base64, json, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.row_factory = sqlite3.Row
try:
    try:
        info = db.execute("PRAGMA table_info(cookies)").fetchall()
        cols = {row["name"] for row in info}
    except Exception:
        cols = set()
    def col(name, default="NULL"):
        if not cols or name in cols:
            return '"' + name + '"'
        return default
    sql = (
        "SELECT "
        + col("host_key", "''") + " AS host_key, "
        + col("name", "''") + " AS name, "
        + col("value", "''") + " AS value, "
        + col("encrypted_value", "NULL") + " AS encrypted_value, "
        + col("path", "'/'") + " AS path, "
        + col("expires_utc", "0") + " AS expires_utc, "
        + col("is_secure", "0") + " AS is_secure, "
        + col("is_httponly", "0") + " AS is_httponly, "
        + col("has_expires", "0") + " AS has_expires, "
        + col("samesite", "-1") + " AS samesite "
        + "FROM cookies"
    )
    out = []
    for row in db.execute(sql):
        enc = row["encrypted_value"]
        out.append({
            "host_key": row["host_key"] or "",
            "name": row["name"] or "",
            "value": row["value"] or "",
            "encrypted_value_b64": base64.b64encode(enc).decode("ascii") if isinstance(enc, (bytes, bytearray)) else None,
            "path": row["path"] or "/",
            "expires_utc": str(row["expires_utc"] if row["expires_utc"] is not None else 0),
            "is_secure": int(row["is_secure"] or 0),
            "is_httponly": int(row["is_httponly"] or 0),
            "has_expires": int(row["has_expires"] or 0),
            "samesite": int(row["samesite"] if row["samesite"] is not None else -1),
        })
    print(json.dumps(out))
finally:
    db.close()
`;

function readRowsWithPython(dbPath: string): RawChromiumCookieRow[] {
  const result = spawnSync("python3", ["-c", PYTHON_COOKIE_READER, dbPath], {
    encoding: "utf-8",
    maxBuffer: 64 * 1024 * 1024,
    timeout: 15_000,
  });
  if (result.error || result.status !== 0) {
    throw new Error("python3 sqlite fallback unavailable");
  }
  const parsed = JSON.parse(result.stdout || "[]") as Array<Record<string, unknown>>;
  if (!Array.isArray(parsed)) return [];
  return parsed.map((raw) => {
    const encB64 = raw.encrypted_value_b64;
    const normalized = normalizeRow({
      ...raw,
      encrypted_value:
        typeof encB64 === "string" && encB64.length > 0
          ? Buffer.from(encB64, "base64")
          : null,
    });
    return normalized;
  });
}

function readCookieRows(
  cookiesPath: string,
  options: DiscoverOptions,
): RawChromiumCookieRow[] {
  const loader = options.sqliteLoader ?? loadNodeSqlite;
  return withTempCookieCopy(cookiesPath, (tmpDbPath) => {
    const sqlite = loader();
    if (sqlite) {
      try {
        return readRowsWithSqlite(sqlite, tmpDbPath);
      } catch {
        // Fall through to the python3 fallback for this temp copy.
      }
    }
    return readRowsWithPython(tmpDbPath);
  });
}

function normalizeDomain(domain: string): string {
  return domain.trim().toLowerCase().replace(/^\.+/, "");
}

function classifyEncryption(row: RawChromiumCookieRow): keyof CookieImportEncryptionStats {
  const enc = toUint8Array(row.encrypted_value);
  if (enc && enc.length >= 3) {
    const prefix = Buffer.from(enc.subarray(0, 3)).toString("ascii");
    if (prefix === "v10") return "v10";
    if (prefix === "v11") return "v11";
    if (prefix === "v20") return "v20";
  }
  return "plain";
}

/**
 * Discover Chromium-family profiles + non-secret domain/encryption statistics.
 * NEVER returns cookie names, values, or keyring secrets.
 */
export function discoverChromiumProfiles(
  options: DiscoverOptions = {},
): CookieImportProfileInfo[] {
  const platform = options.platform ?? process.platform;
  const entries = enumerateProfileEntries(options);
  const profiles: CookieImportProfileInfo[] = [];

  for (const entry of entries) {
    let rows: RawChromiumCookieRow[];
    try {
      rows = readCookieRows(entry.cookiesPath, options);
    } catch {
      profiles.push({
        id: entry.id,
        browserId: entry.browser.browserId,
        browserName: entry.browser.browserName,
        profileDir: entry.profileDir,
        profileName: entry.profileName,
        cookieCount: 0,
        domains: [],
        encryption: { plain: 0, v10: 0, v11: 0, v20: 0 },
        importable: false,
        warning: "Could not read the browser Cookies database.",
      });
      continue;
    }

    const domainCounts = new Map<string, number>();
    const encryption: CookieImportEncryptionStats = {
      plain: 0,
      v10: 0,
      v11: 0,
      v20: 0,
    };
    for (const row of rows) {
      const domain = normalizeDomain(row.host_key);
      if (domain) {
        domainCounts.set(domain, (domainCounts.get(domain) ?? 0) + 1);
      }
      encryption[classifyEncryption(row)] += 1;
    }
    const domains: CookieImportDomainInfo[] = [...domainCounts.entries()]
      .map(([domain, count]) => ({ domain, count }))
      .sort((a, b) => b.count - a.count || a.domain.localeCompare(b.domain));

    const cookieCount = rows.length;
    let warning: string | undefined;
    if (platform === "win32" && encryption.v20 > 0) {
      warning =
        `Chrome/Edge 140+ App-Bound Encryption (v20) protects ${encryption.v20} ` +
        `cookie(s) in this profile; these cannot be decrypted in user space and will be skipped.`;
    }
    const allBlockedV20 =
      platform === "win32" && encryption.v20 > 0 && encryption.v20 === cookieCount;
    const importable = cookieCount > 0 && !allBlockedV20;

    profiles.push({
      id: entry.id,
      browserId: entry.browser.browserId,
      browserName: entry.browser.browserName,
      profileDir: entry.profileDir,
      profileName: entry.profileName,
      cookieCount,
      domains,
      encryption,
      importable,
      ...(warning ? { warning } : {}),
    });
  }

  return profiles;
}

// ---------------------------------------------------------------------------
// Decryption
// ---------------------------------------------------------------------------

function asBuffer(value: Uint8Array | Buffer): Buffer {
  return Buffer.isBuffer(value)
    ? value
    : Buffer.from(value.buffer, value.byteOffset, value.byteLength);
}

/**
 * Chrome 130+ prepends `SHA-256(host_key)` (32 bytes) to the decrypted
 * plaintext before AES encryption. Strip it when present.
 */
export function stripHostKeyHashPrefix(plaintext: Buffer, hostKey: string): string {
  if (plaintext.length >= 32) {
    const digest = createHash("sha256").update(hostKey, "utf8").digest();
    if (plaintext.subarray(0, 32).equals(digest)) {
      return plaintext.subarray(32).toString("utf8");
    }
  }
  return plaintext.toString("utf8");
}

function decryptAes128Cbc(
  ciphertext: Buffer,
  key: Buffer,
  hostKey: string,
): string {
  const iv = Buffer.alloc(16, 0x20);
  const decipher = createDecipheriv("aes-128-cbc", key, iv);
  const plain = Buffer.concat([decipher.update(ciphertext), decipher.final()]);
  return stripHostKeyHashPrefix(plain, hostKey);
}

function decryptAes256Gcm(
  ciphertext: Buffer,
  key: Buffer,
  hostKey: string,
): string {
  if (key.length !== 32 || ciphertext.length < 12 + 16) {
    throw new Error("invalid windows cookie payload");
  }
  const nonce = ciphertext.subarray(0, 12);
  const authTag = ciphertext.subarray(ciphertext.length - 16);
  const data = ciphertext.subarray(12, ciphertext.length - 16);
  const decipher = createDecipheriv("aes-256-gcm", key, nonce);
  decipher.setAuthTag(authTag);
  const plain = Buffer.concat([decipher.update(data), decipher.final()]);
  return stripHostKeyHashPrefix(plain, hostKey);
}

function resolveStringSecret(keyMaterial: Buffer | Uint8Array | string | null | undefined): string | null {
  if (typeof keyMaterial === "string") return keyMaterial.length > 0 ? keyMaterial : null;
  if (keyMaterial instanceof Uint8Array) {
    const text = asBuffer(keyMaterial).toString("utf8");
    return text.length > 0 ? text : null;
  }
  return null;
}

function resolveBufferKey(keyMaterial: Buffer | Uint8Array | string | null | undefined): Buffer | null {
  if (typeof keyMaterial === "string") {
    if (!keyMaterial) return null;
    const buf = Buffer.from(keyMaterial, "base64");
    return buf.length > 0 ? buf : null;
  }
  if (keyMaterial instanceof Uint8Array) return asBuffer(keyMaterial);
  return null;
}

export function decryptChromiumCookieValue(
  input: DecryptCookieValueInput,
): DecryptCookieValueResult {
  if (typeof input.plainValue === "string" && input.plainValue.length > 0) {
    return { ok: true, value: input.plainValue };
  }
  if (!input.encryptedValue || input.encryptedValue.length === 0) {
    return { ok: false, error: "no_cookie_value" };
  }
  const encrypted = asBuffer(input.encryptedValue);
  if (encrypted.length < 3) {
    return { ok: false, error: "decrypt_failed" };
  }
  const prefix = encrypted.subarray(0, 3).toString("ascii");
  const payload = encrypted.subarray(3);
  const platform = input.platform;

  if (prefix === "v20") {
    return { ok: false, skippedV20: true, error: "app_bound_encryption_v20" };
  }

  try {
    if (prefix === "v10" && platform === "linux") {
      const key = pbkdf2Sync("peanuts", "saltysalt", 1, 16, "sha1");
      return { ok: true, value: decryptAes128Cbc(payload, key, input.hostKey) };
    }
    if (prefix === "v11" && platform === "linux") {
      const secret = resolveStringSecret(input.keyMaterial);
      if (!secret) return { ok: false, error: "missing_key_material" };
      const key = pbkdf2Sync(secret, "saltysalt", 1, 16, "sha1");
      return { ok: true, value: decryptAes128Cbc(payload, key, input.hostKey) };
    }
    if (prefix === "v10" && platform === "darwin") {
      const secret = resolveStringSecret(input.keyMaterial);
      if (!secret) return { ok: false, error: "missing_key_material" };
      const key = pbkdf2Sync(secret, "saltysalt", 1003, 16, "sha1");
      return { ok: true, value: decryptAes128Cbc(payload, key, input.hostKey) };
    }
    if (prefix === "v10" && platform === "win32") {
      const key = resolveBufferKey(input.keyMaterial);
      if (!key) return { ok: false, error: "missing_key_material" };
      return { ok: true, value: decryptAes256Gcm(payload, key, input.hostKey) };
    }
    return { ok: false, error: "unsupported_encryption" };
  } catch {
    // Never include ciphertext / plaintext / secrets in errors.
    return { ok: false, error: "decrypt_failed" };
  }
}

// ---------------------------------------------------------------------------
// OS keyring / secret resolution
// ---------------------------------------------------------------------------

export const defaultKeyringRunner: KeyringRunner = (command, args, options) => {
  try {
    const env = options?.env ?? process.env;
    const hasInput = typeof options?.input === "string";
    const stdout = execFileSync(command, args, {
      encoding: "utf-8",
      timeout: 8000,
      env,
      ...(hasInput
        ? { input: options?.input, stdio: ["pipe", "pipe", "pipe"] as const }
        : { stdio: ["ignore", "pipe", "pipe"] as const }),
    });
    return { ok: true, stdout: String(stdout) };
  } catch (error) {
    return {
      ok: false,
      stdout: "",
      error: error instanceof Error ? error.message : String(error),
    };
  }
};

function gvariantQuote(value: string): string {
  return `'${value.replace(/\\/g, "\\\\").replace(/'/g, "\\'")}'`;
}

function decodeGvariantByteString(raw: string): Buffer {
  const bytes: number[] = [];
  for (let i = 0; i < raw.length; i += 1) {
    const ch = raw[i] ?? "";
    if (ch !== "\\") {
      bytes.push(ch.charCodeAt(0) & 0xff);
      continue;
    }
    const next = raw[i + 1] ?? "";
    if (next === "x" || next === "u") {
      const width = next === "x" ? 2 : 4;
      const hex = raw.slice(i + 2, i + 2 + width);
      if (/^[0-9a-fA-F]+$/.test(hex)) {
        const code = parseInt(hex, 16);
        if (width === 2) bytes.push(code & 0xff);
        else {
          const buf = Buffer.alloc(2);
          buf.writeUInt16BE(code & 0xffff, 0);
          bytes.push(...buf);
        }
        i += 1 + width;
        continue;
      }
    }
    if (next === "n") bytes.push(0x0a);
    else if (next === "t") bytes.push(0x09);
    else if (next === "r") bytes.push(0x0d);
    else if (next === "\\") bytes.push(0x5c);
    else if (next === "'") bytes.push(0x27);
    else if (/^[0-7]{1,3}$/.test(raw.slice(i + 1, i + 4))) {
      const oct = raw.slice(i + 1, i + 4).match(/^[0-7]{1,3}/)?.[0] ?? "";
      bytes.push(parseInt(oct, 8) & 0xff);
      i += oct.length;
      continue;
    } else if (next) bytes.push(next.charCodeAt(0) & 0xff);
    i += 1;
  }
  return Buffer.from(bytes);
}

/** Parse byte-array values from `gdbus call` GVariant text output. */
export function parseGdbusByteArrays(output: string): Buffer[] {
  const buffers: Buffer[] = [];
  const arrayRe = /(?:@?ay\s*)?\[([^\]]*)\]/g;
  let match: RegExpExecArray | null;
  while ((match = arrayRe.exec(output)) !== null) {
    const body = match[1] ?? "";
    if (!/(?:0x[0-9a-fA-F]+|\b\d+\b)/.test(body)) continue;
    const tokens = body
      .split(",")
      .map((token) => token.trim())
      .filter(Boolean);
    if (tokens.length === 0) {
      buffers.push(Buffer.alloc(0));
      continue;
    }
    const bytes: number[] = [];
    let valid = true;
    for (const rawToken of tokens) {
      const token = rawToken.replace(/^(?:byte|uint8)\s+/i, "").trim();
      if (/^0x[0-9a-fA-F]+$/.test(token)) {
        bytes.push(parseInt(token, 16));
      } else if (/^\d+$/.test(token)) {
        bytes.push(parseInt(token, 10));
      } else {
        valid = false;
        break;
      }
    }
    if (valid) buffers.push(Buffer.from(bytes));
  }
  const byteStringRe = /\bb'((?:\\.|[^'\\])*)'/g;
  while ((match = byteStringRe.exec(output)) !== null) {
    buffers.push(decodeGvariantByteString(match[1] ?? ""));
  }
  return buffers;
}

function extractGdbusSecret(output: string): string | null {
  const buffers = parseGdbusByteArrays(output).filter((buf) => buf.length > 0);
  if (buffers.length === 0) return null;
  const secret = buffers[buffers.length - 1] ?? null;
  if (!secret) return null;
  const text = secret.toString("utf8").replace(/\0+$/, "");
  return text.length > 0 ? text : null;
}

function tryGdbusSecret(
  app: string,
  runner: KeyringRunner,
): string | null {
  const baseArgs = [
    "call",
    "--session",
    "--dest",
    "org.freedesktop.secrets",
    "--object-path",
    "/org/freedesktop/secrets",
  ];
  const sessionResult = runner("gdbus", [
    ...baseArgs,
    "--method",
    "org.freedesktop.Secret.Service.OpenSession",
    "plain",
    "<''>",
  ]);
  if (!sessionResult.ok) return null;
  const sessionPath =
    sessionResult.stdout.match(
      /\/org\/freedesktop\/secrets\/session\/[A-Za-z0-9_-]+/,
    )?.[0] ?? null;
  if (!sessionPath) return null;

  try {
    const searchResult = runner("gdbus", [
      ...baseArgs,
      "--method",
      "org.freedesktop.Secret.Service.SearchItems",
      `{'application': ${gvariantQuote(app)}}`,
    ]);
    if (!searchResult.ok) return null;
    const itemPaths = [
      ...new Set(
        searchResult.stdout.match(
          /\/org\/freedesktop\/secrets\/collection\/[A-Za-z0-9_/-]+/g,
        ) ?? [],
      ),
    ];
    if (itemPaths.length === 0) return null;

    const itemsArg = `[${itemPaths.map((p) => gvariantQuote(p)).join(", ")}]`;
    const secretsResult = runner("gdbus", [
      ...baseArgs,
      "--method",
      "org.freedesktop.Secret.Service.GetSecrets",
      itemsArg,
      sessionPath,
    ]);
    if (!secretsResult.ok) return null;
    return extractGdbusSecret(secretsResult.stdout);
  } finally {
    // Best-effort session cleanup; never fail the lookup on this.
    runner("gdbus", [
      "call",
      "--session",
      "--dest",
      "org.freedesktop.secrets",
      "--object-path",
      sessionPath,
      "--method",
      "org.freedesktop.Secret.Session.Close",
    ]);
  }
}

const LINUX_DBUS_SECRET_SCRIPT = [
  "import sys",
  "app = sys.argv[1]",
  "try:",
  "    import dbus",
  "    bus = dbus.SessionBus()",
  "    obj = bus.get_object('org.freedesktop.secrets', '/org/freedesktop/secrets')",
  "    svc = dbus.Interface(obj, 'org.freedesktop.Secret.Service')",
  "    _, session_path = svc.OpenSession('plain', dbus.String('', variant_level=1))",
  "    try:",
  "        unlocked, locked = svc.SearchItems({'application': app})",
  "        items = list(unlocked)",
  "        if items:",
  "            secrets = svc.GetSecrets(items, session_path)",
  "            for item in items:",
  "                entry = secrets.get(item)",
  "                if entry:",
  "                    raw = bytes(entry[2])",
  "                    if raw:",
  "                        sys.stdout.buffer.write(raw)",
  "                        sys.exit(0)",
  "    finally:",
  "        try:",
  "            sobj = bus.get_object('org.freedesktop.secrets', session_path)",
  "            dbus.Interface(sobj, 'org.freedesktop.Secret.Session').Close()",
  "        except Exception:",
  "            pass",
  "except Exception:",
  "    pass",
  "try:",
  "    import gi",
  "    gi.require_version('Secret', '1')",
  "    from gi.repository import Secret",
  "    schema = Secret.Schema.new('chrome_libsecret_os_crypt_password_v2', Secret.SchemaFlags.NONE, {'application': Secret.SchemaAttributeType.STRING})",
  "    val = Secret.password_lookup_sync(schema, {'application': app}, None)",
  "    if val:",
  "        sys.stdout.write(val)",
  "        sys.exit(0)",
  "except Exception:",
  "    pass",
  "sys.exit(1)",
].join("\n");

/**
 * Query org.freedesktop.secrets over a SINGLE D-Bus connection (the Secret
 * Service destroys a session as soon as the owning connection exits, so
 * splitting OpenSession/GetSecrets across separate `gdbus` processes fails on
 * real Ubuntu/GNOME desktops). Prefers `/usr/bin/python3` because system Python
 * ships `dbus`/`gi` even when a conda/pyenv `python3` shadows PATH.
 */
function tryPythonDbusSecret(app: string, runner: KeyringRunner): string | null {
  for (const py of ["/usr/bin/python3", "python3"]) {
    const result = runner(py, ["-c", LINUX_DBUS_SECRET_SCRIPT, app]);
    if (result.ok) {
      const secret = result.stdout.replace(/\r?\n$/, "");
      if (secret.length > 0) return secret;
    }
  }
  return null;
}

function tryKwalletSecret(
  app: string,
  serviceName: string,
  runner: KeyringRunner,
): string | null {
  const folder = serviceName.replace(/\s+Safe Storage$/i, "") || app;
  const result = runner("kwallet-query", [
    "-r",
    serviceName,
    "-f",
    folder,
    "kdewallet",
  ]);
  if (!result.ok) return null;
  const secret = result.stdout.trim();
  return secret.length > 0 ? secret : null;
}

/**
 * Linux fallback chain: secret-tool → single-connection Python D-Bus Secret
 * Service (`/usr/bin/python3` then `python3`) → kwallet-query.
 * Returns null when all keyrings are unavailable or locked.
 */
export function resolveLinuxChromeSecret(
  app: string,
  runner: KeyringRunner = defaultKeyringRunner,
  serviceName?: string,
): string | null {
  const service =
    serviceName ?? `${app.charAt(0).toUpperCase()}${app.slice(1)} Safe Storage`;

  const candidates = app === "chrome" ? [app] : [app, "chrome"];
  for (const candidate of candidates) {
    const result = runner("secret-tool", ["lookup", "application", candidate]);
    if (result.ok) {
      const secret = result.stdout.replace(/\r?\n$/, "");
      if (secret.length > 0) return secret;
    }
  }

  for (const candidate of candidates) {
    const secret = tryPythonDbusSecret(candidate, runner);
    if (secret) return secret;
  }

  return tryKwalletSecret(app, service, runner);
}

export function resolveMacChromeSecret(
  serviceName: string,
  runner: KeyringRunner = defaultKeyringRunner,
): string | null {
  const result = runner("security", ["find-generic-password", "-w", "-s", serviceName]);
  if (!result.ok) return null;
  const secret = result.stdout.replace(/\r?\n$/, "");
  return secret.length > 0 ? secret : null;
}

/**
 * Windows: read `Local State` → `os_crypt.encrypted_key`, strip the base64
 * "DPAPI" prefix, and unprotect it with PowerShell ProtectedData. The blob is
 * passed via an environment variable — NEVER on the command line.
 */
export function resolveWindowsMasterKey(
  rootDir: string,
  runner: KeyringRunner = defaultKeyringRunner,
): Buffer | null {
  const localState = readLocalState(rootDir);
  const encryptedKey = localState?.os_crypt?.encrypted_key;
  if (typeof encryptedKey !== "string" || encryptedKey.length === 0) return null;

  let blob: Buffer;
  try {
    blob = Buffer.from(encryptedKey, "base64");
  } catch {
    return null;
  }
  if (blob.length <= 5 || blob.subarray(0, 5).toString("ascii") !== "DPAPI") {
    return null;
  }
  const dpapiBlobB64 = blob.subarray(5).toString("base64");
  const script = [
    "$ErrorActionPreference='Stop';",
    "$b=[Convert]::FromBase64String($env:OVO_DPAPI_BLOB);",
    "$u=[System.Security.Cryptography.ProtectedData]::Unprotect($b,$null,[System.Security.Cryptography.DataProtectionScope]::CurrentUser);",
    "[Convert]::ToBase64String($u)",
  ].join(" ");

  const result = runner(
    "powershell.exe",
    ["-NoProfile", "-NonInteractive", "-Command", script],
    { env: { ...process.env, OVO_DPAPI_BLOB: dpapiBlobB64 } },
  );
  if (!result.ok) return null;
  try {
    const key = Buffer.from(result.stdout.trim(), "base64");
    return key.length > 0 ? key : null;
  } catch {
    return null;
  }
}

export function createDefaultSecretResolver(
  options: { platform?: NodeJS.Platform; runner?: KeyringRunner } = {},
): SecretResolver {
  const platform = options.platform ?? process.platform;
  const runner = options.runner ?? defaultKeyringRunner;
  return (context: SecretResolverContext) => {
    const browser = context.browser;
    const app = browser.secretApp || browser.browserId;
    const service =
      browser.keychainService ||
      `${app.charAt(0).toUpperCase()}${app.slice(1)} Safe Storage`;
    if (platform === "darwin") {
      return resolveMacChromeSecret(service, runner);
    }
    if (platform === "win32") {
      return resolveWindowsMasterKey(context.rootDir, runner);
    }
    return resolveLinuxChromeSecret(app, runner, service);
  };
}

function keyringErrorMessage(platform: NodeJS.Platform | string): string {
  if (platform === "darwin") return "macOS keychain unavailable or locked";
  if (platform === "win32") return "Windows DPAPI key unavailable";
  return "Linux keyring unavailable or locked";
}

// ---------------------------------------------------------------------------
// Mapping & domain matching
// ---------------------------------------------------------------------------

function mapSameSite(value: number): ElectronCookieDetails["sameSite"] {
  switch (value) {
    case 0:
      return "no_restriction";
    case 1:
      return "lax";
    case 2:
      return "strict";
    case -1:
    default:
      return "unspecified";
  }
}

function chromeExpiresToUnixSeconds(expiresUtc: number | bigint): number {
  return (Number(expiresUtc) - 11644473600000000) / 1e6;
}

function isRowExpired(row: RawChromiumCookieRow, nowUnixSeconds: number): boolean {
  const hasExpires = Number(row.has_expires) !== 0 && Number(row.expires_utc) > 0;
  if (!hasExpires) return false;
  const expirationDate = chromeExpiresToUnixSeconds(row.expires_utc);
  return !Number.isFinite(expirationDate) || expirationDate <= nowUnixSeconds;
}

export function mapChromiumCookieToElectronDetails(
  row: RawChromiumCookieRow,
  value: string,
  nowUnixSeconds?: number,
): ElectronCookieDetails | null {
  const now = nowUnixSeconds ?? Math.floor(Date.now() / 1000);
  if (isRowExpired(row, now)) return null;

  const hasExpires = Number(row.has_expires) !== 0 && Number(row.expires_utc) > 0;
  const cleanHost = row.host_key.replace(/^\.+/, "");
  if (!cleanHost) return null;
  const secure = Number(row.is_secure) !== 0;
  const rawPath = row.path || "/";
  const cookiePath = rawPath.startsWith("/") ? rawPath : `/${rawPath}`;

  const details: ElectronCookieDetails = {
    url: `${secure ? "https" : "http"}://${cleanHost}${cookiePath}`,
    name: row.name,
    value,
    path: cookiePath,
    secure,
    httpOnly: Number(row.is_httponly) !== 0,
    sameSite: mapSameSite(Number(row.samesite)),
  };
  if (row.host_key.startsWith(".")) {
    details.domain = row.host_key;
  }
  if (hasExpires) {
    details.expirationDate = chromeExpiresToUnixSeconds(row.expires_utc);
  }
  return details;
}

export function matchesSelectedDomains(
  hostKey: string,
  selectedDomains: string[],
): boolean {
  const host = normalizeDomain(hostKey);
  if (!host) return false;
  for (const raw of selectedDomains) {
    const selected = normalizeDomain(raw);
    if (!selected) continue;
    if (host === selected || host.endsWith(`.${selected}`)) return true;
  }
  return false;
}

// ---------------------------------------------------------------------------
// Metadata persistence (domains only — NEVER cookie values)
// ---------------------------------------------------------------------------

function emptyMeta(): ImportedCookieMeta {
  return { domains: [], importedAt: "", count: 0 };
}

export function loadImportedCookieMeta(metadataPath: string): ImportedCookieMeta {
  try {
    const raw = readFileSync(metadataPath, "utf-8");
    const parsed = JSON.parse(raw) as Record<string, unknown> | null;
    if (!parsed || typeof parsed !== "object") return emptyMeta();
    const domains = Array.isArray(parsed.domains)
      ? parsed.domains
          .filter((item): item is string => typeof item === "string")
          .map(normalizeDomain)
          .filter(Boolean)
      : [];
    return {
      domains: [...new Set(domains)].sort(),
      importedAt:
        typeof parsed.importedAt === "string" ? parsed.importedAt : "",
      count:
        typeof parsed.count === "number" && Number.isFinite(parsed.count)
          ? Math.max(0, Math.floor(parsed.count))
          : 0,
    };
  } catch {
    return emptyMeta();
  }
}

export function saveImportedCookieMeta(
  metadataPath: string,
  meta: ImportedCookieMeta,
): void {
  const clean: ImportedCookieMeta = {
    domains: [
      ...new Set(
        (Array.isArray(meta.domains) ? meta.domains : [])
          .map(normalizeDomain)
          .filter(Boolean),
      ),
    ].sort(),
    importedAt: typeof meta.importedAt === "string" ? meta.importedAt : "",
    count:
      typeof meta.count === "number" && Number.isFinite(meta.count)
        ? Math.max(0, Math.floor(meta.count))
        : 0,
  };
  mkdirSync(dirname(metadataPath), { recursive: true });
  const tmpPath = `${metadataPath}.${process.pid}.${Date.now()}.tmp`;
  writeFileSync(tmpPath, JSON.stringify(clean, null, 2), {
    encoding: "utf-8",
    mode: 0o600,
  });
  try {
    chmodSync(tmpPath, 0o600);
  } catch {
    // Best effort on filesystems without POSIX modes.
  }
  renameSync(tmpPath, metadataPath);
}

// ---------------------------------------------------------------------------
// Import + clear
// ---------------------------------------------------------------------------

function rowNeedsKeyMaterial(
  row: RawChromiumCookieRow,
  platform: NodeJS.Platform | string,
): boolean {
  if (typeof row.value === "string" && row.value.length > 0) return false;
  const enc = toUint8Array(row.encrypted_value);
  if (!enc || enc.length < 3) return false;
  const prefix = Buffer.from(enc.subarray(0, 3)).toString("ascii");
  if (platform === "linux") return prefix === "v11";
  if (platform === "darwin") return prefix === "v10";
  if (platform === "win32") return prefix === "v10";
  return false;
}

function baseRunResult(
  overrides: Partial<CookieImportRunResult> = {},
): CookieImportRunResult {
  return {
    ok: true,
    imported: 0,
    skipped: 0,
    skippedExpired: 0,
    skippedV20: 0,
    failed: 0,
    importedDomains: [],
    ...overrides,
  };
}

export async function importProfileCookies(
  input: ImportProfileCookiesInput,
): Promise<CookieImportRunResult> {
  if (input.consent !== true) {
    return baseRunResult({ ok: false, error: "explicit_consent_required" });
  }
  const rawDomains = Array.isArray(input.domains) ? input.domains : [];
  if (rawDomains.length === 0) {
    return baseRunResult({ ok: false, error: "no_domains_selected" });
  }
  const selectedDomains = [
    ...new Set(rawDomains.map((domain) => normalizeDomain(String(domain))).filter(Boolean)),
  ];
  if (selectedDomains.length === 0) {
    return baseRunResult({ ok: false, error: "no_domains_selected" });
  }

  const discoverOptions = input.discoverOptions ?? {};
  const platform = discoverOptions.platform ?? process.platform;
  const entry = enumerateProfileEntries(discoverOptions).find(
    (candidate) => candidate.id === input.profileId,
  );
  if (!entry) {
    return baseRunResult({ ok: false, error: "profile_not_found" });
  }

  let rows: RawChromiumCookieRow[];
  try {
    rows = readCookieRows(entry.cookiesPath, discoverOptions);
  } catch {
    return baseRunResult({ ok: false, error: "cookie_database_unreadable" });
  }

  const now = input.nowUnixSeconds ?? Math.floor(Date.now() / 1000);
  const matching = rows.filter((row) =>
    matchesSelectedDomains(row.host_key, selectedDomains),
  );
  const candidates = matching.filter((row) => !isRowExpired(row, now));
  let skippedExpired = matching.length - candidates.length;

  const needsKey = candidates.some((row) => rowNeedsKeyMaterial(row, platform));
  let keyMaterial: string | Buffer | null = null;
  if (needsKey) {
    const resolver =
      input.secretResolver ??
      createDefaultSecretResolver({
        platform,
        runner: input.runner ?? discoverOptions.runner,
      });
    try {
      const resolved = resolver({
        platform,
        browser: entry.browser,
        rootDir: entry.rootDir,
        profileDir: entry.profileDir,
        runner: input.runner ?? discoverOptions.runner,
      });
      keyMaterial =
        resolved instanceof Uint8Array
          ? asBuffer(resolved)
          : typeof resolved === "string" && resolved.length > 0
            ? resolved
            : null;
    } catch {
      keyMaterial = null;
    }
    if (!keyMaterial) {
      return baseRunResult({
        ok: false,
        skippedExpired,
        skipped: skippedExpired,
        error: keyringErrorMessage(platform),
      });
    }
  }

  let imported = 0;
  let skippedV20 = 0;
  let failed = 0;
  const importedDomainsSet = new Set<string>();

  for (const row of candidates) {
    const decrypted = decryptChromiumCookieValue({
      encryptedValue: row.encrypted_value,
      plainValue: row.value,
      hostKey: row.host_key,
      platform,
      keyMaterial,
    });
    if (!decrypted.ok) {
      if (decrypted.skippedV20) skippedV20 += 1;
      else failed += 1;
      continue;
    }
    const details = mapChromiumCookieToElectronDetails(row, decrypted.value, now);
    if (!details) {
      skippedExpired += 1;
      continue;
    }
    try {
      await input.cookies.set(details);
      imported += 1;
      const domain = normalizeDomain(row.host_key);
      if (domain) importedDomainsSet.add(domain);
    } catch {
      failed += 1;
    }
  }

  try {
    await input.cookies.flushStore();
  } catch {
    // Flush failure does not invalidate cookies already written.
  }

  const importedDomains = [...importedDomainsSet].sort();
  if (imported > 0) {
    const existing = loadImportedCookieMeta(input.metadataPath);
    saveImportedCookieMeta(input.metadataPath, {
      domains: [...new Set([...existing.domains, ...importedDomains])].sort(),
      importedAt: new Date().toISOString(),
      count: existing.count + imported,
    });
  }

  const skipped = skippedExpired + skippedV20 + failed;
  const warnings: string[] = [];
  if (skippedV20 > 0) {
    warnings.push(
      `App-Bound Encryption (v20) blocked ${skippedV20} cookie(s) from being imported.`,
    );
  }

  return baseRunResult({
    ok: true,
    imported,
    skipped,
    skippedExpired,
    skippedV20,
    failed,
    importedDomains,
    ...(warnings.length > 0 ? { warning: warnings.join(" ") } : {}),
  });
}

function cookieRemovalUrl(cookie: ElectronCookieLike): string | null {
  const host = normalizeDomain(cookie.domain ?? "");
  if (!host) return null;
  const rawPath = cookie.path || "/";
  const cookiePath = rawPath.startsWith("/") ? rawPath : `/${rawPath}`;
  const scheme = cookie.secure ? "https" : "http";
  return `${scheme}://${host}${cookiePath}`;
}

export async function clearPartitionCookies(
  input: ClearPartitionCookiesInput,
): Promise<CookieImportClearResult> {
  const meta = loadImportedCookieMeta(input.metadataPath);
  let removed = 0;
  try {
    const existing = await input.cookies.get({});
    const targets =
      input.scope === "all"
        ? existing
        : existing.filter(
            (cookie) =>
              typeof cookie.domain === "string" &&
              cookie.domain.length > 0 &&
              matchesSelectedDomains(cookie.domain, meta.domains),
          );
    for (const cookie of targets) {
      const url = cookieRemovalUrl(cookie);
      if (!url || !cookie.name) continue;
      try {
        await input.cookies.remove(url, cookie.name);
        removed += 1;
      } catch {
        // Continue removing the remaining cookies.
      }
    }
    await input.cookies.flushStore();
  } catch (error) {
    saveImportedCookieMeta(input.metadataPath, emptyMeta());
    return {
      ok: false,
      removed,
      error: error instanceof Error ? error.message : String(error),
    };
  }
  saveImportedCookieMeta(input.metadataPath, emptyMeta());
  return { ok: true, removed };
}
