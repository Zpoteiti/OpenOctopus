/**
 * Electron main process — app lifecycle, the secure BrowserWindow that loads
 * the SHARED apps/web build (100% reuse, never a second UI), the tray with
 * the unified octopus mark + connection status dot, the Co-Browser
 * (WebContentsView + CDP + takeover lock), the Device MCP manager and the
 * DeviceBridge wiring of the shared @ovo/device-agent engine, plus the local
 * desktop-control surface (cursor overlay, local confirm, kill-switch).
 *
 * Security baseline (red line): contextIsolation: true, nodeIntegration:
 * false, sandbox: true; the renderer talks only through the preload whitelist.
 */

import {
  app,
  BrowserWindow,
  globalShortcut,
  ipcMain,
  nativeImage,
  safeStorage,
  screen,
  session,
  Tray,
  shell,
} from "electron";
import { chmodSync, existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { hostname } from "node:os";
import { join } from "node:path";

import {
  CommandExecutor,
  DeviceAgent,
  DeviceMcpManager,
  FileExecutor,
  defaultMcpConfigPath,
  type DeviceAgentOptions,
  type DeviceAgentStatus,
} from "@ovo/device-agent";

import { CobrowserManager } from "./cobrowser/cobrowser";
import {
  clearPartitionCookies,
  discoverChromiumProfiles,
  importProfileCookies,
  loadImportedCookieMeta,
  type ElectronCookiesLike,
} from "./cobrowser/cookie-import";
import {
  emptyConfigStore,
  getActiveConfig,
  getDesktopPreferences,
  loadConfigStore,
  normalizeServerOrigin,
  serializeConfigStore,
  upsertDesktopPreferences,
  upsertServerProfile,
  type ConfigStore,
  type DesktopPreferences,
} from "./config-store";
import { createDesktopOAuthSecretStore } from "./oauth-store";
import { LocalConfirmManager } from "./desktop/confirm";
import type { DesktopControllerLike } from "./desktop/controller";
import { KillSwitch } from "./desktop/kill-switch";
import { DesktopControlManager } from "./desktop/manager";
import {
  CursorOverlay,
  type OverlayScreenHelper,
  type OverlayWindowLike,
} from "./desktop/overlay";
import type { ConfirmWindowLike } from "./desktop/confirm";
import {
  isServerUrlAllowed,
  loadSecurityPolicy,
  type SecurityPolicy,
} from "./security-policy";
import { startLocalWebProxy, type LocalWebProxy } from "./web-proxy";
import type {
  CoBrowserState,
  CookieImportClearResult,
  CookieImportDiscoverResult,
  CookieImportRunResult,
  LocalMcpAuthResult,
  LocalMcpListResult,
} from "../shared/ipc-contract";
import { DeviceBridge, type DeviceConfig } from "../device/bridge";
import {
  IPC_CHANNELS,
  type AppState,
  type CoBrowserBounds,
  type CoBrowserStatusEvent,
  type DesktopControlConfigPatch,
  type DesktopControlState,
  type DesktopOverlayStatus,
  type DeviceAutoPairPayload,
  type DeviceProbeServerPayload,
  type DeviceProbeServerResult,
  type DeviceServerInfo,
  type DeviceSetServerUrlPayload,
  type DeviceStatusEvent,
  type LaunchAtLoginState,
} from "../shared/ipc-contract";
import { statusToTrayDot, trayIconPath, trayTooltip } from "./tray-status";

declare const __OVO_DESKTOP_SERVER_URL__: string | undefined;

// Default server URL: runtime `OVO_DESKTOP_SERVER_URL` > build-time
// `OVO_DESKTOP_SERVER_URL` (injected by esbuild) > local loopback dev server.
const DEFAULT_SERVER_URL =
  process.env.OVO_DESKTOP_SERVER_URL?.trim() ||
  (typeof __OVO_DESKTOP_SERVER_URL__ === "string"
    ? __OVO_DESKTOP_SERVER_URL__.trim()
    : "") ||
  "http://127.0.0.1:8090";

type ServerUrlValidation =
  | { ok: true; url: URL; normalizedUrl: string }
  | { ok: false; error: string };

/**
 * Desktop server URL policy: HTTPS anywhere, plain HTTP only for loopback
 * hosts. Rejects embedded credentials, query strings, and hashes.
 */
function validateDesktopServerUrl(raw: string): ServerUrlValidation {
  const trimmed = typeof raw === "string" ? raw.trim() : "";
  if (!trimmed) return { ok: false, error: "invalid_server_url: server URL is required" };
  let url: URL;
  try {
    url = new URL(trimmed);
  } catch {
    return { ok: false, error: "invalid_server_url: could not parse server URL" };
  }
  if (url.username || url.password) {
    return { ok: false, error: "invalid_server_url: credentials are not allowed in the URL" };
  }
  const isLoopback =
    url.hostname === "127.0.0.1" ||
    url.hostname === "localhost" ||
    url.hostname === "::1" ||
    url.hostname === "[::1]";
  if (url.protocol !== "https:" && !(url.protocol === "http:" && isLoopback)) {
    return {
      ok: false,
      error: "insecure_server_url: only https:// or local http:// URLs are allowed",
    };
  }
  if (url.search || url.hash) {
    return { ok: false, error: "invalid_server_url: query strings and hashes are not allowed" };
  }
  const pathname = url.pathname.replace(/\/+$/, "");
  const normalizedUrl = `${url.origin}${pathname === "/" ? "" : pathname}`;
  return { ok: true, url, normalizedUrl };
}

async function probeServerIdentity(
  normalizedUrl: string,
  host: string,
): Promise<DeviceProbeServerResult> {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 8000);
  try {
    const response = await fetch(`${normalizedUrl}/api/v2/server/identity`, {
      method: "GET",
      headers: { Accept: "application/json" },
      signal: controller.signal,
    });
    if (response.status === 404) {
      // Older servers do not expose an Ed25519 identity endpoint.
      return { ok: true, normalizedUrl, host, identitySupported: false };
    }
    if (!response.ok) {
      return {
        ok: false,
        normalizedUrl,
        host,
        error: `server_probe_failed: HTTP ${response.status}`,
      };
    }
    let body: unknown;
    try {
      body = await response.json();
    } catch {
      return {
        ok: false,
        normalizedUrl,
        host,
        error: "invalid_server_identity_response: response was not valid JSON",
      };
    }
    const record =
      body && typeof body === "object" ? (body as Record<string, unknown>) : {};
    const publicKeyB64 =
      typeof record.public_key_b64 === "string" && record.public_key_b64
        ? record.public_key_b64
        : null;
    const fingerprint =
      typeof record.fingerprint === "string" && record.fingerprint
        ? record.fingerprint
        : null;
    if (publicKeyB64 && fingerprint) {
      return {
        ok: true,
        normalizedUrl,
        host,
        publicKeyB64,
        fingerprint,
        identitySupported: true,
      };
    }
    return {
      ok: false,
      normalizedUrl,
      host,
      error: "invalid_server_identity_response: missing public_key_b64 or fingerprint",
    };
  } catch (error) {
    const message =
      error instanceof Error
        ? error.name === "AbortError"
          ? "server probe timed out"
          : error.message
        : String(error);
    return { ok: false, normalizedUrl, host, error: `server_probe_failed: ${message}` };
  } finally {
    clearTimeout(timeout);
  }
}

