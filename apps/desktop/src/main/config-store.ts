/**
 * Config store — pure, injectable persistence for the desktop config file.
 *
 * Two on-disk shapes are understood:
 *
 * - **Version 2 (current)** — one profile PER SERVER ORIGIN, so credentials,
 *   device identity and the pinned server key of server A are never sent to
 *   server B:
 *
 *       { "version": 2, "activeServerOrigin": "https://cloud.example.com",
 *         "profiles": { "https://cloud.example.com": { ...StoredProfile } } }
 *
 * - **Legacy (single object)** — pre-M4 config files. `parseConfig` still reads
 *   them unchanged and `serializeConfig` still writes one, so nothing is lost
 *   or reformatted for existing installs.
 *
 * When Electron's safeStorage (OS keyring) is available the device token and
 * persistent device credential are encrypted into `tokenEncrypted` /
 * `deviceCredentialEncrypted` (base64); otherwise they are stored as plaintext
 * (e.g. headless Linux without a keyring) with a console warning. Secrets are
 * never logged.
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

/** On-disk shape of ONE server profile: secrets are stored encrypted (base64)
 *  when the OS keyring is available; headless hosts without a keyring keep the
 *  plaintext fields. */
export interface StoredProfile {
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
  serverPublicKey?: string | null;
  serverFingerprint?: string | null;
}

/** Local desktop-control preferences for one server profile. */
export type DesktopActionSpeedPref = "deliberate" | "balanced" | "fast";

export interface DesktopPreferences {
  /** Allow the remote agent to capture the screen. Default: false. */
  allowScreen: boolean;
  /** Allow the remote agent to inject mouse/keyboard input. Default: false. */
  allowInput: boolean;
  /** Enable the local game-guard (pause takeover hints during games). Default: true. */
  gameGuardEnabled: boolean;
  /** Ask the person at the device before running exec / mutating desktop tools. */
  confirmExecLocally: boolean;
  /** Highlight targets without clicking (Guide Mode). Default: false. */
  guideMode?: boolean;
  /** Pacing preset: deliberate / balanced / fast. Default: balanced. */
  actionSpeed?: DesktopActionSpeedPref;
}

export const DEFAULT_DESKTOP_PREFERENCES: Readonly<DesktopPreferences> = Object.freeze({
  allowScreen: false,
  allowInput: false,
  gameGuardEnabled: true,
  confirmExecLocally: false,
});

export function defaultDesktopPreferences(): DesktopPreferences {
  return { ...DEFAULT_DESKTOP_PREFERENCES };
}

function normalizeActionSpeedPref(value: unknown): DesktopActionSpeedPref {
  if (value === "deliberate" || value === "balanced" || value === "fast") return value;
  return "balanced";
}

/** Normalize untrusted / partial persisted preferences (missing fields use defaults). */
export function normalizeDesktopPreferences(raw: unknown): DesktopPreferences {
  const source =
    raw && typeof raw === "object" && !Array.isArray(raw)
      ? (raw as Record<string, unknown>)
      : {};
  return {
    allowScreen: source.allowScreen === true,
    allowInput: source.allowInput === true,
    gameGuardEnabled:
      typeof source.gameGuardEnabled === "boolean" ? source.gameGuardEnabled : true,
    confirmExecLocally: source.confirmExecLocally === true,
    ...(typeof source.guideMode === "boolean" ? { guideMode: source.guideMode } : {}),
    ...(source.actionSpeed !== undefined
      ? { actionSpeed: normalizeActionSpeedPref(source.actionSpeed) }
      : {}),
  };
}

/** In-memory multi-profile store: decrypted configs keyed by server origin. */
export interface ConfigStore {
  version: 2;
  /** Origin whose profile the app currently uses (may not exist in `profiles`). */
  activeServerOrigin: string;
  profiles: Record<string, DeviceConfig>;
  /** Per-server-origin local desktop preferences (never secrets). */
  desktopPrefs: Record<string, DesktopPreferences>;
}

