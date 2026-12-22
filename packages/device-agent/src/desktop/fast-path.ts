/**
 * FastPath — deterministic, argv-only local command dispatcher for the seven
 * desktop fast actions. No shell interpolation: every command is an executable
 * plus an argv array, and targets are validated against shell metacharacters.
 */

import {
  defaultExecRunner,
  FAST_ACTIONS,
  type DesktopToolResult,
  type ExecRunner,
  type FastActionName,
} from "./types";

export interface FastActionSpec {
  action: FastActionName;
  requiresConfirm: boolean;
  mutating: boolean;
  requiresTarget: boolean;
}

const SPECS: Record<FastActionName, FastActionSpec> = {
  open_app: { action: "open_app", requiresConfirm: false, mutating: true, requiresTarget: true },
  focus_window: {
    action: "focus_window",
    requiresConfirm: false,
    mutating: true,
    requiresTarget: true,
  },
  media_play_pause: {
    action: "media_play_pause",
    requiresConfirm: false,
    mutating: true,
    requiresTarget: false,
  },
  volume_mute: { action: "volume_mute", requiresConfirm: false, mutating: true, requiresTarget: false },
  copy: { action: "copy", requiresConfirm: false, mutating: true, requiresTarget: false },
  paste: { action: "paste", requiresConfirm: false, mutating: true, requiresTarget: false },
  lock_screen: { action: "lock_screen", requiresConfirm: true, mutating: true, requiresTarget: false },
};