// ---------------------------------------------------------------------------
// Web UI resolution: the SAME React build (apps/web/dist) that the standalone
// web client uses. Dev repo layout first, then packaged resources.
// ---------------------------------------------------------------------------

function resolveWebDist(): string {
  const candidates = [
    process.env.OVO_DESKTOP_WEB_DIST ?? "",
    join(app.getAppPath(), "..", "web", "dist"), // dev: apps/desktop -> apps/web/dist
    join(app.getAppPath(), "web-dist"), // packaged extra resource
    join(process.resourcesPath ?? "", "web-dist"), // packaged resources dir
  ];
  for (const candidate of candidates) {
    if (candidate && existsSync(join(candidate, "index.html"))) return candidate;
  }
  return candidates[candidates.length - 1] ?? "";
}

function resolveTrayIcon(state: ReturnType<typeof statusToTrayDot>): string {
  const candidates = [
    join(app.getAppPath(), "assets", trayIconPath(state)),
    join(process.resourcesPath ?? "", "assets", trayIconPath(state)),
    join(app.getAppPath(), "..", "..", "assets", "ovo-mark.png"),
  ];
  for (const candidate of candidates) {
    if (candidate && existsSync(candidate)) return candidate;
  }
  return "";
}

// ---------------------------------------------------------------------------
// Configuration persistence (userData).
// ---------------------------------------------------------------------------

function configPath(): string {
  return join(app.getPath("userData"), "ovo-desktop-config.json");
}

function activeServerConfigPath(): string {
  return join(app.getPath("userData"), "active-server.json");
}

function loadPersistedActiveServerUrl(): string | null {
  try {
    const raw = readFileSync(activeServerConfigPath(), "utf-8");
    const parsed = JSON.parse(raw) as { serverUrl?: unknown };
    if (typeof parsed?.serverUrl === "string") {
      const validated = validateDesktopServerUrl(parsed.serverUrl);
      if (validated.ok) return validated.normalizedUrl;
    }
  } catch {
    // Missing or invalid file — fall back to the saved device config.
  }
  return null;
}

function persistActiveServerUrl(serverUrl: string): void {
  try {
    mkdirSync(join(app.getPath("userData")), { recursive: true });
    writeFileSync(
      activeServerConfigPath(),
      JSON.stringify({ serverUrl }, null, 2),
      "utf-8",
    );
  } catch {
    // Best effort: the in-memory active server still applies for this session.
  }
}

function readConfigStore(): ConfigStore {
  try {
    const raw = readFileSync(configPath(), "utf-8");
    return loadConfigStore(raw, safeStorage);
  } catch {
    return emptyConfigStore();
  }
}

