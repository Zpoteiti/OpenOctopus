/**
 * GameGuard — pauses native desktop automation when an exclusive fullscreen
 * game or a known anti-cheat process is active.
 *
 * Pure Node with injectable process-list and fullscreen-window probes so unit
 * tests never depend on the host desktop session. Default probes use safe
 * argv-only `execFile` calls (or `/proc` on Linux) and never throw when a
 * helper is missing.
 */

import { readdir, readFile } from "node:fs/promises";
import path from "node:path";

import { defaultExecRunner, type ExecRunner, type GameGuardStatus } from "./types";

export const DEFAULT_GAME_GUARD_TTL_MS = 2000;

export interface GameGuardOptions {
  enabled?: boolean;
  ttlMs?: number;
  platform?: string;
  execRunner?: ExecRunner;
  listProcesses?: () => Promise<unknown[]> | unknown[];
  getFullscreenWindow?: () => Promise<unknown> | unknown;
  /** Alias for injected probes used by some callers/tests. */
  processListProbe?: () => Promise<unknown[]> | unknown[];
  fullscreenWindowProbe?: () => Promise<unknown> | unknown;
  now?: () => number;
}

const WINDOWS_BLOCKLIST = [
  "vgc.exe",
  "vgk.sys",
  "easyanticheat",
  "easyanticheat_eos",
  "beservice",
  "bedaisy",
  "ace-guard",
  "sguard64",
];

const LINUX_BLOCKLIST = ["easyanticheat", "battleye", "gamescope"];

const MACOS_BLOCKLIST = [
  "vgc",
  "vgk",
  "easyanticheat",
  "easyanticheat_eos",
  "battleye",
  "beservice",
  "bedaisy",
  "ace-guard",
  "sguard64",
];

export class GameGuard {
  readonly ttlMs: number;

  private enabled: boolean;
  private readonly platform: string;
  private readonly execRunner: ExecRunner;
  private readonly listProcesses: () => Promise<unknown[]>;
  private readonly getFullscreenWindow: () => Promise<unknown>;
  private readonly now: () => number;

  private cached: { at: number; status: GameGuardStatus } | null = null;

  constructor(options: GameGuardOptions = {}) {
    this.enabled = options.enabled !== false;
    this.ttlMs = Math.max(0, options.ttlMs ?? DEFAULT_GAME_GUARD_TTL_MS);
    this.platform = options.platform ?? process.platform;
    this.execRunner = options.execRunner ?? defaultExecRunner;
    this.now = options.now ?? (() => Date.now());
    const processProbe = options.listProcesses ?? options.processListProbe;
    const windowProbe = options.getFullscreenWindow ?? options.fullscreenWindowProbe;
    this.listProcesses = processProbe
      ? async () => processProbe()
      : async () => this.defaultProcessList();
    this.getFullscreenWindow = windowProbe
      ? async () => windowProbe()
      : async () => this.defaultFullscreenWindow();
  }

  get isEnabled(): boolean {
    return this.enabled;
  }

  setEnabled(enabled: boolean): void {
    this.enabled = enabled;
    this.invalidate();
  }

  invalidate(): void {
    this.cached = null;
  }

  async check(): Promise<GameGuardStatus> {
    if (!this.enabled) return { blocked: false };
    const timestamp = this.now();
    if (this.cached && timestamp - this.cached.at < this.ttlMs) {
      return cloneStatus(this.cached.status);
    }

    const detected = new Set<string>();
    try {
      const rawProcesses = await this.listProcesses();
      for (const process of normalizeProcessList(rawProcesses)) {
        if (this.matchesBlocklist(process)) detected.add(process);
      }
    } catch {
      // A missing/unavailable process probe never trips the guard.
    }

    try {
      const fullscreen = normalizeWindowValue(await this.getFullscreenWindow());
      if (fullscreen && this.isBlockedFullscreen(fullscreen)) {
        detected.add(fullscreen);
      }
    } catch {
      // A missing/unavailable window probe never trips the guard.
    }

    const status: GameGuardStatus =
      detected.size > 0
        ? {
            blocked: true,
            reason: "anti-cheat or fullscreen game detected",
            detected: [...detected],
          }
        : { blocked: false };
    this.cached = { at: timestamp, status };
    return cloneStatus(status);
  }

  /** Convenience alias. */
  async status(): Promise<GameGuardStatus> {
    return this.check();
  }

  private matchesBlocklist(processName: string): boolean {
    const lower = processName.toLowerCase();
    const blocklist = this.blocklistForPlatform();
    return blocklist.some((token) => lower === token || lower.includes(token));
  }

  private blocklistForPlatform(): string[] {
    if (this.platform === "win32") return WINDOWS_BLOCKLIST;
    if (this.platform === "darwin") return MACOS_BLOCKLIST;
    return LINUX_BLOCKLIST;
  }

