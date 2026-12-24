/**
 * IPC contract between the Electron main process and the sandboxed renderer.
 * Minimal surface, typed both sides — the renderer NEVER sees Node APIs
 * (contextIsolation: true, nodeIntegration: false, sandbox: true).
 */

import type { DeviceAgentStatus } from "@ovo/device-agent";

export const IPC_CHANNELS = {
  appGetInfo: "ovo:app:get-info",
  appGetLaunchAtLogin: "ovo:app:get-launch-at-login",
  appSetLaunchAtLogin: "ovo:app:set-launch-at-login",
  deviceGetState: "ovo:device:get-state",
  devicePair: "ovo:device:pair",
  deviceUnpair: "ovo:device:unpair",
  deviceSetServer: "ovo:device:set-server",
  deviceGetServerInfo: "ovo:device:get-server-info",
  deviceProbeServer: "ovo:device:probe-server",
  deviceSetServerUrl: "ovo:device:set-server-url",
  deviceAutoPair: "ovo:device:auto-pair",
  deviceStatusChanged: "ovo:device:status-changed",
  desktopControlGetState: "ovo:desktop-control:get-state",
  desktopControlSetConfig: "ovo:desktop-control:set-config",
  desktopControlStop: "ovo:desktop-control:stop",
  desktopControlShowOverlay: "ovo:desktop-control:show-overlay",
  desktopControlHideOverlay: "ovo:desktop-control:hide-overlay",
  desktopControlStateChanged: "desktop-control:state-changed",
  cobrowserGetState: "ovo:cobrowser:get-state",
  cobrowserTakeover: "ovo:cobrowser:takeover",
  cobrowserHandBack: "ovo:cobrowser:hand-back",
  cobrowserSetVisible: "ovo:cobrowser:set-visible",
  cobrowserSetWidth: "ovo:cobrowser:set-width",
  cobrowserSetBounds: "ovo:cobrowser:set-bounds",
  cobrowserNavigate: "ovo:cobrowser:navigate",
  cobrowserGoBack: "ovo:cobrowser:go-back",
  cobrowserGoForward: "ovo:cobrowser:go-forward",
  cobrowserReload: "ovo:cobrowser:reload",
  cobrowserTabOpen: "ovo:cobrowser:tab-open",
  cobrowserTabActivate: "ovo:cobrowser:tab-activate",
  cobrowserTabClose: "ovo:cobrowser:tab-close",
  cobrowserOpenExternal: "ovo:cobrowser:open-external",
  cobrowserSendContext: "ovo:cobrowser:send-context",
  cobrowserInspectStart: "ovo:cobrowser:inspect-start",
  cobrowserInspectCancel: "ovo:cobrowser:inspect-cancel",
  cobrowserInspectClear: "ovo:cobrowser:inspect-clear",
  cobrowserStatusChanged: "ovo:cobrowser:status-changed",
  cobrowserContextToChat: "ovo:cobrowser:context-to-chat",
  cobrowserElementPicked: "ovo:cobrowser:element-picked",
  cobrowserImportDiscover: "ovo:cobrowser:import-discover",
  cobrowserImportCookies: "ovo:cobrowser:import-cookies",
  cobrowserImportClear: "ovo:cobrowser:import-clear",
  mcpList: "mcp:list",
  mcpReload: "mcp:reload",
  mcpAuth: "mcp:auth",
} as const;

export interface AppState {
  version: string;
  platform: string;
  /** Where the shared React build lives (apps/web/dist or bundled resource). */
  webDist: string;
}