function isString(value: unknown): value is string {
  return typeof value === "string";
}

function isNonEmptyString(value: unknown): value is string {
  return isString(value) && value.length > 0;
}

// -- single profile (legacy on-disk shape, reused per profile in v2) --------------

/** Serialize one DeviceConfig for disk, encrypting secrets when possible.
 *  Legacy single-object format — still the shape `serializeConfig` writes. */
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

/** Parse a stored config (legacy single object OR a version-2 profile file);
 *  decrypts encrypted secrets or reads plaintext fallback. Returns the ACTIVE
 *  profile's config, or null when there is none. */
export function parseConfig(raw: string, safeStorage: SafeStorageLike | null): DeviceConfig | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!parsed || typeof parsed !== "object") return null;

  if (isVersion2(parsed)) {
    return getActiveConfig(loadConfigStore(raw, safeStorage));
  }
  return parseProfile(parsed as StoredProfile, safeStorage);
}

function parseProfile(stored: StoredProfile, safeStorage: SafeStorageLike | null): DeviceConfig | null {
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

  const hasOwn = (key: keyof StoredProfile): boolean =>
    Object.prototype.hasOwnProperty.call(stored, key);
  if (hasOwn("deviceCredentialEncrypted") || hasOwn("deviceCredential")) {
    config.deviceCredential = resolveDeviceCredential(stored, safeStorage);
  }
  if (hasOwn("deviceId")) config.deviceId = isString(stored.deviceId) ? stored.deviceId : null;
  if (hasOwn("teamId")) config.teamId = isString(stored.teamId) ? stored.teamId : null;
  if (hasOwn("serverPublicKey")) {
    config.serverPublicKey = isString(stored.serverPublicKey) ? stored.serverPublicKey : null;
  }
  if (hasOwn("serverFingerprint")) {
    config.serverFingerprint = isString(stored.serverFingerprint) ? stored.serverFingerprint : null;
  }
  return config;
}

/** The encrypted token wins when decryptable; plaintext is the fallback on
 *  keyring-less hosts. Never logs the token. */
