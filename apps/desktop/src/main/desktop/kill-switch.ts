/**
 * Local kill-switch (M4 desktop shell) — dormant when idle (zero global
 * shortcuts, zero timers). When GUI automation is armed it registers Escape
 * (double-press within 1000ms by default, or single-press mode), tracks
 * injected cursor targets vs human pointer movement (>24px tolerance), and
 * stops automation immediately on takeover.
 *
 * Electron's `globalShortcut` is injected so tests run headlessly. On Linux
 * Wayland or elevated Windows windows the OS may refuse the global Escape
 * hook; `platformNote` states honestly that the overlay / UI Stop button is
 * the guaranteed fallback.
 */

export interface KillSwitchPoint {
  x: number;
  y: number;
}

/** Minimal structural subset of Electron's globalShortcut module. */
export interface GlobalShortcutLike {
  register(accelerator: string, callback: () => void): boolean;
  unregister(accelerator: string): void;
  unregisterAll(): void;
}

export type KillSwitchMode = "double" | "single";

export const KILL_SWITCH_DOUBLE_WINDOW_MS = 1000;
export const KILL_SWITCH_CURSOR_TOLERANCE_PX = 24;
export const KILL_SWITCH_ESC_ACCELERATOR = "Escape";

export interface KillSwitchState {
  armed: boolean;
  mode: KillSwitchMode;
  shortcutRegistered: boolean;
  pausedByHuman: boolean;
  pausedReason: string | null;
  platformNote: string;
}

export interface KillSwitchPlatformNoteInput {
  platform?: NodeJS.Platform;
  env?: NodeJS.ProcessEnv;
  elevatedWindows?: boolean;
  shortcutAttempted?: boolean;
  shortcutRegistered?: boolean;
}

export function buildKillSwitchPlatformNote(
  input: KillSwitchPlatformNoteInput,
): string {
  const platform = input.platform ?? process.platform;
  const env = input.env ?? process.env;
  const wayland =
    platform === "linux" &&
    (String(env.XDG_SESSION_TYPE ?? "").toLowerCase() === "wayland" ||
      Boolean(env.WAYLAND_DISPLAY));
  if (wayland) {
    return "Linux Wayland may block the global Escape hook — the overlay/UI Stop button is always available as a guaranteed fallback.";
  }
  if (platform === "win32" && input.elevatedWindows === true) {
    return "Elevated Windows windows may block the global Escape hook — the overlay/UI Stop button is always available as a guaranteed fallback.";
  }
  if (input.shortcutAttempted === true && input.shortcutRegistered === false) {
    return "Global Escape shortcut could not be registered — the overlay/UI Stop button is always available as a guaranteed fallback.";
  }
  return "Esc double-press stops automation (the overlay/UI Stop button is always available).";
}

export interface KillSwitchOptions {
  globalShortcut: GlobalShortcutLike;
  onAbort?: (reason: string) => void;
  onStateChange?: (state: KillSwitchState) => void;
  mode?: KillSwitchMode;
  doubleWindowMs?: number;
  cursorTolerancePx?: number;
  /** Optional cursor poller; when supplied (with `pollIntervalMs`) armed
   *  automation polls for human pointer takeover. */
  getCursorPoint?: () => KillSwitchPoint | null;
  /** Poll interval while armed (default 250ms when getCursorPoint is given;
   *  pass null to disable the timer and poll manually). */
  pollIntervalMs?: number | null;
  now?: () => number;
  platform?: NodeJS.Platform;
  env?: NodeJS.ProcessEnv;
  elevatedWindows?: boolean;
}

function isFinitePoint(point: KillSwitchPoint | null | undefined): point is KillSwitchPoint {
  return (
    point !== null &&
    point !== undefined &&
    typeof point.x === "number" &&
    typeof point.y === "number" &&
    Number.isFinite(point.x) &&
    Number.isFinite(point.y)
  );
}

export class KillSwitch {
  private readonly shortcut: GlobalShortcutLike;
  private readonly options: KillSwitchOptions;
  private mode: KillSwitchMode;
  private readonly doubleWindowMs: number;
  private readonly cursorTolerancePx: number;
  private readonly now: () => number;
  private readonly listeners = new Set<(state: KillSwitchState) => void>();

  private abortCallback: ((reason: string) => void) | null;
  private armed = false;
  private shortcutAttempted = false;
  private shortcutRegistered = false;
  private pausedByHuman = false;
  private pausedReason: string | null = null;
  private destroyed = false;

  private lastEscAt: number | null = null;
  private lastKnownPoint: KillSwitchPoint | null = null;
  private pollTimer: ReturnType<typeof setInterval> | null = null;

  constructor(options: KillSwitchOptions) {
    this.options = options;
    this.shortcut = options.globalShortcut;
    this.abortCallback = options.onAbort ?? null;
    this.mode = options.mode ?? "double";
    this.doubleWindowMs = Math.max(
      0,
      options.doubleWindowMs ?? KILL_SWITCH_DOUBLE_WINDOW_MS,
    );
    this.cursorTolerancePx = Math.max(
      0,
      options.cursorTolerancePx ?? KILL_SWITCH_CURSOR_TOLERANCE_PX,
    );
    this.now = options.now ?? (() => Date.now());
    // Dormant while idle: NO globalShortcut registration and NO timers here.
  }

  get platformNote(): string {
    return buildKillSwitchPlatformNote({
      platform: this.options.platform,
      env: this.options.env,
      elevatedWindows: this.options.elevatedWindows,
      shortcutAttempted: this.shortcutAttempted,
      shortcutRegistered: this.shortcutRegistered,
    });
  }

