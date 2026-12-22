/**
 * Electron main process — app lifecycle, the secure BrowserWindow that loads
 * the SHARED apps/web build (100% reuse, never a second UI), the tray with
 * the unified octopus mark + connection status dot, the Co-Browser
 * (WebContentsView + CDP + takeover lock), the Device MCP manager (Freefall
 * mount point) and the DeviceBridge wiring of the shared @ovo/device-agent
 * engine.
 *
 * Security baseline (red line): contextIsolation: true, nodeIntegration:
 * false, sandbox: true; the renderer talks only through the preload whitelist.
 */

import { app, BrowserWindow, ipcMain, nativeImage, safeStorage, session, Tray, shell } from "electron";
import { spawn } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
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
import { parseConfig, serializeConfig } from "./config-store";
import { createDesktopOAuthSecretStore } from "./oauth-store";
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
  detectFreefallEnvironment,
  type EnvironmentProbe,
  type FreefallEnvironment,
} from "./freefall/detect";
import {
  FREEFALL_CHILD_NAME,
  mountFreefall,
  restoreFreefallMount,
  unmountFreefall,
  type FreefallConfig,
} from "./freefall/mount";
import {
  IPC_CHANNELS,
  type AppState,
  type CoBrowserBounds,
  type CoBrowserStatusEvent,
  type DeviceStatusEvent,
  type FreefallStatus,
  type LaunchAtLoginState,
} from "../shared/ipc-contract";
import { statusToTrayDot, trayIconPath, trayTooltip } from "./tray-status";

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

function freefallConfigPath(): string {
  return join(app.getPath("userData"), "ovo-freefall-config.json");
}

function loadConfig(): DeviceConfig | null {
  try {
    const raw = readFileSync(configPath(), "utf-8");
    return parseConfig(raw, safeStorage);
  } catch {
    return null;
  }
}

function saveConfig(config: DeviceConfig): void {
  mkdirSync(join(app.getPath("userData")), { recursive: true });
  writeFileSync(configPath(), serializeConfig(config, safeStorage), "utf-8");
}

function clearConfig(): void {
  try {
    rmSync(configPath(), { force: true });
  } catch {
    // best effort
  }
}

function loadFreefallConfig(): FreefallConfig | null {
  try {
    return JSON.parse(readFileSync(freefallConfigPath(), "utf-8")) as FreefallConfig;
  } catch {
    return null;
  }
}

function saveFreefallConfig(config: FreefallConfig): void {
  mkdirSync(join(app.getPath("userData")), { recursive: true });
  writeFileSync(freefallConfigPath(), JSON.stringify(config, null, 2), "utf-8");
}

// ---------------------------------------------------------------------------
// Freefall environment probe (pure child_process; injectable in tests).
// ---------------------------------------------------------------------------

function runCapture(command: string, args: string[]): Promise<string | null> {
  return new Promise((resolve) => {
    const child = spawn(command, args, { timeout: 8000 });
    let output = "";
    child.stdout.on("data", (chunk: Buffer) => {
      output += chunk.toString("utf-8");
    });
    child.on("close", (code) => resolve(code === 0 ? output.trim() : null));
    child.on("error", () => resolve(null));
  });
}

const systemProbe: EnvironmentProbe = {
  which: async (binary: string) => {
    const finder = process.platform === "win32" ? "where" : "which";
    const output = await runCapture(finder, [binary]);
    return output ? (output.split("\n")[0] ?? null) : null;
  },
  capture: runCapture,
};

// ---------------------------------------------------------------------------
// Window + tray + IPC.
// ---------------------------------------------------------------------------

let mainWindow: BrowserWindow | null = null;
let tray: Tray | null = null;
let bridge: DeviceBridge | null = null;
let cobrowser: CobrowserManager | null = null;
let mcpManager: DeviceMcpManager | null = null;
let localProxy: LocalWebProxy | null = null;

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
    void shell.openExternal(url);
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