const SHELL_METACHARACTERS = /[;&|`$<>\\"'(){}\[\]!*?~\n\r\t\0]/;
const MAX_TARGET_LENGTH = 256;

export function isFastActionName(value: unknown): value is FastActionName {
  return typeof value === "string" && (FAST_ACTIONS as readonly string[]).includes(value);
}

export function getFastActionSpec(action: string): FastActionSpec | null {
  if (!isFastActionName(action)) return null;
  return SPECS[action];
}

export function fastActionRequiresConfirm(action: string): boolean {
  return getFastActionSpec(action)?.requiresConfirm ?? false;
}

export type TargetValidation = { ok: true; target?: string } | { ok: false; reason: string };

/**
 * Validate an action target: no shell metacharacters, no control characters,
 * bounded length, and no leading dash (argv option injection).
 */
export function validateFastActionTarget(target: string | undefined): TargetValidation {
  if (target === undefined || target === null) return { ok: true };
  const trimmed = String(target).trim();
  if (trimmed.length === 0) return { ok: true };
  if (trimmed.length > MAX_TARGET_LENGTH) {
    return { ok: false, reason: "target_too_long" };
  }
  if (SHELL_METACHARACTERS.test(trimmed)) {
    return { ok: false, reason: "unsafe_target_characters" };
  }
  if (trimmed.startsWith("-")) {
    return { ok: false, reason: "unsafe_target_option" };
  }
  return { ok: true, target: trimmed };
}

export class FastPath {
  readonly platform: string;

  private readonly execRunner: ExecRunner;

  constructor(platform?: string, execRunner?: ExecRunner) {
    this.platform = platform ?? process.platform;
    this.execRunner = execRunner ?? defaultExecRunner;
  }

  requiresConfirm(action: string): boolean {
    return fastActionRequiresConfirm(action);
  }

  async execute(action: string, target?: string): Promise<DesktopToolResult> {
    const spec = getFastActionSpec(action);
    if (!spec) {
      return { ok: false, error: "adapter_unavailable", reason: `unknown fast action: ${action}` };
    }
    const validation = validateFastActionTarget(target);
    if (!validation.ok) {
      return { ok: false, error: "adapter_unavailable", reason: validation.reason };
    }
    if (spec.requiresTarget && !validation.target) {
      return { ok: false, error: "adapter_unavailable", reason: "target_required" };
    }

    let invocation: Invocation;
    try {
      invocation = this.buildInvocation(spec.action, validation.target);
    } catch (error) {
      return {
        ok: false,
        error: "adapter_unavailable",
        reason: error instanceof Error ? error.message : String(error),
      };
    }

    try {
      const result = await this.execRunner(invocation.command, invocation.args, {
        ...(invocation.env ? { env: { ...process.env, ...invocation.env } } : {}),
      });
      if (result.code !== 0) {
        return {
          ok: false,
          error: "adapter_unavailable",
          reason: result.stderr.trim() || `${invocation.command} exited with ${result.code}`,
        };
      }
      return {
        ok: true,
        action: spec.action,
        ...(validation.target ? { target: validation.target } : {}),
      };
    } catch (error) {
      return {
        ok: false,
        error: "adapter_unavailable",
        reason: error instanceof Error ? error.message : String(error),
      };
    }
  }

  private buildInvocation(action: FastActionName, target?: string): Invocation {
    if (this.platform === "win32") return this.buildWindowsInvocation(action, target);
    if (this.platform === "darwin") return this.buildMacInvocation(action, target);
    return this.buildLinuxInvocation(action, target);
  }

  private buildLinuxInvocation(action: FastActionName, target?: string): Invocation {
    switch (action) {
      case "open_app":
        return { command: "xdg-open", args: [target ?? ""] };
      case "focus_window":
        return { command: "wmctrl", args: ["-a", target ?? ""] };
      case "media_play_pause":
        return { command: "playerctl", args: ["play-pause"] };
      case "volume_mute":
        return { command: "wpctl", args: ["set-mute", "@DEFAULT_AUDIO_SINK@", "toggle"] };
      case "copy":
        return { command: "xdotool", args: ["key", "--clearmodifiers", "ctrl+c"] };
      case "paste":
        return { command: "xdotool", args: ["key", "--clearmodifiers", "ctrl+v"] };
      case "lock_screen":
        return { command: "loginctl", args: ["lock-session"] };
    }
  }

  private buildWindowsInvocation(action: FastActionName, target?: string): Invocation {
    const ps = (script: string, env?: Record<string, string>): Invocation => ({
      command: "powershell.exe",
      args: ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
      ...(env ? { env } : {}),
    });
    switch (action) {
      case "open_app":
        return ps("Start-Process -FilePath $env:OVO_FAST_TARGET", {
          OVO_FAST_TARGET: target ?? "",
        });
      case "focus_window":
        return ps(
          "$ws = New-Object -ComObject WScript.Shell; [void]$ws.AppActivate($env:OVO_FAST_TARGET)",
          { OVO_FAST_TARGET: target ?? "" },
        );
      case "media_play_pause":
        return ps("(New-Object -ComObject WScript.Shell).SendKeys([char]179)");
      case "volume_mute":
        return ps("(New-Object -ComObject WScript.Shell).SendKeys([char]173)");
      case "copy":
        return ps("(New-Object -ComObject WScript.Shell).SendKeys('^c')");
      case "paste":
        return ps("(New-Object -ComObject WScript.Shell).SendKeys('^v')");
      case "lock_screen":
        return { command: "rundll32.exe", args: ["user32.dll,LockWorkStation"] };
    }
  }

  private buildMacInvocation(action: FastActionName, target?: string): Invocation {
    switch (action) {
      case "open_app":
        return { command: "open", args: ["-a", target ?? ""] };
      case "focus_window":
        return {
          command: "osascript",
          args: [
            "-e",
            'on run argv\n  tell application "System Events" to set frontmost of first process whose name is (item 1 of argv) to true\nend run',
            target ?? "",
          ],
        };
      case "media_play_pause":
        return {
          command: "osascript",
          args: ["-e", 'tell application "System Events" to key code 16'],
        };
      case "volume_mute":
        return {
          command: "osascript",
          args: [
            "-e",
            'set volume output muted not (output muted of (get volume settings))',
          ],
        };
      case "copy":
        return {
          command: "osascript",
          args: [
            "-e",
            'tell application "System Events" to keystroke "c" using command down',
          ],
        };
      case "paste":
        return {
          command: "osascript",
          args: [
            "-e",
            'tell application "System Events" to keystroke "v" using command down',
          ],
        };
      case "lock_screen":
        return {
          command: "osascript",
          args: [
            "-e",
            'tell application "System Events" to keystroke "q" using {command down, control down}',
          ],
        };
    }
  }
}

/** Aliases kept for callers that name the dispatcher explicitly. */
export const FastPathDispatcher = FastPath;
export const FastPathExecutor = FastPath;

export function createFastPath(platform?: string, execRunner?: ExecRunner): FastPath {
  return new FastPath(platform, execRunner);
}

export async function executeFastAction(
  action: string,
  target?: string,
  platform?: string,
  execRunner?: ExecRunner,
): Promise<DesktopToolResult> {
  return new FastPath(platform, execRunner).execute(action, target);
}

interface Invocation {
  command: string;
  args: string[];
  env?: Record<string, string>;
}