  getState(): KillSwitchState {
    return {
      armed: this.armed,
      mode: this.mode,
      shortcutRegistered: this.shortcutRegistered,
      pausedByHuman: this.pausedByHuman,
      pausedReason: this.pausedReason,
      platformNote: this.platformNote,
    };
  }

  subscribe(listener: (state: KillSwitchState) => void): () => void {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  setAbortCallback(callback: ((reason: string) => void) | null): void {
    this.abortCallback = callback;
  }

  setStateListener(listener: ((state: KillSwitchState) => void) | null): void {
    this.listeners.clear();
    if (listener) this.listeners.add(listener);
  }

  isArmed(): boolean {
    return this.armed;
  }

  /** Arm the kill-switch for active GUI automation. */
  arm(options: { mode?: KillSwitchMode } = {}): boolean {
    if (this.destroyed) return false;
    if (options.mode) this.mode = options.mode;
    if (this.armed) return this.shortcutRegistered;
    this.armed = true;
    this.pausedByHuman = false;
    this.pausedReason = null;
    this.lastEscAt = null;
    this.lastKnownPoint = this.readCursorPoint() ?? this.lastKnownPoint;

    this.shortcutAttempted = true;
    try {
      this.shortcutRegistered = Boolean(
        this.shortcut.register(KILL_SWITCH_ESC_ACCELERATOR, () => {
          this.handleEscape();
        }),
      );
    } catch {
      this.shortcutRegistered = false;
    }

    if (
      this.options.getCursorPoint &&
      this.options.pollIntervalMs !== null
    ) {
      const interval = Math.max(1, this.options.pollIntervalMs ?? 250);
      this.pollTimer = setInterval(() => {
        this.pollHumanTakeover();
      }, interval);
    }

    this.emit();
    return this.shortcutRegistered;
  }

  /** Disarm shortcuts + polling timers (safe to call when already idle). */
  disarm(): void {
    const wasActive =
      this.armed ||
      this.shortcutRegistered ||
      this.shortcutAttempted ||
      this.pollTimer !== null;
    this.cleanup(true);
    this.armed = false;
    this.shortcutRegistered = false;
    this.lastEscAt = null;
    if (wasActive) this.emit();
  }

  /** Record a cursor target injected by automation (ignored for takeover). */
  markInjectedPoint(x: number, y: number): void {
    if (!Number.isFinite(x) || !Number.isFinite(y)) return;
    this.lastKnownPoint = { x, y };
  }

  /**
   * Compare the current pointer to the last injected/known position. Only a
   * movement beyond the tolerance (>24px default) counts as human takeover.
   */
  pollHumanTakeover(point?: KillSwitchPoint | null): boolean {
    if (this.destroyed || !this.armed) return false;
    const current = isFinitePoint(point) ? point : this.readCursorPoint();
    if (!isFinitePoint(current)) return false;
    if (!this.lastKnownPoint) {
      this.lastKnownPoint = { x: current.x, y: current.y };
      return false;
    }
    const distance = Math.hypot(
      current.x - this.lastKnownPoint.x,
      current.y - this.lastKnownPoint.y,
    );
    if (distance > this.cursorTolerancePx) {
      this.triggerStop("paused_by_human");
      return true;
    }
    return false;
  }

  /**
   * Human stop: invoke the abort callback immediately, disarm shortcuts/timers
   * and emit the latched paused state.
   */
  triggerStop(reason: string = "paused_by_human"): KillSwitchState {
    const effectiveReason = reason || "paused_by_human";
    this.pausedByHuman = true;
    this.pausedReason = effectiveReason;
    this.cleanup(true);
    this.armed = false;
    this.shortcutRegistered = false;
    this.lastEscAt = null;
    try {
      this.abortCallback?.(effectiveReason);
    } catch {
      // The kill-switch must still disarm/emit even if the callback throws.
    }
    this.emit();
    return this.getState();
  }

  destroy(): void {
    if (this.destroyed) return;
    this.destroyed = true;
    this.cleanup(true);
    this.armed = false;
    this.shortcutRegistered = false;
    this.lastEscAt = null;
    this.listeners.clear();
    this.abortCallback = null;
  }

  private handleEscape(): void {
    if (!this.armed || this.destroyed) return;
    if (this.mode === "single") {
      this.triggerStop("paused_by_human");
      return;
    }
    const now = this.now();
    if (this.lastEscAt !== null && now - this.lastEscAt <= this.doubleWindowMs) {
      this.lastEscAt = null;
      this.triggerStop("paused_by_human");
      return;
    }
    this.lastEscAt = now;
  }

  private readCursorPoint(): KillSwitchPoint | null {
    try {
      const point = this.options.getCursorPoint?.() ?? null;
      return isFinitePoint(point) ? { x: point.x, y: point.y } : null;
    } catch {
      return null;
    }
  }

  private cleanup(force = false): void {
    if (this.pollTimer !== null) {
      clearInterval(this.pollTimer);
      this.pollTimer = null;
    }
    if (force || this.shortcutRegistered || this.shortcutAttempted) {
      try {
        this.shortcut.unregister(KILL_SWITCH_ESC_ACCELERATOR);
      } catch {
        // best effort
      }
      try {
        this.shortcut.unregisterAll();
      } catch {
        // best effort
      }
    }
    this.shortcutAttempted = false;
  }

  private emit(): void {
    const state = this.getState();
    for (const listener of [...this.listeners]) {
      try {
        listener(state);
      } catch {
        // ignore listener failures
      }
    }
    try {
      this.options.onStateChange?.(state);
    } catch {
      // ignore listener failures
    }
  }
}
