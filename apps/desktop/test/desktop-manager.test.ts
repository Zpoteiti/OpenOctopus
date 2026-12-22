/** DesktopControlManager: defaults, policy floor, stop latch, controller wiring. */

import { describe, expect, it, vi } from "vitest";

import type { DesktopControlState } from "../src/shared/ipc-contract";
import {
  defaultDesktopPreferences,
  type DesktopPreferences,
} from "../src/main/config-store";
import type { SecurityPolicy } from "../src/main/security-policy";
import type {
  LocalConfirmRequest,
  LocalConfirmResult,
} from "../src/main/desktop/confirm";
import type {
  DesktopControllerLike,
  DesktopControllerConfig,
} from "../src/main/desktop/controller";
import {
  KillSwitch,
  type GlobalShortcutLike,
} from "../src/main/desktop/kill-switch";
import {
  DesktopControlManager,
  type DesktopConfirmLike,
  type DesktopOverlayLike,
} from "../src/main/desktop/manager";

class FakeGlobalShortcut implements GlobalShortcutLike {
  registered = new Map<string, () => void>();
  register = vi.fn((accelerator: string, callback: () => void) => {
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

function makeFakeOverlay() {
  return {
    show: vi.fn(),
    update: vi.fn(),
    hide: vi.fn(),
    destroy: vi.fn(),
  } satisfies DesktopOverlayLike;
}

function makeFakeConfirm() {
  const requests: LocalConfirmRequest[] = [];
  const confirm: DesktopConfirmLike = {
    request: vi.fn(async (request: LocalConfirmRequest) => {
      requests.push(request);
      return { approved: true, reason: "approved" } as LocalConfirmResult;
    }),
    destroy: vi.fn(),
  };
  return { confirm, requests };
}

function makeFakeController() {
  const calls: string[] = [];
  const configs: DesktopControllerConfig[] = [];
  const controller: DesktopControllerLike = {
    configure: vi.fn((config: DesktopControllerConfig) => {
      configs.push(config);
      calls.push(`configure:${config.allowScreen}:${config.allowInput}`);
    }),
    setAllowScreen: vi.fn((allow: boolean) => calls.push(`screen:${allow}`)),
    setAllowInput: vi.fn((allow: boolean) => calls.push(`input:${allow}`)),
    setConfirmCallback: vi.fn(),
    setOnStatus: vi.fn(),
    stop: vi.fn(() => calls.push("stop")),
  };
  return { controller, calls, configs };
}

function makeManager(options: {
  policy?: SecurityPolicy;
  preferences?: DesktopPreferences;
  controller?: DesktopControllerLike;
} = {}) {
  const shortcut = new FakeGlobalShortcut();
  const killSwitch = new KillSwitch({ globalShortcut: shortcut });
  const overlay = makeFakeOverlay();
  const { confirm, requests } = makeFakeConfirm();
  const states: DesktopControlState[] = [];
  const saved: DesktopPreferences[] = [];
  let stored = options.preferences ?? defaultDesktopPreferences();
  const manager = new DesktopControlManager({
    policy: options.policy,
    loadPreferences: () => stored,
    savePreferences: (preferences) => {
      stored = preferences;
      saved.push(preferences);
    },
    overlay,
    confirm,
    killSwitch,
    controller: options.controller,
    onStateChange: (state) => states.push(state),
  });
  return {
    manager,
    shortcut,
    killSwitch,
    overlay,
    confirm,
    requests,
    states,
    saved,
    getStored: () => stored,
  };
}

describe("DesktopControlManager", () => {
  it("exposes secure defaults: allowScreen=false, allowInput=false, gameGuard=true, confirmExecLocally=false", () => {
    const { manager } = makeManager();
    const state = manager.getState();
    expect(state.allowScreen).toBe(false);
    expect(state.allowInput).toBe(false);
    expect(state.gameGuardEnabled).toBe(true);
    expect(state.confirmExecLocally).toBe(false);
    expect(state.confirmExecPolicyLocked).toBe(false);
    expect(state.active).toBe(false);
    expect(state.pausedByHuman).toBe(false);
    expect(state.pausedReason).toBeNull();
    expect(state.lastAction).toBeNull();
    expect(typeof state.platformNote).toBe("string");
  });

  it("locks confirmExecLocally on when the managed policy requires it", () => {
    const { manager, saved } = makeManager({
      policy: { confirmExecLocally: true },
    });
    let state = manager.getState();
    expect(state.confirmExecLocally).toBe(true);
    expect(state.confirmExecPolicyLocked).toBe(true);

    state = manager.setConfig({ confirmExecLocally: false, allowInput: true });
    expect(state.confirmExecLocally).toBe(true);
    expect(state.confirmExecPolicyLocked).toBe(true);
    expect(state.allowInput).toBe(true);
    expect(saved.at(-1)?.confirmExecLocally).toBe(true);

    // Without a policy, the user can turn it off again.
    const unlocked = makeManager();
    expect(unlocked.manager.setConfig({ confirmExecLocally: true }).confirmExecLocally).toBe(true);
    expect(unlocked.manager.setConfig({ confirmExecLocally: false }).confirmExecLocally).toBe(false);
    expect(unlocked.manager.getState().confirmExecPolicyLocked).toBe(false);
  });

  it("persists config patches, updates controller permissions and emits state changes", () => {
    const { controller } = makeFakeController();
    const { manager, states, saved } = makeManager({ controller });
    const initialStates = states.length;

    const state = manager.setConfig({
      allowScreen: true,
      allowInput: true,
      gameGuardEnabled: false,
    });
    expect(state.allowScreen).toBe(true);
    expect(state.allowInput).toBe(true);
    expect(state.gameGuardEnabled).toBe(false);
    expect(saved.at(-1)).toMatchObject({
      allowScreen: true,
      allowInput: true,
      gameGuardEnabled: false,
      confirmExecLocally: false,
    });
    expect(states.length).toBeGreaterThan(initialStates);
    expect(states.at(-1)).toMatchObject({ allowScreen: true, allowInput: true });
    expect(controller.configure).toHaveBeenCalled();
    expect(controller.configure).toHaveBeenLastCalledWith(
      expect.objectContaining({ allowScreen: true, allowInput: true }),
    );
  });

  it("stop() emits a state change, latches pausedByHuman and stops the controller", () => {
    const { controller } = makeFakeController();
    const { manager, states, overlay } = makeManager({ controller });

    const state = manager.stop();
    expect(state.active).toBe(false);
    expect(state.pausedByHuman).toBe(true);
    expect(state.pausedReason).toBe("stopped_by_user");
    expect(states.at(-1)).toMatchObject({
      pausedByHuman: true,
      pausedReason: "stopped_by_user",
    });
    expect(controller.stop).toHaveBeenCalled();
    expect(overlay.hide).toHaveBeenCalled();
  });

  it("arms the kill-switch while active and latches paused_by_human on Esc takeover", () => {
    const { manager, shortcut, killSwitch, states, overlay } = makeManager();
    manager.handleControllerStatus({ active: true, action: "正在点击「登录」" });
    expect(manager.getState().active).toBe(true);
    expect(manager.getState().lastAction).toBe("正在点击「登录」");
    expect(killSwitch.isArmed()).toBe(true);

    shortcut.trigger("Escape");
    expect(killSwitch.isArmed()).toBe(true); // first Esc only arms the double-press
    shortcut.trigger("Escape");
    expect(killSwitch.isArmed()).toBe(false);
    expect(manager.getState().pausedByHuman).toBe(true);
    expect(manager.getState().pausedReason).toBe("paused_by_human");
    expect(manager.getState().active).toBe(false);
    expect(overlay.hide).toHaveBeenCalled();
    expect(states.at(-1)?.pausedByHuman).toBe(true);
  });

  it("routes exec/desktop actions through local confirm only when required", async () => {
    const { manager, requests } = makeManager();
    await expect(
      manager.confirmAction({ toolName: "device_exec", targetWindow: "Terminal" }),
    ).resolves.toEqual({ approved: true, reason: "approved" });
    expect(requests).toHaveLength(0);

    // Dangerous hotkeys always confirm even with confirmExecLocally off.
    await manager.confirmAction({
      toolName: "desktop_input_hotkey",
      targetWindow: "System",
      isDangerousHotkey: true,
      arguments: { hotkey: "Ctrl+Q" },
    });
    expect(requests).toHaveLength(1);

    manager.setConfig({ confirmExecLocally: true });
    await manager.confirmAction({ toolName: "device_exec", targetWindow: "Terminal" });
    expect(requests).toHaveLength(2);
    await manager.confirmAction({ toolName: "desktop_input_click", targetWindow: "Browser" });
    expect(requests).toHaveLength(3);
    await manager.confirmAction({ toolName: "desktop_fast_action", targetWindow: "Browser" });
    expect(requests).toHaveLength(4);
    await manager.confirmAction({ toolName: "device_file_read", targetWindow: "Browser" });
    expect(requests).toHaveLength(4);
  });

  it("exposes controller hooks and overlay show/hide", () => {
    const { manager, overlay } = makeManager();
    const hooks = manager.getControllerHooks();
    expect(hooks.allowScreen()).toBe(false);
    expect(hooks.allowInput()).toBe(false);
    manager.setConfig({ allowScreen: true, allowInput: true });
    expect(hooks.allowScreen()).toBe(true);
    expect(hooks.allowInput()).toBe(true);

    manager.showOverlay({ action: "正在输入" });
    expect(overlay.show).toHaveBeenCalledWith({ action: "正在输入" });
    manager.hideOverlay();
    expect(overlay.hide).toHaveBeenCalled();

    hooks.onStatus({ active: true, action: "click" });
    expect(manager.getState().active).toBe(true);
    hooks.stop();
    expect(manager.getState().pausedByHuman).toBe(true);
  });
});