function resolveToken(stored: StoredProfile, safeStorage: SafeStorageLike | null): string | null {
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
  stored: StoredProfile,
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

// -- multi-profile store (version 2) ------------------------------------------------

/** Canonical origin of a server URL: lower-cased scheme/host, default port and
 *  trailing slash removed, `ws(s)://` mapped to `http(s)://`. Two spellings of
 *  the same server must map to the same profile. */
export function normalizeServerOrigin(serverUrl: string): string {
  const trimmed = serverUrl.trim();
  try {
    const url = new URL(trimmed);
    if (url.protocol === "ws:") url.protocol = "http:";
    if (url.protocol === "wss:") url.protocol = "https:";
    return url.origin;
  } catch {
    return trimmed.replace(/\/+$/, "").toLowerCase();
  }
}

/** True when a parsed config file is the version-2 multi-profile shape. */
function isVersion2(parsed: unknown): boolean {
  const record = parsed as { profiles?: unknown };
  return (
    record !== null &&
    typeof record === "object" &&
    record.profiles !== null &&
    typeof record.profiles === "object" &&
    !Array.isArray(record.profiles)
  );
}

export function emptyConfigStore(activeServerOrigin = ""): ConfigStore {
  return { version: 2, activeServerOrigin, profiles: {}, desktopPrefs: {} };
}

/** Preferences for `serverOrigin` (or defaults when this profile has none yet). */
export function getDesktopPreferences(
  store: ConfigStore,
  serverOrigin: string,
): DesktopPreferences {
  const key = normalizeServerOrigin(serverOrigin);
  return normalizeDesktopPreferences(store.desktopPrefs?.[key]);
}

/** Return a new store with the profile's desktop preferences merged + saved.
 *  Never mutates the input; other profiles are untouched. */
export function upsertDesktopPreferences(
  store: ConfigStore,
  serverOrigin: string,
  patch: Partial<DesktopPreferences>,
): ConfigStore {
  const key = normalizeServerOrigin(serverOrigin);
  const current = normalizeDesktopPreferences(store.desktopPrefs?.[key]);
  const next = normalizeDesktopPreferences({ ...current, ...patch });
  return {
    ...store,
    desktopPrefs: { ...(store.desktopPrefs ?? {}), [key]: next },
  };
}

/** Parse + decrypt a config file of either shape into a multi-profile store.
 *  Unreadable profiles are skipped; a corrupt file yields an empty store. */
export function loadConfigStore(raw: string, safeStorage: SafeStorageLike | null): ConfigStore {
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return emptyConfigStore();
  }
  if (!parsed || typeof parsed !== "object") return emptyConfigStore();

  if (!isVersion2(parsed)) {
    // Legacy single-object file: keep it as the one profile of its server.
    const config = parseProfile(parsed as StoredProfile, safeStorage);
    if (config === null) return emptyConfigStore();
    const origin = normalizeServerOrigin(config.serverUrl);
    return {
      version: 2,
      activeServerOrigin: origin,
      profiles: { [origin]: config },
      desktopPrefs: {},
    };
  }

  const record = parsed as {
    activeServerOrigin?: unknown;
    profiles: Record<string, unknown>;
    desktopPrefs?: unknown;
  };
  const store = emptyConfigStore();
  for (const [key, value] of Object.entries(record.profiles)) {
    if (!value || typeof value !== "object") continue;
    const config = parseProfile(value as StoredProfile, safeStorage);
    if (config === null) continue;
    store.profiles[normalizeServerOrigin(config.serverUrl)] = config;
  }
  if (
    record.desktopPrefs &&
    typeof record.desktopPrefs === "object" &&
    !Array.isArray(record.desktopPrefs)
  ) {
    for (const [key, value] of Object.entries(
      record.desktopPrefs as Record<string, unknown>,
    )) {
      if (!key) continue;
      store.desktopPrefs[normalizeServerOrigin(key)] = normalizeDesktopPreferences(value);
    }
  }
  const active = isString(record.activeServerOrigin) ? record.activeServerOrigin : "";
  const activeOrigin = active ? normalizeServerOrigin(active) : "";
  store.activeServerOrigin =
    activeOrigin in store.profiles
      ? activeOrigin
      : (Object.keys(store.profiles)[0] ?? "");
  return store;
}

/** Serialize a multi-profile store (version 2), encrypting every profile. */
export function serializeConfigStore(
  store: ConfigStore,
  safeStorage: SafeStorageLike | null,
): string {
  const profiles: Record<string, StoredProfile> = {};
  for (const [origin, config] of Object.entries(store.profiles)) {
    profiles[origin] = JSON.parse(serializeConfig(config, safeStorage)) as StoredProfile;
  }
  const desktopPrefs: Record<string, DesktopPreferences> = {};
  for (const [origin, prefs] of Object.entries(store.desktopPrefs ?? {})) {
    desktopPrefs[normalizeServerOrigin(origin)] = normalizeDesktopPreferences(prefs);
  }
  return JSON.stringify(
    {
      version: 2,
      activeServerOrigin: store.activeServerOrigin,
      profiles,
      desktopPrefs,
    },
    null,
    2,
  );
}

/** The profile for the active origin, else the first profile, else null. */
export function getActiveConfig(store: ConfigStore): DeviceConfig | null {
  const active = store.profiles[normalizeServerOrigin(store.activeServerOrigin)];
  if (active) return active;
  const first = Object.values(store.profiles)[0];
  return first ?? null;
}

/** Return a new store with `config` saved under its own origin and made active.
 *  Never mutates the input; other servers' profiles are left untouched. */
export function upsertServerProfile(store: ConfigStore, config: DeviceConfig): ConfigStore {
  const origin = normalizeServerOrigin(config.serverUrl);
  return {
    version: 2,
    activeServerOrigin: origin,
    profiles: { ...store.profiles, [origin]: config },
    desktopPrefs: { ...(store.desktopPrefs ?? {}) },
  };
}