  private isBlockedFullscreen(windowInfo: string): boolean {
    const lower = windowInfo.toLowerCase();
    if (this.platform === "win32" || this.platform === "darwin") return true;
    return lower.includes("steam_app_") || lower.includes("gamescope");
  }

  private async defaultProcessList(): Promise<string[]> {
    if (this.platform === "linux") {
      return await listLinuxProcesses();
    }
    if (this.platform === "win32") {
      const result = await this.execRunner("tasklist", ["/FO", "CSV", "/NH"]);
      if (result.code !== 0) return [];
      return result.stdout
        .split(/\r?\n/)
        .map((line) => line.trim())
        .filter((line) => line.length > 0)
        .map((line) => {
          const match = /^"([^"]+)"/.exec(line);
          return match?.[1] ?? line.split(",")[0]?.replace(/"/g, "").trim() ?? "";
        })
        .filter((name) => name.length > 0);
    }
    if (this.platform === "darwin") {
      const result = await this.execRunner("ps", ["-axo", "comm="]);
      if (result.code !== 0) return [];
      return result.stdout
        .split(/\r?\n/)
        .map((line) => line.trim())
        .filter((line) => line.length > 0)
        .map((line) => path.basename(line));
    }
    return [];
  }

  private async defaultFullscreenWindow(): Promise<string | null> {
    if (this.platform === "linux") return await probeLinuxFullscreen(this.execRunner);
    if (this.platform === "win32") return await probeWindowsFullscreen(this.execRunner);
    if (this.platform === "darwin") return await probeMacFullscreen(this.execRunner);
    return null;
  }
}

async function listLinuxProcesses(): Promise<string[]> {
  const names: string[] = [];
  let entries: string[] = [];
  try {
    entries = await readdir("/proc");
  } catch {
    return names;
  }
  await Promise.all(
    entries
      .filter((entry) => /^\d+$/.test(entry))
      .map(async (pid) => {
        const base = path.join("/proc", pid);
        try {
          const comm = (await readFile(path.join(base, "comm"), "utf8")).trim();
          if (comm) names.push(comm);
        } catch {
          // process disappeared
        }
        try {
          const cmdline = (await readFile(path.join(base, "cmdline"), "utf8"))
            .split("\0")
            .filter((part) => part.length > 0);
          for (const part of cmdline) {
            const baseName = path.basename(part);
            if (baseName && looksLikeBinary(baseName)) names.push(baseName);
          }
        } catch {
          // permission denied / disappeared
        }
      }),
  );
  return names;
}

function looksLikeBinary(value: string): boolean {
  return /^[A-Za-z0-9_.+-]+$/.test(value) && value.length <= 64;
}