/** Whether the app is registered to launch at login. */
export interface LaunchAtLoginState {
  enabled: boolean;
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

export interface DeviceServerInfo {
  serverUrl: string;
  defaultServerUrl: string;
  lockedServerUrl: string | null;
  pinnedFingerprint: string | null;
  status: DeviceAgentStatus;
  paired: boolean;
  deviceName: string | null;
  deviceId: string | null;
  lastError: string | null;
}

export interface DeviceProbeServerResult {
  ok: boolean;
  normalizedUrl: string;
  host: string;
  publicKeyB64?: string | null;
  fingerprint?: string | null;
  identitySupported?: boolean;
  error?: string | null;
}

export interface DeviceProbeServerPayload {
  serverUrl: string;
}

export interface DeviceSetServerUrlPayload {
  serverUrl: string;
}

export interface DeviceAutoPairPayload {
  serverUrl: string;
  token: string;
  pairingCode: string;
  deviceName?: string;
}

// -- Local desktop-control state (M4: overlay, confirm, kill-switch) -----------

export type DesktopActionSpeed = "deliberate" | "balanced" | "fast";

export type DesktopPauseMode = "none" | "soft_pause" | "hard_stop";

export interface DesktopControlConfig {
  allowScreen: boolean;
  allowInput: boolean;
  gameGuardEnabled: boolean;
  confirmExecLocally: boolean;
  /** Highlight target controls on overlay without clicking/typing. Default: false. */
  guideMode?: boolean;
  /** Action pacing preset: deliberate (350ms), balanced (120ms), fast (0ms). */
  actionSpeed?: DesktopActionSpeed;
}

export type DesktopControlConfigPatch = Partial<DesktopControlConfig>;

export interface DesktopControlState extends DesktopControlConfig {
  /** Managed policy locks local confirmation on (cannot be disabled locally). */
  confirmExecPolicyLocked: boolean;
  active: boolean;
  pausedByHuman: boolean;
  pauseMode?: DesktopPauseMode;
  pausedReason: string | null;
  lastAction: string | null;
  platformNote: string;
}

/** Cursor-adjacent click-through status pill content. */
export interface DesktopOverlayStatus {
  action: string;
  detail?: string | null;
}

export type CoBrowserTakeoverState = "cooperative" | "human_takeover";

export interface CoBrowserTabInfo {
  id: string;
  url: string;
  title: string;
  active: boolean;
  loading: boolean;
  canGoBack: boolean;
  canGoForward: boolean;
}

/** @deprecated Use CoBrowserTabInfo. */
export type CoBrowserTabOut = CoBrowserTabInfo;

export interface CoBrowserBounds {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface CoBrowserContextPayload {
  kind: "page" | "selection" | "element";
  url: string;
  title: string;
  text: string;
  /** Present only for `kind: "element"` (a user-picked element + comment). */
  eref?: string;
  selector?: string;
  comment?: string;
  textSnippet?: string;
}

/** An element the user picked with the native CDP element picker. */
export interface CoBrowserPickedElement {
  tabId: string;
  /** Stable display ref for the chat context, e.g. "@e1". */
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

export interface CoBrowserState {
  visible: boolean;
  widthPercent: number;
  takeover: CoBrowserTakeoverState;
  takeoverReason?: string | null;
  takeoverDetail?: string | null;
  agentLabel?: string | null;
  tabs: CoBrowserTabInfo[];
  /** True while the native "searchForNode" element picker is armed. */
  inspectActive?: boolean;
}

export interface CoBrowserStatusEvent {
  visible: boolean;
  widthPercent: number;
  takeover: CoBrowserTakeoverState;
  takeoverReason?: string | null;
  takeoverDetail?: string | null;
  agentLabel?: string | null;
  tabs: CoBrowserTabInfo[];
  inspectActive?: boolean;
}

// -- Selective local browser cookie import (metadata only — never values) ------

export interface CookieImportDomainInfo {
  domain: string;
  count: number;
}

export interface CookieImportEncryptionStats {
  plain: number;
  v10: number;
  v11: number;
  v20: number;
}

export interface CookieImportProfileInfo {
  id: string;
  browserId: string;
  browserName: string;
  profileDir: string;
  profileName: string;
  cookieCount: number;
  domains: CookieImportDomainInfo[];
  encryption: CookieImportEncryptionStats;
  importable: boolean;
  warning?: string;
}

/** Non-secret bookkeeping for imported domains (never cookie values). */
export interface CookieImportImportedMeta {
  domains: string[];
  importedAt: string;
  count: number;
}

export interface CookieImportDiscoverResult {
  profiles: CookieImportProfileInfo[];
  imported: CookieImportImportedMeta;
}

export interface CookieImportRunPayload {
  profileId: string;
  domains: string[];
  consent: boolean;
}

export interface CookieImportRunResult {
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

export interface CookieImportClearPayload {
  scope: "imported" | "all";
}

export interface CookieImportClearResult {
  ok: boolean;
  removed: number;
  error?: string;
}

// -- Local Device MCP (`~/.openoctopus/mcp.json`) ------------------------------

export interface LocalMcpToolSummary {
  name: string;
  qualified_name: string;
  description: string;
  inputSchema: Record<string, unknown>;
}

export interface LocalMcpServerSummary {
  name: string;
  transport: "stdio" | "http" | "sse";
  status: "connected" | "error" | "auth_required" | "disabled";
  error?: string;
  authUrl?: string;
  toolCount: number;
  tools: LocalMcpToolSummary[];
}

export interface LocalMcpListResult {
  configPath: string;
  warnings: string[];
  servers: LocalMcpServerSummary[];
}

export interface LocalMcpAuthResult {
  ok: boolean;
  status: string;
  tools?: string[];
  authUrl?: string;
  error?: string;
}