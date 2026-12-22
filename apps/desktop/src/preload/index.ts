/**
 * Electron preload — the MINIMAL secure bridge. contextIsolation: true +
 * nodeIntegration: false + sandbox: true: the renderer only ever sees this
 * whitelisted API (invoke/on wrappers); no Node globals leak across.
 */

import { contextBridge, ipcRenderer } from "electron";

import {
  IPC_CHANNELS,
  type CoBrowserBounds,
  type CoBrowserContextPayload,
  type CoBrowserPickedElement,
  type CoBrowserState,
  type CoBrowserStatusEvent,
  type CookieImportClearResult,
  type CookieImportDiscoverResult,
  type CookieImportRunResult,
  type DeviceAutoPairPayload,
  type DevicePairPayload,
  type DeviceProbeServerPayload,
  type DeviceProbeServerResult,
  type DeviceServerInfo,
  type DeviceServerPayload,
  type DesktopControlConfigPatch,
  type DesktopControlState,
  type DesktopOverlayStatus,
  type DeviceSetServerUrlPayload,
  type DeviceState,
  type DeviceStatusEvent,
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

  /** Current server/device information for the desktop shell. */
  deviceGetServerInfo: (): Promise<DeviceServerInfo> =>
    ipcRenderer.invoke(IPC_CHANNELS.deviceGetServerInfo),

  /** Probe a candidate server from the main process (zero CORS). */
  deviceProbeServer: (payload: DeviceProbeServerPayload): Promise<DeviceProbeServerResult> =>
    ipcRenderer.invoke(IPC_CHANNELS.deviceProbeServer, payload),

  /** Switch the active desktop server (persists across restarts). */
  deviceSetServerUrl: (payload: DeviceSetServerUrlPayload): Promise<DeviceServerInfo> =>
    ipcRenderer.invoke(IPC_CHANNELS.deviceSetServerUrl, payload),

  /** Pair this desktop device using a one-time pairing code. */
  deviceAutoPair: (payload: DeviceAutoPairPayload): Promise<DeviceState | null> =>
    ipcRenderer.invoke(IPC_CHANNELS.deviceAutoPair, payload),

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

  // -- Local desktop control (overlay, local confirm, kill-switch) ---------------

  /** Current desktop-control permissions, pause state and platform caveat. */
  desktopControlGetState: (): Promise<DesktopControlState> =>
    ipcRenderer.invoke(IPC_CHANNELS.desktopControlGetState),

  /** Update local desktop preferences (policy-locked fields stay on). */
  desktopControlSetConfig: (
    patch: DesktopControlConfigPatch,
  ): Promise<DesktopControlState> =>
    ipcRenderer.invoke(IPC_CHANNELS.desktopControlSetConfig, patch),

  /** Human kill-switch: stop GUI automation now and latch pausedByHuman. */
  desktopControlStop: (): Promise<DesktopControlState> =>
    ipcRenderer.invoke(IPC_CHANNELS.desktopControlStop),

  /** Show the cursor-adjacent click-through overlay pill. */
  desktopControlShowOverlay: (status?: DesktopOverlayStatus): Promise<void> =>
    ipcRenderer.invoke(IPC_CHANNELS.desktopControlShowOverlay, status),

  /** Hide the cursor-adjacent overlay pill. */
  desktopControlHideOverlay: (): Promise<void> =>
    ipcRenderer.invoke(IPC_CHANNELS.desktopControlHideOverlay),

  /** Subscribe to local desktop-control state changes; returns unsubscribe. */
  onDesktopControlStateChanged: (
    callback: (state: DesktopControlState) => void,
  ): (() => void) => {
    const listener = (_event: unknown, payload: DesktopControlState) => callback(payload);
    ipcRenderer.on(IPC_CHANNELS.desktopControlStateChanged, listener);
    return () => {
      ipcRenderer.removeListener(IPC_CHANNELS.desktopControlStateChanged, listener);
    };
  },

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

  /** Place the native WebContentsView at the renderer's viewport rect. */
  cobrowserSetBounds: (bounds: CoBrowserBounds | null): Promise<CoBrowserState> =>
    ipcRenderer.invoke(IPC_CHANNELS.cobrowserSetBounds, { bounds }),

  /** Navigate the active tab (bare domains get https:// prepended). */
  cobrowserNavigate: (url: string): Promise<CoBrowserState> =>
    ipcRenderer.invoke(IPC_CHANNELS.cobrowserNavigate, { url }),

  /** Active-tab history controls. */
  cobrowserGoBack: (): Promise<CoBrowserState> =>
    ipcRenderer.invoke(IPC_CHANNELS.cobrowserGoBack),

  cobrowserGoForward: (): Promise<CoBrowserState> =>
    ipcRenderer.invoke(IPC_CHANNELS.cobrowserGoForward),

  cobrowserReload: (): Promise<CoBrowserState> =>
    ipcRenderer.invoke(IPC_CHANNELS.cobrowserReload),

  /** Open a new adjacent tab (optionally at a URL). */
  cobrowserTabOpen: (url?: string): Promise<CoBrowserState> =>
    ipcRenderer.invoke(IPC_CHANNELS.cobrowserTabOpen, { url: url ?? "" }),

  /** Activate a tab by id. */
  cobrowserTabActivate: (tabId: string): Promise<CoBrowserState> =>
    ipcRenderer.invoke(IPC_CHANNELS.cobrowserTabActivate, { tabId }),

  /** Close a tab by id. */
  cobrowserTabClose: (tabId: string): Promise<CoBrowserState> =>
    ipcRenderer.invoke(IPC_CHANNELS.cobrowserTabClose, { tabId }),

  /** Open the active tab in the system browser. */
  cobrowserOpenExternal: (): Promise<CoBrowserState> =>
    ipcRenderer.invoke(IPC_CHANNELS.cobrowserOpenExternal),

  /** Send the active page/selection context to the chat composer. */
  cobrowserSendContext: (
    kind: "page" | "selection" = "page",
    selectedText?: string,
  ): Promise<boolean> =>
    ipcRenderer.invoke(IPC_CHANNELS.cobrowserSendContext, {
      kind,
      selectedText: selectedText ?? "",
    }),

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

  /** Subscribe to page/selection context sent from the co-browser to chat. */
  onCoBrowserContext: (
    callback: (payload: CoBrowserContextPayload) => void,
  ): (() => void) => {
    const listener = (_event: unknown, payload: CoBrowserContextPayload) => callback(payload);
    ipcRenderer.on(IPC_CHANNELS.cobrowserContextToChat, listener);
    return () => {
      ipcRenderer.removeListener(IPC_CHANNELS.cobrowserContextToChat, listener);
    };
  },

  /** Arm the native CDP element picker on the active co-browser tab. */
  cobrowserInspectStart: (): Promise<CoBrowserState> =>
    ipcRenderer.invoke(IPC_CHANNELS.cobrowserInspectStart),

  /** Disarm the element picker without picking an element. */
  cobrowserInspectCancel: (): Promise<CoBrowserState> =>
    ipcRenderer.invoke(IPC_CHANNELS.cobrowserInspectCancel),

  /** Remove the highlight of a picked element. */
  cobrowserInspectClear: (): Promise<{ ok: boolean }> =>
    ipcRenderer.invoke(IPC_CHANNELS.cobrowserInspectClear),

  /** Subscribe to elements picked with the native element picker. */
  onCoBrowserElementPicked: (
    callback: (element: CoBrowserPickedElement) => void,
  ): (() => void) => {
    const listener = (_event: unknown, payload: CoBrowserPickedElement) => callback(payload);
    ipcRenderer.on(IPC_CHANNELS.cobrowserElementPicked, listener);
    return () => {
      ipcRenderer.removeListener(IPC_CHANNELS.cobrowserElementPicked, listener);
    };
  },

  // -- Selective local Chrome/Chromium cookie import -----------------------------

  /** Discover local Chromium profiles (domain/encryption counts only, no values). */
  cobrowserImportDiscover: (): Promise<CookieImportDiscoverResult> =>
    ipcRenderer.invoke(IPC_CHANNELS.cobrowserImportDiscover),

  /** Import selected domains after explicit user consent. */
  cobrowserImportCookies: (payload: {
    profileId: string;
    domains: string[];
    consent: boolean;
  }): Promise<CookieImportRunResult> =>
    ipcRenderer.invoke(IPC_CHANNELS.cobrowserImportCookies, payload),

  /** Clear imported cookies (or every cookie in the co-browser partition). */
  cobrowserImportClear: (scope: "imported" | "all"): Promise<CookieImportClearResult> =>
    ipcRenderer.invoke(IPC_CHANNELS.cobrowserImportClear, { scope }),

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