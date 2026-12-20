/**
 * IPC contract between the Electron main process and the sandboxed renderer.
 * Minimal surface, typed both sides — the renderer NEVER sees Node APIs
 * (contextIsolation: true, nodeIntegration: false, sandbox: true).
 */

import type { DeviceAgentStatus } from "@ovo/device-agent";

export const IPC_CHANNELS = {
  appGetInfo: "ovo:app:get-info",
  deviceGetState: "ovo:device:get-state",
  devicePair: "ovo:device:pair",
  deviceUnpair: "ovo:device:unpair",
  deviceSetServer: "ovo:device:set-server",
  deviceStatusChanged: "ovo:device:status-changed",
} as const;

export interface AppState {
  version: string;
  platform: string;
  /** Where the shared React build lives (apps/web/dist or bundled resource). */
  webDist: string;
}

export interface DeviceState {
  status: DeviceAgentStatus;
  deviceName: string | null;
  deviceId: string | null;
  teamId: string | null;
  serverUrl: string | null;
  paired: boolean;
}

export interface DevicePairPayload {
  code: string;
}

export interface DeviceServerPayload {
  serverUrl: string;
  token: string;
}

export interface DeviceStatusEvent {
  status: DeviceAgentStatus;
  detail?: string;
  deviceName?: string | null;
}