/**
 * Electron main process — app lifecycle, the secure BrowserWindow that loads
 * the SHARED apps/web build (100% reuse, never a second UI), the tray with
 * the unified octopus mark + connection status dot, IPC handlers and the
 * DeviceBridge wiring of the shared @ovo/device-agent engine.
 *
 * Security baseline (red line): contextIsolation: true, nodeIntegration:
 * false, sandbox: true; the renderer talks only through the preload whitelist.
 */

import { app, BrowserWindow, ipcMain, nativeImage, Tray, shell } from "electron";
import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";

import { DeviceAgent, type DeviceAgentOptions, type DeviceAgentStatus } from "@ovo/device-agent";

import { DeviceBridge, type DeviceConfig } from "../device/bridge";
import {
  IPC_CHANNELS,
  type AppState,
  type DeviceStatusEvent,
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
// Configuration persistence (userData/ovo-desktop-config.json).
// ---------------------------------------------------------------------------

function configPath(): string {
  return join(app.getPath("userData"), "ovo-desktop-config.json");
}

function loadConfig(): DeviceConfig | null {
  try {
    const raw = readFileSync(configPath(), "utf-8");
    const parsed = JSON.parse(raw) as DeviceConfig;
    if (typeof parsed.serverUrl === "string" && typeof parsed.token === "string") {
      return parsed;
    }
    return null;
  } catch {
    return null;
  }
}

function saveConfig(config: DeviceConfig): void {
  mkdirSync(join(app.getPath("userData")), { recursive: true });
  writeFileSync(configPath(), JSON.stringify(config, null, 2), "utf-8");
}

function clearConfig(): void {
  try {
    rmSync(configPath(), { force: true });
  } catch {
    // best effort
  }
}

// ---------------------------------------------------------------------------
// Window + tray + IPC.
// ---------------------------------------------------------------------------

let mainWindow: BrowserWindow | null = null;
let tray: Tray | null = null;
let bridge: DeviceBridge | null = null;

function createWindow(): void {
  mainWindow = new BrowserWindow({
    width: 1440,
    height: 900,
    minWidth: 900,
    minHeight: 600,
    title: "OpenOctopus",
    icon: resolveTrayIcon("idle"),
    webPreferences: {
      preload: join(__dirname, "preload.cjs"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: false,
    },
  });

  // External links open in the system browser — never inside the shell.
  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    void shell.openExternal(url);
    return { action: "deny" };
  });

  const webDist = resolveWebDist();
  void mainWindow.loadFile(join(webDist, "index.html"));

  mainWindow.on("closed", () => {
    mainWindow = null;
  });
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
  // Push the status to the renderer (online device indicator in the UI).
  const event: DeviceStatusEvent = {
    status,
    detail,
    deviceName: bridge?.getSnapshot().deviceName ?? null,
  };
  mainWindow?.webContents.send(IPC_CHANNELS.deviceStatusChanged, event);
}

function registerIpc(): void {
  ipcMain.handle(IPC_CHANNELS.appGetInfo, (): AppState => ({
    version: app.getVersion(),
    platform: process.platform,
    webDist: resolveWebDist(),
  }));

  ipcMain.handle(IPC_CHANNELS.deviceGetState, () => bridge?.getSnapshot() ?? null);

  ipcMain.handle(
    IPC_CHANNELS.devicePair,
    async (_event, payload: { code: string }) => {
      if (!bridge) return { ok: false, error: "bridge unavailable" };
      const snapshot = bridge.getSnapshot();
      try {
        await bridge.pair(
          payload.code,
          snapshot.serverUrl ?? "http://127.0.0.1:8090",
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

void app.whenReady().then(() => {
  createWindow();
  createTray();
  registerIpc();

  bridge = new DeviceBridge({
    agentFactory: (
      options: DeviceAgentOptions,
      onStatus: (status: DeviceAgentStatus, detail?: string) => void,
    ) => {
      const agent = new DeviceAgent({
        ...options,
        onStatusChange: onStatus,
        browserHandler: undefined, // P3-PR3 injects the WebContentsView/CDP driver.
      });
      return agent;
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
  // Tray keeps the app alive (常驻云端大脑 on the desktop); quit on macOS-style
  // explicit quit only.
  if (process.platform !== "darwin") {
    // Keep running in the tray; no-op (intentional).
  }
});

app.on("before-quit", () => {
  bridge?.stop();
});