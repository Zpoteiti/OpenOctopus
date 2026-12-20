/**
 * Desktop bridge detection: the SAME React UI runs in the browser and inside
 * the Electron shell. `window.ovoDesktop` exists ONLY in the shell (preload
 * whitelist) — every desktop-only feature gates on it.
 */

import { useState } from "react";

export interface DeviceStateOut {
  status: string;
  deviceName: string | null;
  deviceId: string | null;
  teamId: string | null;
  serverUrl: string | null;
  paired: boolean;
}

export interface FreefallStatusOut {
  environment: {
    freefall: boolean;
    uv: boolean;
    python: boolean;
    strategy: string;
    guidance: string;
  } | null;
  mounted: boolean;
  command: string | null;
  tools: string[];
  ok?: boolean;
  error?: string;
}

export interface CoBrowserStateOut {
  visible: boolean;
  widthPercent: number;
  takeover: "cooperative" | "human_takeover";
  tabs: Array<{ id: string; url: string; title: string; active: boolean }>;
}

export interface CoBrowserStatusEventOut {
  visible: boolean;
  widthPercent: number;
  takeover: "cooperative" | "human_takeover";
}

export interface DesktopApi {
  getAppInfo: () => Promise<{ version: string; platform: string; webDist: string }>;
  getDeviceState: () => Promise<DeviceStateOut>;
  pairDevice: (code: string) => Promise<{ ok: boolean; error?: string }>;
  unpairDevice: () => Promise<{ ok: boolean }>;
  setDeviceServer: (serverUrl: string, token: string) => Promise<{ ok: boolean; error?: string }>;
  onDeviceStatus: (callback: (event: { status: string; detail?: string; deviceName?: string | null }) => void) => () => void;
  freefallDetect: () => Promise<FreefallStatusOut>;
  freefallMount: () => Promise<FreefallStatusOut>;
  freefallUnmount: () => Promise<{ ok: boolean }>;
  freefallStatus: () => Promise<FreefallStatusOut>;
  cobrowserState: () => Promise<CoBrowserStateOut>;
  cobrowserTakeover: () => Promise<CoBrowserStateOut>;
  cobrowserHandBack: () => Promise<CoBrowserStateOut>;
  cobrowserSetVisible: (visible: boolean) => Promise<CoBrowserStateOut>;
  cobrowserSetWidth: (widthPercent: number) => Promise<CoBrowserStateOut>;
  onCoBrowserStatus: (callback: (event: CoBrowserStatusEventOut) => void) => () => void;
}

declare global {
  interface Window {
    ovoDesktop?: DesktopApi;
  }
}

export function getDesktopApi(): DesktopApi | null {
  if (typeof window === "undefined") return null;
  return window.ovoDesktop ?? null;
}

export function useDesktop(): { available: boolean; api: DesktopApi | null } {
  const [api] = useState<DesktopApi | null>(() => getDesktopApi());
  return { available: api !== null, api };
}