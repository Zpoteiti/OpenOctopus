/**
 * Shared types for the pure-Node native desktop engine.
 *
 * Zero native addons: every OS interaction goes through an injectable
 * `ExecRunner` (argv arrays only — never a shell string), so CI headless
 * Linux and `agent-cli` stay completely clean and unit tests can mock the OS.
 */

import { execFile } from "node:child_process";
import type { DeviceCapabilities } from "@ovo/protocol";

import type { FastPath } from "./fast-path";
import type { GameGuard } from "./game-guard";
import type { ScreenCache } from "./screen-cache";

/** Stable marker embedded in synthesized input events (Win32 dwExtraInfo /
 *  macOS kCGEventSourceUserData) so our own events can be identified. */
export const OUR_EVENT_TAG = 0x534b5944;

// -- capabilities -----------------------------------------------------------------

/** Desktop capability flags. Both camelCase (device-agent options) and the
 *  wire-friendly snake_case aliases are accepted; both default to false. */
export interface DesktopCapabilityFlags {
  allow_screen?: boolean;
  allow_input?: boolean;
  allowScreen?: boolean;
  allowInput?: boolean;
}

export type DeviceCapabilitiesExt = DeviceCapabilities & DesktopCapabilityFlags;
export type PartialDeviceCapabilities = Partial<DeviceCapabilities> & DesktopCapabilityFlags;

export interface ResolvedDesktopCapabilities {
  allowScreen: boolean;
  allowInput: boolean;
}

export function resolveDesktopCapabilities(
  capabilities?: PartialDeviceCapabilities | null,
): ResolvedDesktopCapabilities {
  return {
    allowScreen: Boolean(capabilities?.allowScreen ?? capabilities?.allow_screen ?? false),
    allowInput: Boolean(capabilities?.allowInput ?? capabilities?.allow_input ?? false),
  };
}

// -- coordinates & hotkeys --------------------------------------------------------

export interface Point {
  x: number;
  y: number;
}

/**
 * Convert normalized 0..1000 coordinates to pixel coordinates for a screen
 * (or window) of `width` x `height`. Values are clamped to the normalized
 * range and to the pixel bounds.
 */
export function denormalizePoint(
  x: number,
  y: number,
  width: number,
  height: number,
): Point;
export function denormalizePoint(point: Point, width: number, height: number): Point;
export function denormalizePoint(
  xOrPoint: number | Point,
  yOrWidth: number,
  widthOrHeight: number,
  maybeHeight?: number,
): Point {
  let nx: number;
  let ny: number;
  let width: number;
  let height: number;
  if (typeof xOrPoint === "object") {
    nx = xOrPoint.x;
    ny = xOrPoint.y;
    width = yOrWidth;
    height = widthOrHeight;
  } else {
    nx = xOrPoint;
    ny = yOrWidth;
    width = widthOrHeight;
    height = maybeHeight ?? widthOrHeight;
  }
  const clampNorm = (value: number): number =>
    Number.isFinite(value) ? Math.min(1000, Math.max(0, value)) : 0;
  const maxX = width > 0 ? Math.max(0, Math.round(width) - 1) : 0;
  const maxY = height > 0 ? Math.max(0, Math.round(height) - 1) : 0;
  return {
    x: Math.min(maxX, Math.max(0, Math.round((clampNorm(nx) / 1000) * width))),
    y: Math.min(maxY, Math.max(0, Math.round((clampNorm(ny) / 1000) * height))),
  };
}

/** Human-readable dangerous combos (normalized case-insensitively by helper). */
export const DANGEROUS_HOTKEYS = [
  "Ctrl+Q",
  "Alt+F4",
  "Cmd+Q",
  "Ctrl+Alt+Del",
  "Cmd+Option+Esc",
  "Super+L",
] as const;

function normalizeKeyName(key: string): string {
  const value = key.trim().toLowerCase();
  switch (value) {
    case "control":
    case "ctl":
      return "ctrl";
    case "command":
    case "cmd":
    case "meta":
    case "super":
    case "win":
    case "windows":
      return "cmd";
    case "option":
    case "opt":
      return "alt";
    case "escape":
    case "esc":
      return "esc";
    case "delete":
    case "del":
      return "del";
    default:
      return value;
  }
}

