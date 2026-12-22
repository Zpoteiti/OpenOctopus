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

export interface DeviceServerInfoOut {
  serverUrl: string;
  defaultServerUrl: string;
  lockedServerUrl: string | null;
  pinnedFingerprint: string | null;
  status: string;
  paired: boolean;
  deviceName: string | null;
  deviceId: string | null;
  lastError: string | null;
}

export interface DeviceProbeServerResultOut {
  ok: boolean;
  normalizedUrl: string;
  host: string;
  publicKeyB64?: string | null;
  fingerprint?: string | null;
  identitySupported?: boolean;
  error?: string | null;
}

export interface DeviceProbeServerPayloadOut {
  serverUrl: string;
}

export interface DeviceSetServerUrlPayloadOut {
  serverUrl: string;
}

export interface DeviceAutoPairPayloadOut {
  serverUrl: string;
  token: string;
  pairingCode: string;
  deviceName?: string;
}

/** Native desktop-control safety state (Electron main process owns the truth). */
export interface DesktopControlState {
  allowScreen: boolean;
  allowInput: boolean;
  gameGuardEnabled: boolean;
  confirmExecLocally: boolean;
  confirmExecPolicyLocked: boolean;
  active: boolean;
  pausedByHuman: boolean;
  pausedReason: string | null;
  lastAction: string | null;
  platformNote: string;
}

export interface CoBrowserTabInfoOut {
  id: string;
  url: string;
  title: string;
  active: boolean;
  loading: boolean;
  canGoBack: boolean;
  canGoForward: boolean;
}