async function probeLinuxFullscreen(execRunner: ExecRunner): Promise<string | null> {
  // Hyprland: activewindow -j exposes fullscreen state + class/title.
  const hypr = await safeRun(execRunner, "hyprctl", ["activewindow", "-j"]);
  if (hypr) {
    try {
      const parsed = JSON.parse(hypr.stdout) as Record<string, unknown>;
      const fullscreen = Number(parsed.fullscreen ?? 0);
      if (fullscreen > 0) {
        const parts = [parsed.class, parsed.title, parsed.initialClass]
          .filter((value): value is string => typeof value === "string" && value.length > 0);
        return parts.join(" ") || "fullscreen";
      }
      return null;
    } catch {
      // not Hyprland / malformed JSON — try X11 below
    }
  }

  const active = await safeRun(execRunner, "xprop", ["-root", "_NET_ACTIVE_WINDOW"]);
  if (!active || active.code !== 0) return null;
  const idMatch = /0x[0-9a-fA-F]+/.exec(active.stdout);
  if (!idMatch) return null;
  const windowId = idMatch[0];
  const props = await safeRun(execRunner, "xprop", [
    "-id",
    windowId,
    "_NET_WM_STATE",
    "WM_NAME",
    "WM_CLASS",
  ]);
  if (!props || props.code !== 0) return null;
  if (!props.stdout.includes("_NET_WM_STATE_FULLSCREEN")) return null;
  const classMatch = /WM_CLASS\(STRING\)\s*=\s*(.+)/.exec(props.stdout);
  const nameMatch = /WM_NAME\((?:STRING|UTF8_STRING)\)\s*=\s*(.+)/.exec(props.stdout);
  const value = [classMatch?.[1], nameMatch?.[1]]
    .filter((part): part is string => Boolean(part && part.trim().length > 0))
    .join(" ")
    .replace(/"/g, "")
    .trim();
  return value || "fullscreen";
}

async function probeWindowsFullscreen(execRunner: ExecRunner): Promise<string | null> {
  const script = [
    "$sig = @'",
    "using System;",
    "using System.Runtime.InteropServices;",
    "using System.Text;",
    "public static class OvoFg {",
    "  [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }",
    "  [DllImport(\"user32.dll\")] public static extern IntPtr GetForegroundWindow();",
    "  [DllImport(\"user32.dll\")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT rect);",
    "  [DllImport(\"user32.dll\")] public static extern int GetWindowText(IntPtr hWnd, StringBuilder text, int count);",
    "  [DllImport(\"user32.dll\")] public static extern int GetSystemMetrics(int nIndex);",
    "}",
    "'@",
    "Add-Type -TypeDefinition $sig",
    "$h = [OvoFg]::GetForegroundWindow()",
    "if ($h -eq [IntPtr]::Zero) { exit 1 }",
    "$r = New-Object OvoFg+RECT",
    "[void][OvoFg]::GetWindowRect($h, [ref]$r)",
    "$sw = [OvoFg]::GetSystemMetrics(0); $sh = [OvoFg]::GetSystemMetrics(1)",
    "if (($r.Right - $r.Left) -lt $sw -or ($r.Bottom - $r.Top) -lt $sh) { exit 2 }",
    "$sb = New-Object System.Text.StringBuilder 512",
    "[void][OvoFg]::GetWindowText($h, $sb, 512)",
    "Write-Output $sb.ToString()",
  ].join("\n");
  const result = await safeRun(execRunner, "powershell.exe", [
    "-NoProfile",
    "-NonInteractive",
    "-ExecutionPolicy",
    "Bypass",
    "-Command",
    script,
  ]);
  if (!result || result.code !== 0) return null;
  const title = result.stdout.trim();
  return title.length > 0 ? title : "fullscreen";
}

async function probeMacFullscreen(execRunner: ExecRunner): Promise<string | null> {
  const script = `
ObjC.import('AppKit');
ObjC.import('CoreGraphics');
const windows = ObjC.deepUnwrap($.CGWindowListCopyWindowInfo(
  $.kCGWindowListOptionOnScreenOnly | $.kCGWindowListExcludeDesktopElements,
  $.kCGNullWindowID
)) || [];
const screen = ObjC.deepUnwrap($.NSScreen.mainScreen.frame);
const sw = screen ? screen.size.width : 0;
const sh = screen ? screen.size.height : 0;
let found = null;
for (let i = 0; i < windows.length; i++) {
  const w = windows[i];
  if (!w || w.kCGWindowLayer !== 0) continue;
  const b = w.kCGWindowBounds;
  if (!b) continue;
  if (sw > 0 && sh > 0 && b.Width >= sw * 0.95 && b.Height >= sh * 0.95) {
    found = w.kCGWindowOwnerName || w.kCGWindowName || 'fullscreen';
    break;
  }
}
JSON.stringify(found);`;
  const result = await safeRun(execRunner, "osascript", ["-l", "JavaScript", "-e", script]);
  if (!result || result.code !== 0) return null;
  const value = result.stdout.trim();
  if (!value || value === "null") return null;
  try {
    const parsed = JSON.parse(value) as unknown;
    return typeof parsed === "string" && parsed.length > 0 ? parsed : null;
  } catch {
    return value.length > 0 ? value : null;
  }
}

async function safeRun(
  execRunner: ExecRunner,
  command: string,
  args: string[],
): Promise<{ stdout: string; stderr: string; code: number } | null> {
  try {
    return await execRunner(command, args);
  } catch {
    return null;
  }
}

function normalizeProcessList(raw: unknown[]): string[] {
  if (!Array.isArray(raw)) return [];
  const names: string[] = [];
  for (const item of raw) {
    if (typeof item === "string" && item.trim()) {
      names.push(item.trim());
    } else if (item && typeof item === "object") {
      const record = item as Record<string, unknown>;
      const value = record.name ?? record.comm ?? record.process ?? record.exe ?? record.cmdline;
      if (typeof value === "string" && value.trim()) {
        names.push(path.basename(value.trim()));
      }
    }
  }
  return names;
}

function normalizeWindowValue(value: unknown): string | null {
  if (typeof value === "string") return value.trim() || null;
  if (value === true) return "fullscreen";
  if (Array.isArray(value)) {
    for (const item of value) {
      const normalized = normalizeWindowValue(item);
      if (normalized) return normalized;
    }
    return null;
  }
  if (value && typeof value === "object") {
    const record = value as Record<string, unknown>;
    const fullscreen = record.fullscreen;
    if (
      fullscreen === false ||
      fullscreen === 0 ||
      fullscreen === undefined && record.isFullscreen === false
    ) {
      return null;
    }
    const parts = [record.class, record.title, record.name, record.app, record.process]
      .filter((part): part is string => typeof part === "string" && part.length > 0);
    return parts.join(" ").trim() || null;
  }
  return null;
}

function cloneStatus(status: GameGuardStatus): GameGuardStatus {
  return {
    blocked: status.blocked,
    ...(status.reason ? { reason: status.reason } : {}),
    ...(status.detected ? { detected: [...status.detected] } : {}),
  };
}