/** Normalize a key combination to a sorted, deduplicated canonical key set. */
export function normalizeHotkeyKeys(keys: readonly string[]): string[] {
  return [...new Set(keys.map(normalizeKeyName).filter((key) => key.length > 0))].sort();
}

export function hotkeySignature(keys: readonly string[]): string {
  return normalizeHotkeyKeys(keys).join("+");
}

const DANGEROUS_KEY_SETS = new Set(
  DANGEROUS_HOTKEYS.map((combo) => hotkeySignature(combo.split("+"))),
);

/** True when `keys` matches a dangerous system/quit combination. */
export function isDangerousHotkey(keys: readonly string[]): boolean {
  return DANGEROUS_KEY_SETS.has(hotkeySignature(keys));
}

/** Bilingual risky control-name patterns that ALWAYS require human confirmation. */
const RISKY_CONTROL_LABEL_RE =
  /(?:\b(?:send|delete|remove|erase|wipe|format|pay|purchase|checkout|transfer|submit|publish|unsubscribe|revoke|shutdown|reboot|terminate)\b|(?:发送|删除|移除|清空|格式化|支付|付款|转账|结算|提交|发布|注销|关机|重启|终止|确认支付))/i;

/** True when a UI control label represents a high-risk irreversible/financial/external action. */
export function isRiskyControlLabel(label: string | null | undefined): boolean {
  if (typeof label !== "string" || !label.trim()) return false;
  return RISKY_CONTROL_LABEL_RE.test(label);
}

export type DesktopActionSpeed = "deliberate" | "balanced" | "fast";

export const ACTION_SPEED_DELAY_MS: Readonly<Record<DesktopActionSpeed, number>> = Object.freeze({
  deliberate: 350,
  balanced: 120,
  fast: 0,
});

export function normalizeActionSpeed(value: unknown): DesktopActionSpeed {
  if (value === "deliberate" || value === "balanced" || value === "fast") return value;
  return "balanced";
}

export type DesktopPauseMode = "none" | "soft_pause" | "hard_stop";

export interface DesktopGuideStep {
  tool: string;
  label?: string;
  target?: string;
  x?: number;
  y?: number;
  text?: string;
  keys?: string[];
  action?: string;
}

export type DesktopGuideCallback = (step: DesktopGuideStep) => void;

export interface DesktopStepTelemetry {
  tool: string;
  ok: boolean;
  durationMs: number;
  timestamp: number;
  guided?: boolean;
  fastAction?: string;
  error?: string;
}


// -- injectable command runner ----------------------------------------------------

export interface ExecFileOptions {
  input?: string;
  timeoutMs?: number;
  env?: NodeJS.ProcessEnv;
  cwd?: string;
  /** Ask the default runner to return binary stdout as base64 (text helpers
   *  ignore this). */
  binary?: boolean;
  maxBuffer?: number;
}

export interface ExecFileResult {
  stdout: string;
  stderr: string;
  code: number;
}

/**
 * Injectable argv-only command runner. Default implementation wraps
 * `child_process.execFile` — NEVER `exec` / shell interpolation.
 */
export type ExecRunner = (
  command: string,
  args: string[],
  options?: ExecFileOptions,
) => Promise<ExecFileResult>;

export const defaultExecRunner: ExecRunner = (command, args, options = {}) =>
  new Promise<ExecFileResult>((resolve) => {
    const timeout = options.timeoutMs ?? 15_000;
    let settled = false;
    try {
      const child = execFile(
        command,
        args,
        {
          encoding: "utf8",
          timeout,
          maxBuffer: options.maxBuffer ?? 32 * 1024 * 1024,
          env: options.env ?? process.env,
          ...(options.cwd ? { cwd: options.cwd } : {}),
        },
        (error, stdout, stderr) => {
          if (settled) return;
          settled = true;
          const code =
            error && typeof (error as { code?: unknown }).code === "number"
              ? ((error as { code: number }).code)
              : error
                ? 1
                : 0;
          resolve({
            stdout: typeof stdout === "string" ? stdout : String(stdout ?? ""),
            stderr:
              (typeof stderr === "string" ? stderr : String(stderr ?? "")) ||
              (error ? error.message : ""),
            code,
          });
        },
      );
      if (options.input !== undefined) {
        child.stdin?.end(options.input);
      }
    } catch (error) {
      resolve({
        stdout: "",
        stderr: error instanceof Error ? error.message : String(error),
        code: 127,
      });
    }
  });

