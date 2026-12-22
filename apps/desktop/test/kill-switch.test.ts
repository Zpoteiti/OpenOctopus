/** Local kill-switch: dormant when idle, double/single Esc, cursor takeover. */

import { afterEach, describe, expect, it, vi } from "vitest";

import {
  KILL_SWITCH_CURSOR_TOLERANCE_PX,
  KillSwitch,
  buildKillSwitchPlatformNote,
  type GlobalShortcutLike,
} from "../src/main/desktop/kill-switch";

class FakeGlobalShortcut implements GlobalShortcutLike {
  registered = new Map<string, () => void>();
  fail = false;
  register = vi.fn((accelerator: string, callback: () => void) => {
    if (this.fail) return false;
    this.registered.set(accelerator, callback);
    return true;
  });
  unregister = vi.fn((accelerator: string) => {
    this.registered.delete(accelerator);
  });
  unregisterAll = vi.fn(() => {
    this.registered.clear();
  });

  trigger(accelerator = "Escape"): void {
    this.registered.get(accelerator)?.();
  }
}

describe("local kill-switch", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("is dormant when idle (zero global shortcuts, zero timers)", () => {
    const shortcut = new FakeGlobalShortcut();
    const setIntervalSpy = vi.spyOn(globalThis, "setInterval");
    const ks = new KillSwitch({
      globalShortcut: shortcut,
      getCursorPoint: () => ({ x: 10, y: 10 }),
    });
    expect(shortcut.register).not.toHaveBeenCalled();
    expect(shortcut.unregister).not.toHaveBeenCalled();
    expect(shortcut.unregisterAll).not.toHaveBeenCalled();
    expect(setIntervalSpy).not.toHaveBeenCalled();
    expect(ks.isArmed()).toBe(false);
  });

  it("requires a double Esc within 1000ms and invokes abort(paused_by_human)", () => {
    const shortcut = new FakeGlobalShortcut();
    const onAbort = vi.fn();
    let now = 0;
    const ks = new KillSwitch({
      globalShortcut: shortcut,
      onAbort,
      now: () => now,
    });

    expect(ks.arm()).toBe(true);
    expect(shortcut.register).toHaveBeenCalledWith("Escape", expect.any(Function));

    now = 100;
    shortcut.trigger();
    expect(onAbort).not.toHaveBeenCalled();
    expect(ks.isArmed()).toBe(true);

    now = 1100; // exactly 1000ms later -> within the double window
    shortcut.trigger();
    expect(onAbort).toHaveBeenCalledWith("paused_by_human");
    expect(ks.isArmed()).toBe(false);
    expect(ks.getState().pausedByHuman).toBe(true);
    expect(ks.getState().pausedReason).toBe("paused_by_human");
    expect(shortcut.unregister).toHaveBeenCalledWith("Escape");
    expect(shortcut.unregisterAll).toHaveBeenCalled();
  });

  it("resets a single Esc that arrives past the 1000ms window", () => {
    const shortcut = new FakeGlobalShortcut();
    const onAbort = vi.fn();
    let now = 0;
    const ks = new KillSwitch({
      globalShortcut: shortcut,
      onAbort,
      now: () => now,
    });
    ks.arm();

    shortcut.trigger();
    now = 1001; // past 1000ms -> resets, does NOT stop
    shortcut.trigger();
    expect(onAbort).not.toHaveBeenCalled();
    expect(ks.isArmed()).toBe(true);

    now = 1500; // 499ms after reset -> double press triggers stop
    shortcut.trigger();
    expect(onAbort).toHaveBeenCalledWith("paused_by_human");
    expect(ks.isArmed()).toBe(false);
  });

  it("supports single-press mode", () => {
    const shortcut = new FakeGlobalShortcut();
    const onAbort = vi.fn();
    const ks = new KillSwitch({
      globalShortcut: shortcut,
      mode: "single",
      onAbort,
    });
    ks.arm();
    shortcut.trigger();
    expect(onAbort).toHaveBeenCalledTimes(1);
    expect(ks.getState().mode).toBe("single");
  });

  it("ignores injected click points but triggers on human cursor movement >24px", () => {
    const shortcut = new FakeGlobalShortcut();
    const onAbort = vi.fn();
    const ks = new KillSwitch({ globalShortcut: shortcut, onAbort });
    ks.arm();
    ks.markInjectedPoint(100, 100);

    // Small pointer jitter (<= 24px) is not human takeover.
    expect(ks.pollHumanTakeover({ x: 110, y: 110 })).toBe(false);
    expect(
      ks.pollHumanTakeover({
        x: 100 + KILL_SWITCH_CURSOR_TOLERANCE_PX,
        y: 100,
      }),
    ).toBe(false);
    expect(onAbort).not.toHaveBeenCalled();

    // Movement beyond tolerance triggers takeover immediately.
    expect(
      ks.pollHumanTakeover({
        x: 100 + KILL_SWITCH_CURSOR_TOLERANCE_PX + 1,
        y: 100,
      }),
    ).toBe(true);
    expect(onAbort).toHaveBeenCalledWith("paused_by_human");
    expect(ks.isArmed()).toBe(false);

    // After stop, polling is inert.
    expect(ks.pollHumanTakeover({ x: 900, y: 900 })).toBe(false);
  });

  it("disarm/destroy unregister the Escape shortcut and clear timers", () => {
    vi.useFakeTimers();
    const shortcut = new FakeGlobalShortcut();
    const onAbort = vi.fn();
    let cursor = { x: 0, y: 0 };
    const ks = new KillSwitch({
      globalShortcut: shortcut,
      onAbort,
      getCursorPoint: () => cursor,
      pollIntervalMs: 100,
    });
    ks.arm();
    expect(shortcut.register).toHaveBeenCalledTimes(1);
    ks.disarm();
    expect(shortcut.unregister).toHaveBeenCalledWith("Escape");
    expect(shortcut.unregisterAll).toHaveBeenCalled();
    expect(ks.isArmed()).toBe(false);
    expect(ks.getState().shortcutRegistered).toBe(false);

    // Timer was cleared: moving the cursor no longer triggers after disarm.
    cursor = { x: 500, y: 500 };
    vi.advanceTimersByTime(1000);
    expect(onAbort).not.toHaveBeenCalled();

    ks.arm();
    const unregisterCalls = shortcut.unregister.mock.calls.length;
    const unregisterAllCalls = shortcut.unregisterAll.mock.calls.length;
    ks.destroy();
    expect(shortcut.unregister.mock.calls.length).toBeGreaterThan(unregisterCalls);
    expect(shortcut.unregisterAll.mock.calls.length).toBeGreaterThan(unregisterAllCalls);
    expect(ks.arm()).toBe(false);
  });

  it("reports honest platformNote fallbacks for Wayland / elevated Windows / failed hook", () => {
    expect(
      buildKillSwitchPlatformNote({
        platform: "linux",
        env: { XDG_SESSION_TYPE: "wayland" },
      }),
    ).toMatch(/Wayland.*overlay\/UI Stop.*fallback/);
    expect(
      buildKillSwitchPlatformNote({
        platform: "linux",
        env: { WAYLAND_DISPLAY: "wayland-0" },
      }),
    ).toMatch(/Wayland/);
    expect(
      buildKillSwitchPlatformNote({
        platform: "win32",
        elevatedWindows: true,
        env: {},
      }),
    ).toMatch(/Elevated Windows.*overlay\/UI Stop.*fallback/);

    const shortcut = new FakeGlobalShortcut();
    shortcut.fail = true;
    const ks = new KillSwitch({ globalShortcut: shortcut });
    expect(ks.arm()).toBe(false);
    expect(ks.platformNote).toMatch(/overlay\/UI Stop.*fallback/);
  });

  it("triggerStop invokes the abort callback and disarms", () => {
    const shortcut = new FakeGlobalShortcut();
    const onAbort = vi.fn();
    const onStateChange = vi.fn();
    const ks = new KillSwitch({
      globalShortcut: shortcut,
      onAbort,
      onStateChange,
    });
    ks.arm();
    const state = ks.triggerStop("stopped_by_user");
    expect(onAbort).toHaveBeenCalledWith("stopped_by_user");
    expect(state.armed).toBe(false);
    expect(state.pausedByHuman).toBe(true);
    expect(state.pausedReason).toBe("stopped_by_user");
    expect(onStateChange).toHaveBeenCalled();
    expect(shortcut.unregisterAll).toHaveBeenCalled();
  });
});