function freefallStatusOut(environment: FreefallEnvironment | null): FreefallStatus {
  return {
    environment: environment
      ? {
          freefall: environment.freefall.available,
          uv: environment.uv.available,
          python: environment.python.available,
          strategy: environment.strategy,
          guidance: environment.guidance,
        }
      : null,
    mounted: mcpManager?.listMountedChildren().includes(FREEFALL_CHILD_NAME) ?? false,
    command: loadFreefallConfig()?.command ?? null,
    tools: [],
  };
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

  ipcMain.handle(
    IPC_CHANNELS.devicePair,
    async (_event, payload: { code: string }) => {
      if (!bridge) return { ok: false, error: "bridge unavailable" };
      const snapshot = bridge.getSnapshot();
      try {
        await bridge.pair(
          payload.code,
          snapshot.serverUrl ??
            process.env.OVO_DESKTOP_SERVER_URL ??
            "https://openoctopus.yzzyc.workers.dev",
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
        await bridge?.setServer(payload.serverUrl, payload.token);
        return { ok: true };
      } catch (error) {
        return { ok: false, error: error instanceof Error ? error.message : String(error) };
      }
    },
  );

  // -- Freefall one-click guidance -------------------------------------------------

  ipcMain.handle(IPC_CHANNELS.freefallDetect, async () => {
    const environment = await detectFreefallEnvironment(systemProbe);
    return freefallStatusOut(environment);
  });

  ipcMain.handle(IPC_CHANNELS.freefallMount, async () => {
    if (!mcpManager) return { ok: false, error: "device MCP manager unavailable" };
    const result = await mountFreefall({
      manager: mcpManager,
      probe: systemProbe,
      loadConfig: loadFreefallConfig,
      saveConfig: saveFreefallConfig,
    });
    const environment = await detectFreefallEnvironment(systemProbe);
    const status = freefallStatusOut(environment);
    return { ...status, ok: result.mounted, error: result.error };
  });

  ipcMain.handle(IPC_CHANNELS.freefallUnmount, async () => {
    if (!mcpManager) return { ok: false };
    unmountFreefall({
      manager: mcpManager,
      probe: systemProbe,
      loadConfig: loadFreefallConfig,
      saveConfig: saveFreefallConfig,
    });
    return { ok: true };
  });

  ipcMain.handle(IPC_CHANNELS.freefallStatus, async () => {
    const environment = await detectFreefallEnvironment(systemProbe);
    return freefallStatusOut(environment);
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
    // Local loopback web proxy: serves apps/web/dist and reverse-proxies
    // /api/*, /health, /ready to the configured OvO server (SSE-friendly).
    try {
      localProxy = await startLocalWebProxy({
        webDistDir: resolveWebDist(),
        getTargetServerUrl: () =>
          process.env.OVO_DESKTOP_SERVER_URL ||
          bridge?.getSnapshot().serverUrl ||
          "https://openoctopus.yzzyc.workers.dev",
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
        void shell.openExternal(url).catch(() => undefined);
      },
    });

    // Device MCP manager: native device tools + Freefall child mount point +
    // local `mcp.json` servers with safeStorage-backed OAuth token persistence.
    const fileRoot = process.env.OVO_DESKTOP_FILE_ROOT ?? process.cwd();
    const oauthTokensPath = join(app.getPath("userData"), "ovo-mcp-oauth.json");
    mcpManager = new DeviceMcpManager({
      fileExecutor: new FileExecutor(fileRoot),
      commandExecutor: new CommandExecutor(fileRoot),
      browserHandler: cobrowser,
      mcpConfigPath: defaultMcpConfigPath(),
      oauthSecretStore: createDesktopOAuthSecretStore(safeStorage, oauthTokensPath),
      openExternalUrl: (url) => {
        void shell.openExternal(url);
      },
    });

    createWindow();
    createTray();
    registerIpc();

    // Restore a previously mounted Freefall (best effort; never bundled).
    if (mcpManager) {
      void restoreFreefallMount({
        manager: mcpManager,
        probe: systemProbe,
        loadConfig: loadFreefallConfig,
        saveConfig: saveFreefallConfig,
      }).catch(() => undefined);
      void mcpManager.loadFromConfig().catch(() => undefined);
    }

    bridge = new DeviceBridge({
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
      loadConfig,
      saveConfig,
      clearConfig,
      onStatus: (status, detail) => applyTrayStatus(status, detail),
    });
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
    void mcpManager?.closeAll().catch(() => undefined);
    cobrowser?.detach();
    void localProxy?.close().catch(() => undefined);
    localProxy = null;
  });
}