// -- adapter contract -------------------------------------------------------------

export interface ScreenRegion {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface ScreenCaptureOptions {
  max_dim?: number;
  quality?: number;
  diff_threshold?: number;
  force_full?: boolean;
  region?: ScreenRegion;
}

export interface CapturedScreen {
  imageBase64: string;
  mimeType: string;
  width: number;
  height: number;
}

export interface ElementsOptions {
  max_depth?: number;
  max_elements?: number;
}

export interface DesktopElement {
  role?: string;
  name?: string;
  value?: string;
  x?: number;
  y?: number;
  width?: number;
  height?: number;
  [key: string]: unknown;
}

export interface ClickInput {
  x: number;
  y: number;
  button?: "left" | "right" | "middle";
  double?: boolean;
  modifiers?: string[];
  label?: string;
}

export interface ScrollInput {
  x: number;
  y: number;
  delta_x?: number;
  delta_y: number;
}

export interface TypeInput {
  text: string;
  submit?: boolean;
}

export interface HotkeyInput {
  keys: string[];
  confirmed?: boolean;
}

export const FAST_ACTIONS = [
  "open_app",
  "focus_window",
  "media_play_pause",
  "volume_mute",
  "copy",
  "paste",
  "lock_screen",
] as const;

export type FastActionName = (typeof FAST_ACTIONS)[number];

export interface FastActionInput {
  action: FastActionName | string;
  target?: string;
  confirmed?: boolean;
}

export interface DesktopAdapterResult<T = unknown> {
  ok: boolean;
  error?: string;
  reason?: string;
  data?: T;
  [key: string]: unknown;
}

export interface DesktopAdapter {
  readonly platform: string;
  captureScreen(
    options: ScreenCaptureOptions,
  ): Promise<DesktopAdapterResult<CapturedScreen>>;
  getElements(
    options: ElementsOptions,
  ): Promise<DesktopAdapterResult<{ elements: DesktopElement[] }>>;
  click(input: ClickInput): Promise<DesktopAdapterResult<Record<string, unknown>>>;
  scroll(input: ScrollInput): Promise<DesktopAdapterResult<Record<string, unknown>>>;
  typeText(input: TypeInput): Promise<DesktopAdapterResult<Record<string, unknown>>>;
  hotkey(input: HotkeyInput): Promise<DesktopAdapterResult<Record<string, unknown>>>;
  fastAction(input: FastActionInput): Promise<DesktopAdapterResult<Record<string, unknown>>>;
  getActiveWindowTitle(): Promise<string | null>;
}

// -- game guard / controller types ------------------------------------------------

export interface GameGuardStatus {
  blocked: boolean;
  reason?: string;
  detected?: string[];
}

export interface DesktopConfirmRequest {
  tool: string;
  action?: string;
  keys?: string[];
  label?: string;
  target?: string;
  reason: string;
}

export type DesktopConfirmCallback = (
  request: DesktopConfirmRequest,
) => Promise<boolean> | boolean;

export interface DesktopControllerStatus {
  paused: boolean;
  pausedByHuman: boolean;
  pausedForGame: boolean;
  pauseMode?: DesktopPauseMode;
  guideMode?: boolean;
  actionSpeed?: DesktopActionSpeed;
  reason?: string;
  gameGuard?: GameGuardStatus;
}

export type DesktopStatusCallback = (status: DesktopControllerStatus) => void;

export interface DesktopToolResult {
  ok: boolean;
  error?: string;
  reason?: string;
  [key: string]: unknown;
}

export interface DesktopControllerOptions {
  adapter?: DesktopAdapter;
  execRunner?: ExecRunner;
  platform?: string;
  allowScreen?: boolean;
  allowInput?: boolean;
  capabilities?: PartialDeviceCapabilities;
  gameGuard?: GameGuard;
  gameGuardEnabled?: boolean;
  screenCache?: ScreenCache;
  confirmCallback?: DesktopConfirmCallback;
  confirmExecLocally?: boolean;
  guideMode?: boolean;
  actionSpeed?: DesktopActionSpeed;
  enableActionPacing?: boolean;
  sleep?: (ms: number) => Promise<void>;
  onGuideHighlight?: DesktopGuideCallback;
  fastPath?: FastPath;
  onStatus?: DesktopStatusCallback;
}
