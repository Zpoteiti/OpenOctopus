/**
 * Electron preload — the MINIMAL secure bridge. contextIsolation: true +
 * nodeIntegration: false + sandbox: true: the renderer only ever sees this
 * whitelisted API (invoke/on wrappers); no Node globals leak across.
 */

import { contextBridge, ipcRenderer } from "electron";

import {
  IPC_CHANNELS,
  type CoBrowserState,
  type CoBrowserStatusEvent,
  type DevicePairPayload,
  type DeviceServerPayload,
  type DeviceState,
  type DeviceStatusEvent,
  type FreefallStatus,
  type LaunchAtLoginState,
  type LocalMcpAuthResult,
  type LocalMcpListResult,
} from "../shared/ipc-contract";

const api = {
  /** { version, platform, webDist } — the shared React build location. */
  getAppInfo: (): Promise<unknown> => ipcRenderer.invoke(IPC_CHANNELS.appGetInfo),

  /** Whether the app launches at login (OS-level setting). */
  getLaunchAtLogin: (): Promise<LaunchAtLoginState> =>
    ipcRenderer.invoke(IPC_CHANNELS.appGetLaunchAtLogin),

  /** Enable / disable launch-at-login. */
  setLaunchAtLogin: (enabled: boolean): Promise<LaunchAtLoginState> =>
    ipcRenderer.invoke(IPC_CHANNELS.appSetLaunchAtLogin, { enabled } satisfies LaunchAtLoginState),

  /** Current device engine snapshot (status, identity, pairing state). */
  getDeviceState: (): Promise<DeviceState> =>
    ipcRenderer.invoke(IPC_CHANNELS.deviceGetState),

  /** Pair (or re-pair) with a fresh 10-minute code. */
  pairDevice: (code: string): Promise<{ ok: boolean; error?: string }> =>
    ipcRenderer.invoke(IPC_CHANNELS.devicePair, { code } satisfies DevicePairPayload),

  /** Stop the engine and forget the saved configuration. */
  unpairDevice: (): Promise<{ ok: boolean }> =>
    ipcRenderer.invoke(IPC_CHANNELS.deviceUnpair),

  /** Point the engine at another ovo-server (JWT or PAT). */
  setDeviceServer: (
    serverUrl: string,
    token: string,
  ): Promise<{ ok: boolean; error?: string }> =>
    ipcRenderer.invoke(IPC_CHANNELS.deviceSetServer, {
      serverUrl,
      token,
    } satisfies DeviceServerPayload),

  /** Subscribe to engine status changes; returns the unsubscribe function. */
  onDeviceStatus: (
    callback: (event: DeviceStatusEvent) => void,
  ): (() => void) => {
    const listener = (_event: unknown, payload: DeviceStatusEvent) => callback(payload);
    ipcRenderer.on(IPC_CHANNELS.deviceStatusChanged, listener);
    return () => {
      ipcRenderer.removeListener(IPC_CHANNELS.deviceStatusChanged, listener);
    };
  },

  // -- Freefall one-click guidance (never bundled — detected + mounted) ---------

  /** Detect local freefall / uv / python environment. */
  freefallDetect: (): Promise<FreefallStatus> =>
    ipcRenderer.invoke(IPC_CHANNELS.freefallDetect),

  /** One-click: detect + mount `freefall mcp` onto the Device MCP manager. */
  freefallMount: (): Promise<FreefallStatus & { ok: boolean; error?: string }> =>
    ipcRenderer.invoke(IPC_CHANNELS.freefallMount),

  /** Unmount Freefall from the Device MCP manager. */
  freefallUnmount: (): Promise<{ ok: boolean }> =>
    ipcRenderer.invoke(IPC_CHANNELS.freefallUnmount),

  /** Current Freefall mount status. */
  freefallStatus: (): Promise<FreefallStatus> =>
    ipcRenderer.invoke(IPC_CHANNELS.freefallStatus),

  // -- Co-Browser (WebContentsView + CDP + takeover lock) ------------------------

  /** Co-Browser state (visibility, width, takeover lock, tabs). */
  cobrowserState: (): Promise<CoBrowserState> =>
    ipcRenderer.invoke(IPC_CHANNELS.cobrowserGetState),

  /** Human takes over the co-browser (login / CAPTCHA). */
  cobrowserTakeover: (): Promise<CoBrowserState> =>
    ipcRenderer.invoke(IPC_CHANNELS.cobrowserTakeover),

  /** Hand the co-browser back to OvO (agent resumes with latest login state). */
  cobrowserHandBack: (): Promise<CoBrowserState> =>
    ipcRenderer.invoke(IPC_CHANNELS.cobrowserHandBack),

  /** Show / hide the co-browser split panel. */
  cobrowserSetVisible: (visible: boolean): Promise<CoBrowserState> =>
    ipcRenderer.invoke(IPC_CHANNELS.cobrowserSetVisible, { visible }),

  /** Resize the split panel (drag support). */
  cobrowserSetWidth: (widthPercent: number): Promise<CoBrowserState> =>
    ipcRenderer.invoke(IPC_CHANNELS.cobrowserSetWidth, { widthPercent }),

  /** Subscribe to co-browser status changes; returns the unsubscribe function. */
  onCoBrowserStatus: (
    callback: (event: CoBrowserStatusEvent) => void,
  ): (() => void) => {
    const listener = (_event: unknown, payload: CoBrowserStatusEvent) => callback(payload);
    ipcRenderer.on(IPC_CHANNELS.cobrowserStatusChanged, listener);
    return () => {
      ipcRenderer.removeListener(IPC_CHANNELS.cobrowserStatusChanged, listener);
    };
  },

  // -- Local Device MCP (`~/.openoctopus/mcp.json`) ------------------------------

  mcp: {
    /** Current local MCP servers + cached tools (no secrets/headers). */
    list: (): Promise<LocalMcpListResult> => ipcRenderer.invoke(IPC_CHANNELS.mcpList),

    /** Re-read mcp.json and reconnect changed/removed servers. */
    reload: (): Promise<LocalMcpListResult> => ipcRenderer.invoke(IPC_CHANNELS.mcpReload),

    /** Start the loopback OAuth 2.1 login flow for one remote server. */
    auth: (name: string): Promise<LocalMcpAuthResult> =>
      ipcRenderer.invoke(IPC_CHANNELS.mcpAuth, { name }),
  },
};

export type DesktopApi = typeof api;

contextBridge.exposeInMainWorld("ovoDesktop", api);