export interface CoBrowserBoundsOut {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface CoBrowserContextPayloadOut {
  kind: "page" | "selection" | "element";
  url: string;
  title: string;
  text: string;
  /** Present only for a user-picked element context. */
  eref?: string;
  selector?: string;
  comment?: string;
  textSnippet?: string;
}

/** An element picked with the native CDP element picker (desktop only). */
export interface CoBrowserPickedElementOut {
  tabId: string;
  eref: string;
  backendNodeId: number;
  selector: string;
  tagName: string;
  label: string;
  role?: string | null;
  name?: string | null;
  textSnippet?: string | null;
  url: string;
  title: string;
  rect?: { x: number; y: number; width: number; height: number } | null;
}

export interface CoBrowserStateOut {
  visible: boolean;
  widthPercent: number;
  takeover: "cooperative" | "human_takeover";
  takeoverReason?: string | null;
  takeoverDetail?: string | null;
  agentLabel?: string | null;
  tabs: CoBrowserTabInfoOut[];
  /** True while the native element picker is armed on the active tab. */
  inspectActive?: boolean;
}

export interface CoBrowserStatusEventOut {
  visible: boolean;
  widthPercent: number;
  takeover: "cooperative" | "human_takeover";
  takeoverReason?: string | null;
  takeoverDetail?: string | null;
  agentLabel?: string | null;
  tabs?: CoBrowserTabInfoOut[];
  inspectActive?: boolean;
}

export interface CookieImportDomainInfoOut {
  domain: string;
  count: number;
}

export interface CookieImportEncryptionStatsOut {
  plain: number;
  v10: number;
  v11: number;
  v20: number;
}

export interface CookieImportProfileInfoOut {
  id: string;
  browserId: string;
  browserName: string;
  profileDir: string;
  profileName: string;
  cookieCount: number;
  domains: CookieImportDomainInfoOut[];
  encryption: CookieImportEncryptionStatsOut;
  importable: boolean;
  warning?: string;
}

export interface CookieImportImportedMetaOut {
  domains: string[];
  importedAt: string;
  count: number;
}

export interface CookieImportDiscoverResultOut {
  profiles: CookieImportProfileInfoOut[];
  imported: CookieImportImportedMetaOut;
}

export interface CookieImportRunResultOut {
  ok: boolean;
  imported: number;
  skipped: number;
  skippedExpired: number;
  skippedV20: number;
  failed: number;
  warning?: string;
  importedDomains: string[];
  error?: string;
}

export interface CookieImportClearResultOut {
  ok: boolean;
  removed: number;
  error?: string;
}

export interface DesktopApi {
  getAppInfo: () => Promise<{ version: string; platform: string; webDist: string }>;
  getDeviceState: () => Promise<DeviceStateOut>;
  pairDevice: (code: string) => Promise<{ ok: boolean; error?: string }>;
  unpairDevice: () => Promise<{ ok: boolean }>;
  setDeviceServer: (serverUrl: string, token: string) => Promise<{ ok: boolean; error?: string }>;
  deviceGetServerInfo?: () => Promise<DeviceServerInfoOut>;
  deviceProbeServer?: (payload: DeviceProbeServerPayloadOut) => Promise<DeviceProbeServerResultOut>;
  deviceSetServerUrl?: (payload: DeviceSetServerUrlPayloadOut) => Promise<DeviceServerInfoOut>;
  deviceAutoPair?: (payload: DeviceAutoPairPayloadOut) => Promise<DeviceStateOut | null>;
  onDeviceStatus: (callback: (event: { status: string; detail?: string; deviceName?: string | null }) => void) => () => void;
  desktopControlGetState: () => Promise<DesktopControlState>;
  desktopControlSetConfig: (
    patch: Partial<
      Pick<
        DesktopControlState,
        "allowScreen" | "allowInput" | "gameGuardEnabled" | "confirmExecLocally"
      >
    >,
  ) => Promise<DesktopControlState>;
  desktopControlStop: () => Promise<DesktopControlState>;
  desktopControlShowOverlay: (
    status?: string | { action: string; detail?: string | null },
  ) => Promise<void>;
  desktopControlHideOverlay: () => Promise<void>;
  onDesktopControlStateChanged: (
    callback: (state: DesktopControlState) => void,
  ) => () => void;
  cobrowserState: () => Promise<CoBrowserStateOut>;
  cobrowserTakeover: () => Promise<CoBrowserStateOut>;
  cobrowserHandBack: () => Promise<CoBrowserStateOut>;
  cobrowserSetVisible: (visible: boolean) => Promise<CoBrowserStateOut>;
  cobrowserSetWidth: (widthPercent: number) => Promise<CoBrowserStateOut>;
  cobrowserSetBounds: (bounds: CoBrowserBoundsOut | null) => Promise<CoBrowserStateOut>;
  cobrowserNavigate: (url: string) => Promise<CoBrowserStateOut>;
  cobrowserGoBack: () => Promise<CoBrowserStateOut>;
  cobrowserGoForward: () => Promise<CoBrowserStateOut>;
  cobrowserReload: () => Promise<CoBrowserStateOut>;
  cobrowserTabOpen: (url?: string) => Promise<CoBrowserStateOut>;
  cobrowserTabActivate: (tabId: string) => Promise<CoBrowserStateOut>;
  cobrowserTabClose: (tabId: string) => Promise<CoBrowserStateOut>;
  cobrowserOpenExternal: () => Promise<CoBrowserStateOut>;
  cobrowserSendContext: (kind?: "page" | "selection", selectedText?: string) => Promise<boolean>;
  cobrowserImportDiscover?: () => Promise<CookieImportDiscoverResultOut>;
  cobrowserImportCookies?: (payload: {
    profileId: string;
    domains: string[];
    consent: boolean;
  }) => Promise<CookieImportRunResultOut>;
  cobrowserImportClear?: (scope: "imported" | "all") => Promise<CookieImportClearResultOut>;
  onCoBrowserStatus: (callback: (event: CoBrowserStatusEventOut) => void) => () => void;
  onCoBrowserContext: (callback: (ctx: CoBrowserContextPayloadOut) => void) => () => void;
  /** Arm the native CDP element picker on the active tab (newer preload builds). */
  cobrowserInspectStart?: () => Promise<CoBrowserStateOut>;
  /** Disarm the element picker without picking an element. */
  cobrowserInspectCancel?: () => Promise<CoBrowserStateOut>;
  /** Remove the highlight of a picked element. */
  cobrowserInspectClear?: () => Promise<{ ok: boolean } | void>;
  /** Subscribe to elements picked with the native element picker. */
  onCoBrowserElementPicked?: (callback: (element: CoBrowserPickedElementOut) => void) => () => void;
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

export function isDesktop(): boolean {
  return getDesktopApi() !== null;
}

export function useDesktop(): { available: boolean; api: DesktopApi | null } {
  const [api] = useState<DesktopApi | null>(() => getDesktopApi());
  return { available: api !== null, api };
}
