/**
 * Electron preload — the MINIMAL secure bridge. contextIsolation: true +
 * nodeIntegration: false + sandbox: true: the renderer only ever sees this
 * whitelisted API (invoke/on wrappers); no Node globals leak across.
 */

import { contextBridge, ipcRenderer } from "electron";

import {
  IPC_CHANNELS,
  type DevicePairPayload,
  type DeviceServerPayload,
  type DeviceState,
  type DeviceStatusEvent,
} from "../shared/ipc-contract";

const api = {
  /** { version, platform, webDist } — the shared React build location. */
  getAppInfo: (): Promise<unknown> => ipcRenderer.invoke(IPC_CHANNELS.appGetInfo),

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
};

export type DesktopApi = typeof api;

contextBridge.exposeInMainWorld("ovoDesktop", api);