function isSafeExternalUrl(rawUrl: string): boolean {
  try {
    const parsed = new URL(rawUrl);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

function writeConfigStore(store: ConfigStore): void {
  mkdirSync(join(app.getPath("userData")), { recursive: true });
  const target = configPath();
  const tmp = `${target}.tmp.${process.pid}`;
  writeFileSync(tmp, serializeConfigStore(store, safeStorage), { encoding: "utf-8", mode: 0o600 });
  try {
    chmodSync(tmp, 0o600);
  } catch {
    // Windows ignores POSIX chmod
  }
  renameSync(tmp, target);
}

function loadProfileForUrl(serverUrl: string): DeviceConfig | null {
  const store = readConfigStore();
  return store.profiles[normalizeServerOrigin(serverUrl)] ?? null;
}

function loadConfig(): DeviceConfig | null {
  const store = readConfigStore();
  if (activeServerUrl) {
    const origin = normalizeServerOrigin(activeServerUrl);
    if (origin in store.profiles) return store.profiles[origin] ?? null;
  }
  return getActiveConfig(store);
}

function saveConfig(config: DeviceConfig): void {
  const next = upsertServerProfile(readConfigStore(), config);
  writeConfigStore(next);
}

function clearConfig(): void {
  const store = readConfigStore();
  const origin = normalizeServerOrigin(activeServerUrl || store.activeServerOrigin);
  if (origin && origin in store.profiles) {
    delete store.profiles[origin];
  }
  const remaining = Object.keys(store.profiles);
  if (remaining.length === 0) {
    try {
      rmSync(configPath(), { force: true });
    } catch {
      // best effort
    }
    return;
  }
  store.activeServerOrigin = remaining[0] ?? "";
  writeConfigStore(store);
}

function createDeviceBridge(): DeviceBridge {
  return new DeviceBridge({
    agentFactory: (
      options: DeviceAgentOptions,
      onStatus: (status: DeviceAgentStatus, detail?: string) => void,
    ) => {
      return new DeviceAgent({
        ...options,
        onStatusChange: onStatus,
        browserHandler: cobrowser ?? undefined,
        mcpManager: mcpManager ?? undefined,
      });
    },
    loadConfig: () => loadProfileForUrl(activeServerUrl),
    saveConfig,
    clearConfig,
    requireServerIdentity: securityPolicy.requireServerIdentity,
    onStatus: (status, detail) => applyTrayStatus(status, detail),
    desktopControl: desktopManager?.getControllerHooks(),
  });
}

// ---------------------------------------------------------------------------
// Desktop-control preferences (per server profile, persisted in config store).
// ---------------------------------------------------------------------------

function desktopPrefsOrigin(): string {
  return normalizeServerOrigin(activeServerUrl || DEFAULT_SERVER_URL);
}

function loadDesktopPrefs(): DesktopPreferences {
  return getDesktopPreferences(readConfigStore(), desktopPrefsOrigin());
}

function saveDesktopPrefs(preferences: DesktopPreferences): void {
  const store = readConfigStore();
  const next = upsertDesktopPreferences(store, desktopPrefsOrigin(), preferences);
  writeConfigStore(next);
}

// ---------------------------------------------------------------------------
// Window + tray + IPC.
// ---------------------------------------------------------------------------

let mainWindow: BrowserWindow | null = null;
let tray: Tray | null = null;
let bridge: DeviceBridge | null = null;
let cobrowser: CobrowserManager | null = null;
let mcpManager: DeviceMcpManager | null = null;
let localProxy: LocalWebProxy | null = null;
let desktopManager: DesktopControlManager | null = null;
let activeServerUrl: string = DEFAULT_SERVER_URL;
let deviceLastError: string | null = null;
let securityPolicy: SecurityPolicy = {};

function serverInfoOut(): DeviceServerInfo {
  const snapshot = bridge?.getSnapshot();
  const profile = loadProfileForUrl(activeServerUrl);
  return {
    serverUrl: activeServerUrl || snapshot?.serverUrl || DEFAULT_SERVER_URL,
    defaultServerUrl: securityPolicy.lockedServerUrl ?? DEFAULT_SERVER_URL,
    lockedServerUrl: securityPolicy.lockedServerUrl ?? null,
    pinnedFingerprint: snapshot?.serverFingerprint ?? profile?.serverFingerprint ?? null,
    status: snapshot?.status ?? "idle",
    paired: snapshot?.paired ?? false,
    deviceName: snapshot?.deviceName ?? null,
    deviceId: snapshot?.deviceId ?? null,
    lastError: snapshot?.lastError ?? deviceLastError,
  };
}

function cobrowserCookies(): ElectronCookiesLike {
  return session.fromPartition("persist:ovo-cobrowser-default")
    .cookies as unknown as ElectronCookiesLike;
}

function cobrowserImportMetadataPath(): string {
  return join(app.getPath("userData"), "ovo-cobrowser-imports.json");
}

function pushCoBrowserStatus(): void {
  if (!cobrowser || !mainWindow) return;
  const state = cobrowser.getState();
  const event: CoBrowserStatusEvent = {
    visible: state.visible,
    widthPercent: state.widthPercent,
    takeover: state.takeover,
    takeoverReason: state.takeoverReason ?? null,
    takeoverDetail: state.takeoverDetail ?? null,
    agentLabel: state.agentLabel ?? null,
    tabs: state.tabs,
    inspectActive: state.inspectActive ?? false,
  };
  mainWindow.webContents.send(IPC_CHANNELS.cobrowserStatusChanged, event);
}

function coBrowserStateOut(): CoBrowserState {
  if (cobrowser) return cobrowser.getState();
  return {
    visible: false,
    widthPercent: 40,
    takeover: "cooperative",
    takeoverReason: null,
    takeoverDetail: null,
    agentLabel: null,
    tabs: [],
    inspectActive: false,
  };
}

function mcpListSnapshot(): LocalMcpListResult {
  if (mcpManager) return mcpManager.listLocalServers();
  return { configPath: defaultMcpConfigPath(), warnings: [], servers: [] };
}

function createWindow(): void {
  mainWindow = new BrowserWindow({
    width: 1440,
    height: 900,
    minWidth: 900,
    minHeight: 600,
    title: "OpenOctopus",
    icon: resolveTrayIcon("idle"),
    autoHideMenuBar: true,
    webPreferences: {
      preload: join(__dirname, "preload.cjs"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: false,
    },
  });

  // Linux / Windows: no native menu bar (Alt toggling included); DevTools
  // shortcuts keep working. macOS keeps the system menu bar.
  if (process.platform !== "darwin") {
    mainWindow.setMenuBarVisibility(false);
  }

  // External links open in the system browser — never inside the shell.
  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (isSafeExternalUrl(url)) {
      void shell.openExternal(url);
    }
    return { action: "deny" };
  });

  const webDist = resolveWebDist();
  if (localProxy) {
    void mainWindow.loadURL(localProxy.url).catch(() => {
      if (mainWindow) void mainWindow.loadFile(join(webDist, "index.html"));
    });
  } else {
    void mainWindow.loadFile(join(webDist, "index.html"));
  }

  mainWindow.on("closed", () => {
    mainWindow = null;
  });

  // The co-browser panel attaches to every window (right-side split).
  if (cobrowser) cobrowser.attach(mainWindow);
}

function applyTrayStatus(status: DeviceAgentStatus, detail?: string): void {
  if (status === "error") {
    deviceLastError = detail ?? "device_error";
  } else if (status === "online") {
    deviceLastError = null;
  }
  if (!tray) return;
  const dot = statusToTrayDot(status);
  const iconPath = resolveTrayIcon(dot);
  if (iconPath) {
    const image = nativeImage.createFromPath(iconPath);
    if (!image.isEmpty()) tray.setImage(image);
  }
  tray.setToolTip(trayTooltip(status, bridge?.getSnapshot().deviceName));
  const event: DeviceStatusEvent = {
    status,
    detail,
    deviceName: bridge?.getSnapshot().deviceName ?? null,
  };
  mainWindow?.webContents.send(IPC_CHANNELS.deviceStatusChanged, event);
}

function pushDesktopControlState(state: DesktopControlState): void {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  mainWindow.webContents.send(IPC_CHANNELS.desktopControlStateChanged, state);
}

function registerIpc(): void {
  ipcMain.handle(IPC_CHANNELS.appGetInfo, (): AppState => ({
    version: app.getVersion(),
    platform: process.platform,
    webDist: resolveWebDist(),
  }));

  ipcMain.handle(IPC_CHANNELS.appGetLaunchAtLogin, (): LaunchAtLoginState => ({
    enabled: app.getLoginItemSettings().openAtLogin,
  }));

  ipcMain.handle(
    IPC_CHANNELS.appSetLaunchAtLogin,
    (_event, payload: LaunchAtLoginState): LaunchAtLoginState => {
      app.setLoginItemSettings({ openAtLogin: Boolean(payload.enabled) });
      return { enabled: Boolean(payload.enabled) };
    },
  );

  ipcMain.handle(IPC_CHANNELS.deviceGetState, () => bridge?.getSnapshot() ?? null);

  ipcMain.handle(IPC_CHANNELS.deviceGetServerInfo, (): DeviceServerInfo => serverInfoOut());

  ipcMain.handle(
    IPC_CHANNELS.deviceProbeServer,
    async (_event, payload: DeviceProbeServerPayload | string): Promise<DeviceProbeServerResult> => {
      const raw = typeof payload === "string" ? payload : payload?.serverUrl ?? "";
      const validation = validateDesktopServerUrl(raw);
      if (!validation.ok) {
        let host = "";
        let normalizedUrl = typeof raw === "string" ? raw.trim() : "";
        try {
          const parsed = new URL(normalizedUrl);
          host = parsed.host;
          normalizedUrl = `${parsed.origin}${parsed.pathname.replace(/\/+$/, "")}`;
        } catch {
          // Keep the raw input when it cannot be parsed.
        }
        return { ok: false, normalizedUrl, host, error: validation.error };
      }
      return probeServerIdentity(validation.normalizedUrl, validation.url.host);
    },
  );

  ipcMain.handle(
    IPC_CHANNELS.deviceSetServerUrl,
    async (
      _event,
      payload: DeviceSetServerUrlPayload | string,
    ): Promise<DeviceServerInfo> => {
      const raw = typeof payload === "string" ? payload : payload?.serverUrl ?? "";
      const validation = validateDesktopServerUrl(raw);
      if (!validation.ok) {
        deviceLastError = validation.error;
        return serverInfoOut();
      }
      const normalizedUrl = validation.normalizedUrl;
      if (!isServerUrlAllowed(securityPolicy, normalizedUrl)) {
        deviceLastError = "server_policy_locked: server URL is locked by managed policy";
        return serverInfoOut();
      }
      activeServerUrl = normalizedUrl;
      persistActiveServerUrl(normalizedUrl);
      deviceLastError = null;
      const store = readConfigStore();
      const targetOrigin = normalizeServerOrigin(normalizedUrl);
      if (targetOrigin in store.profiles) {
        store.activeServerOrigin = targetOrigin;
        writeConfigStore(store);
      }
      desktopManager?.reloadPreferences();
      if (bridge) {
        bridge.stop();
        // Rebuild the bridge for the target server origin so Server A's saved
        // profile stays intact on disk while Server B loads only its own.
        bridge = createDeviceBridge();
        void bridge.startIfConfigured();
      }
      return serverInfoOut();
    },
  );

  ipcMain.handle(
    IPC_CHANNELS.deviceAutoPair,
    async (_event, payload: DeviceAutoPairPayload) => {
      const validation = validateDesktopServerUrl(String(payload?.serverUrl ?? ""));
      if (!validation.ok) {
        deviceLastError = validation.error;
        throw new Error(validation.error);
      }
      const normalizedUrl = validation.normalizedUrl;
      if (!isServerUrlAllowed(securityPolicy, normalizedUrl)) {
        const err = "server_policy_locked: server URL is locked by managed policy";
        deviceLastError = err;
        throw new Error(err);
      }
      activeServerUrl = normalizedUrl;
      persistActiveServerUrl(normalizedUrl);
      if (!bridge) return null;
      const requestedName =
        typeof payload?.deviceName === "string" ? payload.deviceName.trim() : "";
      const deviceName = requestedName || hostname() || "OpenOctopus Desktop";
      const fileRoot = process.env.OVO_DESKTOP_FILE_ROOT ?? process.cwd();
      await bridge.pair(
        String(payload?.pairingCode ?? ""),
        normalizedUrl,
        String(payload?.token ?? ""),
        deviceName,
        fileRoot,
      );
      deviceLastError = null;
      return bridge.getSnapshot();
    },
  );

  ipcMain.handle(
    IPC_CHANNELS.devicePair,
    async (_event, payload: { code: string }) => {
      if (!bridge) return { ok: false, error: "bridge unavailable" };
      const snapshot = bridge.getSnapshot();
      try {
        await bridge.pair(
          payload.code,
          snapshot.serverUrl ?? activeServerUrl,
          process.env.OVO_DESKTOP_TOKEN ?? "",
          process.env.OVO_DESKTOP_DEVICE_NAME ?? "ovo-desktop",
          process.env.OVO_DESKTOP_FILE_ROOT ?? process.cwd(),
        );
        return { ok: true };
      } catch (error) {
        return { ok: false, error: error instanceof Error ? error.message : String(error) };
      }
    },
  );

  ipcMain.handle(IPC_CHANNELS.deviceUnpair, async () => {
    await bridge?.unpair();
    return { ok: true };
  });

  ipcMain.handle(
    IPC_CHANNELS.deviceSetServer,
    async (_event, payload: { serverUrl: string; token: string }) => {
      try {
        const checked = validateDesktopServerUrl(payload.serverUrl);
        if (!checked.ok) {
          return { ok: false, error: checked.error };
        }
        if (!isServerUrlAllowed(securityPolicy, checked.normalizedUrl)) {
          return { ok: false, error: "Server URL is blocked by enterprise security policy." };
        }
        await bridge?.setServer(checked.normalizedUrl, payload.token);
        return { ok: true };
      } catch (error) {
        return { ok: false, error: error instanceof Error ? error.message : String(error) };
      }
    },
  );

  // -- Local desktop control (overlay, local confirm, kill-switch) -----------------

  ipcMain.handle(IPC_CHANNELS.desktopControlGetState, (): DesktopControlState | null => {
    return desktopManager?.getState() ?? null;
  });

  ipcMain.handle(
    IPC_CHANNELS.desktopControlSetConfig,
    (_event, patch: DesktopControlConfigPatch): DesktopControlState | null => {
      return desktopManager?.setConfig(patch ?? {}) ?? null;
    },
  );

  ipcMain.handle(IPC_CHANNELS.desktopControlStop, (): DesktopControlState | null => {
    return desktopManager?.stop("stopped_by_user") ?? null;
  });

  ipcMain.handle(
    IPC_CHANNELS.desktopControlShowOverlay,
    (_event, status?: DesktopOverlayStatus | string): void => {
      desktopManager?.showOverlay(status);
    },
  );

  ipcMain.handle(IPC_CHANNELS.desktopControlHideOverlay, (): void => {
    desktopManager?.hideOverlay();
  });

  // -- Co-Browser -------------------------------------------------------------------

  ipcMain.handle(IPC_CHANNELS.cobrowserGetState, () => coBrowserStateOut());

  ipcMain.handle(IPC_CHANNELS.cobrowserTakeover, () => {
    cobrowser?.takeover("manual");
    pushCoBrowserStatus();
    return coBrowserStateOut();
  });

  ipcMain.handle(IPC_CHANNELS.cobrowserHandBack, () => {
    cobrowser?.handBack();
    pushCoBrowserStatus();
    return coBrowserStateOut();
  });

  ipcMain.handle(IPC_CHANNELS.cobrowserSetVisible, (_event, payload: { visible: boolean }) => {
    cobrowser?.setVisible(Boolean(payload.visible));
    pushCoBrowserStatus();
    return coBrowserStateOut();
  });

  ipcMain.handle(IPC_CHANNELS.cobrowserSetWidth, (_event, payload: { widthPercent: number }) => {
    cobrowser?.setWidthPercent(Number(payload.widthPercent));
    pushCoBrowserStatus();
    return coBrowserStateOut();
  });

  ipcMain.handle(
    IPC_CHANNELS.cobrowserSetBounds,
    (_event, payload: { bounds?: CoBrowserBounds | null }) => {
      const raw = payload?.bounds;
      if (raw && typeof raw === "object") {
        cobrowser?.setViewportBounds({
          x: Number(raw.x ?? 0),
          y: Number(raw.y ?? 0),
          width: Number(raw.width ?? 0),
          height: Number(raw.height ?? 0),
        });
      } else {
        cobrowser?.setViewportBounds(null);
      }
      return coBrowserStateOut();
    },
  );

  ipcMain.handle(IPC_CHANNELS.cobrowserNavigate, async (_event, payload: { url?: string }) => {
    try {
      await cobrowser?.navigateTab(String(payload?.url ?? ""));
    } catch {
      // Invalid URLs are rejected by the manager; state remains unchanged.
    }
    pushCoBrowserStatus();
    return coBrowserStateOut();
  });

  ipcMain.handle(IPC_CHANNELS.cobrowserGoBack, () => {
    cobrowser?.goBack();
    pushCoBrowserStatus();
    return coBrowserStateOut();
  });

  ipcMain.handle(IPC_CHANNELS.cobrowserGoForward, () => {
    cobrowser?.goForward();
    pushCoBrowserStatus();
    return coBrowserStateOut();
  });

  ipcMain.handle(IPC_CHANNELS.cobrowserReload, () => {
    cobrowser?.reload();
    pushCoBrowserStatus();
    return coBrowserStateOut();
  });

  ipcMain.handle(IPC_CHANNELS.cobrowserTabOpen, async (_event, payload: { url?: string }) => {
    if (cobrowser) {
      const activeId = cobrowser.getTabs().find((tab) => tab.active)?.id;
      await cobrowser.newTab(payload?.url || "about:blank", activeId).catch(() => undefined);
    }
    pushCoBrowserStatus();
    return coBrowserStateOut();
  });

  ipcMain.handle(IPC_CHANNELS.cobrowserTabActivate, (_event, payload: { tabId?: string }) => {
    cobrowser?.activateTab(String(payload?.tabId ?? ""));
    pushCoBrowserStatus();
    return coBrowserStateOut();
  });

  ipcMain.handle(IPC_CHANNELS.cobrowserTabClose, (_event, payload: { tabId?: string }) => {
    cobrowser?.closeTab(String(payload?.tabId ?? ""));
    pushCoBrowserStatus();
    return coBrowserStateOut();
  });

  ipcMain.handle(IPC_CHANNELS.cobrowserOpenExternal, () => {
    cobrowser?.openInSystemBrowser();
    return coBrowserStateOut();
  });

  ipcMain.handle(
    IPC_CHANNELS.cobrowserSendContext,
    async (_event, payload: { kind?: string; selectedText?: string }) => {
      const kind = payload?.kind === "selection" ? "selection" : "page";
      const selectedText =
        typeof payload?.selectedText === "string" ? payload.selectedText : undefined;
      const ok = (await cobrowser?.sendActiveContextToChat(kind, selectedText)) ?? false;
      return Boolean(ok);
    },
  );

  ipcMain.handle(IPC_CHANNELS.cobrowserInspectStart, async () => {
    try {
      await cobrowser?.startInspect();
    } catch {
      // No active tab or the debugger is unavailable: state stays unchanged.
    }
    pushCoBrowserStatus();
    return coBrowserStateOut();
  });

  ipcMain.handle(IPC_CHANNELS.cobrowserInspectCancel, async () => {
    await cobrowser?.cancelInspect();
    pushCoBrowserStatus();
    return coBrowserStateOut();
  });

  ipcMain.handle(IPC_CHANNELS.cobrowserInspectClear, async () => {
    await cobrowser?.clearInspectHighlight();
    return { ok: true };
  });

  // -- Selective local Chrome/Chromium cookie import -----------------------------

  ipcMain.handle(
    IPC_CHANNELS.cobrowserImportDiscover,
    (): CookieImportDiscoverResult => {
      const imported = loadImportedCookieMeta(cobrowserImportMetadataPath());
      try {
        return { profiles: discoverChromiumProfiles(), imported };
      } catch {
        return { profiles: [], imported };
      }
    },
  );

  ipcMain.handle(
    IPC_CHANNELS.cobrowserImportCookies,
    async (
      _event,
      payload: { profileId?: string; domains?: string[]; consent?: boolean },
    ): Promise<CookieImportRunResult> => {
      return importProfileCookies({
        profileId: typeof payload?.profileId === "string" ? payload.profileId : "",
        domains: Array.isArray(payload?.domains)
          ? payload.domains.filter((item): item is string => typeof item === "string")
          : [],
        consent: payload?.consent === true,
        cookies: cobrowserCookies(),
        metadataPath: cobrowserImportMetadataPath(),
      });
    },
  );

  ipcMain.handle(
    IPC_CHANNELS.cobrowserImportClear,
    async (
      _event,
      payload: { scope?: string },
    ): Promise<CookieImportClearResult> => {
      return clearPartitionCookies({
        scope: payload?.scope === "all" ? "all" : "imported",
        cookies: cobrowserCookies(),
        metadataPath: cobrowserImportMetadataPath(),
      });
    },
  );

  // -- Local Device MCP (`~/.openoctopus/mcp.json`) ------------------------------

  ipcMain.handle(IPC_CHANNELS.mcpList, (): LocalMcpListResult => mcpListSnapshot());

  ipcMain.handle(IPC_CHANNELS.mcpReload, async (): Promise<LocalMcpListResult> => {
    if (mcpManager) {
      await mcpManager.loadFromConfig().catch(() => undefined);
    }
    return mcpListSnapshot();
  });

  ipcMain.handle(
    IPC_CHANNELS.mcpAuth,
    async (_event, payload: { name?: string }): Promise<LocalMcpAuthResult> => {
      if (!mcpManager) {
        return { ok: false, status: "error", error: "device MCP manager unavailable" };
      }
      const name = typeof payload?.name === "string" ? payload.name : "";
      if (!name) {
        return { ok: false, status: "error", error: "server name is required" };
      }
      try {
        return await mcpManager.authorizeServer(name);
      } catch (error) {
        return {
          ok: false,
          status: "error",
          error: error instanceof Error ? error.message : String(error),
        };
      }
    },
  );
}

function createTray(): void {
  const iconPath = resolveTrayIcon("idle");
  if (!iconPath) return;
  const image = nativeImage.createFromPath(iconPath);
  tray = new Tray(image);
  tray.setToolTip("OpenOctopus device idle");
  tray.on("click", () => {
    if (mainWindow) {
      mainWindow.show();
      mainWindow.focus();
    } else {
      createWindow();
    }
  });
}

// ---------------------------------------------------------------------------
// Single-instance lock: a second launch focuses the running window instead of
// spawning a duplicate (Windows / macOS / Linux).
// ---------------------------------------------------------------------------

const gotTheLock = app.requestSingleInstanceLock();
if (!gotTheLock) {
  app.quit();
} else {
  app.on("second-instance", () => {
    if (mainWindow) {
      if (mainWindow.isMinimized()) mainWindow.restore();
      mainWindow.show();
      mainWindow.focus();
    } else {
      createWindow();
    }
  });

  void app.whenReady().then(async () => {
    securityPolicy = loadSecurityPolicy();
    if (securityPolicy.lockedServerUrl) {
      activeServerUrl = securityPolicy.lockedServerUrl;
    } else {
      const persistedServerUrl = loadPersistedActiveServerUrl();
      const configuredServerUrl = loadConfig()?.serverUrl ?? null;
      if (persistedServerUrl) {
        activeServerUrl = persistedServerUrl;
      } else if (configuredServerUrl) {
        const validated = validateDesktopServerUrl(configuredServerUrl);
        activeServerUrl = validated.ok ? validated.normalizedUrl : DEFAULT_SERVER_URL;
      } else {
        activeServerUrl = DEFAULT_SERVER_URL;
      }
    }

    // Local loopback web proxy: serves apps/web/dist and reverse-proxies
    // /api/*, /health, /ready to the configured OvO server (SSE-friendly).
    try {
      localProxy = await startLocalWebProxy({
        webDistDir: resolveWebDist(),
        getTargetServerUrl: () => activeServerUrl,
      });
    } catch {
      localProxy = null;
    }

    // Co-Browser: persistent cookie partition + CDP + takeover lock.
    cobrowser = new CobrowserManager({
      profile: "default",
      onStateChange: () => pushCoBrowserStatus(),
      onContextToChat: (ctx) => {
        mainWindow?.webContents.send(IPC_CHANNELS.cobrowserContextToChat, ctx);
      },
      onElementPicked: (element) => {
        mainWindow?.webContents.send(IPC_CHANNELS.cobrowserElementPicked, element);
      },
      openExternalUrl: (url) => {
        if (!isSafeExternalUrl(url)) return;
        void shell.openExternal(url).catch(() => undefined);
      },
    });

    // Local desktop control: click-through cursor overlay, local confirm
    // dialog, dormant kill-switch and the state manager wiring.
    const desktopOverlay = new CursorOverlay({
      createWindow: (options) =>
        new BrowserWindow(options) as unknown as OverlayWindowLike,
      screen: {
        getCursorScreenPoint: () => screen.getCursorScreenPoint(),
        getDisplayBounds: (point) =>
          screen.getDisplayNearestPoint(point).bounds,
      } satisfies OverlayScreenHelper,
    });
    const confirmManager = new LocalConfirmManager({
      createWindow: (options) =>
        new BrowserWindow(options) as unknown as ConfirmWindowLike,
    });
    const killSwitch = new KillSwitch({
      globalShortcut: {
        register: (accelerator, callback) =>
          globalShortcut.register(accelerator, callback),
        unregister: (accelerator) => globalShortcut.unregister(accelerator),
        unregisterAll: () => globalShortcut.unregisterAll(),
      },
      getCursorPoint: () => screen.getCursorScreenPoint(),
    });
    desktopManager = new DesktopControlManager({
      policy: securityPolicy,
      loadPreferences: () => loadDesktopPrefs(),
      savePreferences: (preferences) => saveDesktopPrefs(preferences),
      overlay: desktopOverlay,
      confirm: confirmManager,
      killSwitch,
      onStateChange: (state) => pushDesktopControlState(state),
    });

    // Device MCP manager: native device tools + local `mcp.json` servers with
    // safeStorage-backed OAuth token persistence.
    const fileRoot = process.env.OVO_DESKTOP_FILE_ROOT ?? process.cwd();
    const oauthTokensPath = join(app.getPath("userData"), "ovo-mcp-oauth.json");
    const initialDesktopState = desktopManager.getState();
    mcpManager = new DeviceMcpManager({
      fileExecutor: new FileExecutor(fileRoot),
      commandExecutor: new CommandExecutor(fileRoot),
      browserHandler: cobrowser,
      allowScreen: initialDesktopState.allowScreen,
      allowInput: initialDesktopState.allowInput,
      gameGuardEnabled: initialDesktopState.gameGuardEnabled,
      confirmExecLocally: initialDesktopState.confirmExecLocally,
      mcpConfigPath: defaultMcpConfigPath(),
      oauthSecretStore: createDesktopOAuthSecretStore(safeStorage, oauthTokensPath),
      openExternalUrl: (url) => {
        if (isSafeExternalUrl(url)) {
          void shell.openExternal(url);
        }
      },
    });
    const realDesktopController = mcpManager.getDesktopController();
    const controllerAdapter: DesktopControllerLike = {
      configure: (cfg) => {
        realDesktopController.configure({
          allowScreen: cfg.allowScreen,
          allowInput: cfg.allowInput,
          gameGuardEnabled: cfg.gameGuardEnabled,
          confirmExecLocally: cfg.confirmExecLocally,
          confirmCallback: cfg.confirmCallback
            ? async (req) => {
                const res = await cfg.confirmCallback!({
                  toolName: req.tool,
                  targetWindow: req.target ?? null,
                  arguments: {
                    ...(req.action ? { action: req.action } : {}),
                    ...(req.keys ? { keys: req.keys } : {}),
                    ...(req.label ? { label: req.label } : {}),
                    ...(req.target ? { target: req.target } : {}),
                  },
                });
                return res.approved;
              }
            : null,
          onStatus: cfg.onStatus
            ? (status) => {
                // Keep the kill-switch dormant when idle; only propagate human
                // or game pauses until DesktopController emits explicit running state.
                cfg.onStatus!({
                  active: false,
                  pausedByHuman: status.pausedByHuman,
                  pausedReason: status.reason ?? null,
                });
              }
            : null,
        });
      },
      setAllowScreen: (allow) => realDesktopController.updateCapabilities({ allowScreen: allow }),
      setAllowInput: (allow) => realDesktopController.updateCapabilities({ allowInput: allow }),
      stop: () => realDesktopController.pauseByHuman("stopped_by_user"),
    };
    desktopManager.setController(controllerAdapter);

    createWindow();
    createTray();
    registerIpc();

    if (mcpManager) {
      void mcpManager.loadFromConfig().catch(() => undefined);
    }

    bridge = createDeviceBridge();
    void bridge.startIfConfigured();

    app.on("activate", () => {
      if (BrowserWindow.getAllWindows().length === 0) createWindow();
    });
  });

  app.on("window-all-closed", () => {
    // Tray keeps the app alive (常驻云端大脑 on the desktop); no-op by design.
  });

  app.on("before-quit", () => {
    bridge?.stop();
    desktopManager?.destroy();
    desktopManager = null;
    void mcpManager?.closeAll().catch(() => undefined);
    cobrowser?.detach();
    void localProxy?.close().catch(() => undefined);
    localProxy = null;
  });
}