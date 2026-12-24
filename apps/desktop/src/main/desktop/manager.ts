/**
 * DesktopControlManager — local desktop-control state machine for the M4
 * shell: per-profile preferences (with the managed-policy floor), overlay
 * show/update/hide, local confirmation routing, kill-switch lifecycle and
 * controller/engine wiring.
 *
 * Kept free of Electron imports so it is unit-testable headlessly. The main
 * process injects the real CursorOverlay, LocalConfirmManager and KillSwitch.
 */

import type {
  DesktopControlConfigPatch,
  DesktopControlState,
  DesktopOverlayStatus,
  DesktopPauseMode,
} from "../../shared/ipc-contract";
import {
  defaultDesktopPreferences,
  normalizeDesktopPreferences,
  type DesktopPreferences,
} from "../config-store";
import {
  resolveConfirmExecLocally,
  type SecurityPolicy,
} from "../security-policy";
import {
  isDangerousHotkeyString,
  isRiskyControlLabel,
  shouldRequireLocalConfirm,
  type LocalConfirmRequest,
  type LocalConfirmResult,
} from "./confirm";
import {
  configureDesktopController,
  type DesktopAutomationStatus,
  type DesktopConfirmCallback,
  type DesktopControlHooks,
  type DesktopControllerLike,
} from "./controller";
import { KillSwitch } from "./kill-switch";
import type { DesktopPoint } from "./overlay";

export interface DesktopOverlayLike {
  show(status?: DesktopOverlayStatus | string | null): void;
  update(status: DesktopOverlayStatus | string, cursorPoint?: DesktopPoint): void;
  hide(): void;
  destroy?(): void;
}

export interface DesktopConfirmLike {
  request(request: LocalConfirmRequest): Promise<LocalConfirmResult>;
  destroy?(): void;
}

export interface DesktopControlManagerOptions {
  policy?: SecurityPolicy;
  loadPreferences?: () => DesktopPreferences;
  savePreferences?: (preferences: DesktopPreferences) => void;
  overlay?: DesktopOverlayLike;
  confirm?: DesktopConfirmLike;
  killSwitch?: KillSwitch;
  controller?: DesktopControllerLike | null;
  onStateChange?: (state: DesktopControlState) => void;
}

export const DESKTOP_CONTROL_DEFAULT_ACTION = "OvO 正在操作桌面";

export class DesktopControlManager {
  private readonly policy: SecurityPolicy;
  private readonly loadPreferences: () => DesktopPreferences;
  private readonly savePreferences: (preferences: DesktopPreferences) => void;
  private readonly overlay: DesktopOverlayLike;
  private readonly confirm: DesktopConfirmLike;
  private readonly killSwitch: KillSwitch;
  private readonly onStateChange?: (state: DesktopControlState) => void;
  private readonly listeners = new Set<(state: DesktopControlState) => void>();
  private readonly unsubscribeKillSwitch: () => void;

  private controller: DesktopControllerLike | null;
  private preferences: DesktopPreferences;
  private active = false;
  private pausedByHuman = false;
  private pauseMode: DesktopPauseMode = "none";
  private pausedReason: string | null = null;
  private lastAction: string | null = null;

  constructor(options: DesktopControlManagerOptions) {
    this.policy = options.policy ?? {};
    this.loadPreferences = options.loadPreferences ?? defaultDesktopPreferences;
    this.savePreferences = options.savePreferences ?? (() => undefined);
    this.overlay = options.overlay ?? noopOverlay;
    this.confirm = options.confirm ?? noopConfirm;
    this.killSwitch =
      options.killSwitch ??
      new KillSwitch({ globalShortcut: noopGlobalShortcut });
    this.onStateChange = options.onStateChange;
    this.controller = options.controller ?? null;
    this.preferences = this.readPreferences();

    this.killSwitch.setAbortCallback((reason) => {
      this.handleStop(reason);
    });
    this.unsubscribeKillSwitch = this.killSwitch.subscribe((killState) => {
      if (killState.pausedByHuman && !this.pausedByHuman) {
        this.pausedByHuman = true;
        this.pausedReason = killState.pausedReason;
        this.active = false;
        this.overlay.hide();
        this.emit();
      }
    });

    if (this.controller) this.wireController(this.controller);
  }

  getState(): DesktopControlState {
    const confirmResolution = resolveConfirmExecLocally(
      this.policy,
      this.preferences.confirmExecLocally,
    );
    return {
      allowScreen: this.preferences.allowScreen,
      allowInput: this.preferences.allowInput,
      gameGuardEnabled: this.preferences.gameGuardEnabled,
      confirmExecLocally: confirmResolution.confirmExecLocally,
      guideMode: this.preferences.guideMode === true,
      actionSpeed: this.preferences.actionSpeed ?? "balanced",
      confirmExecPolicyLocked: confirmResolution.locked,
      active: this.active,
      pausedByHuman: this.pausedByHuman,
      pauseMode: this.pauseMode,
      pausedReason: this.pausedReason,
      lastAction: this.lastAction,
      platformNote: this.killSwitch.platformNote ?? "",
    };
  }

  subscribe(listener: (state: DesktopControlState) => void): () => void {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  /** Update local preferences (the managed policy floor cannot be disabled). */
  setConfig(patch: DesktopControlConfigPatch): DesktopControlState {
    const current = this.preferences;
    const next: DesktopPreferences = {
      allowScreen:
        typeof patch?.allowScreen === "boolean"
          ? patch.allowScreen
          : current.allowScreen,
      allowInput:
        typeof patch?.allowInput === "boolean"
          ? patch.allowInput
          : current.allowInput,
      gameGuardEnabled:
        typeof patch?.gameGuardEnabled === "boolean"
          ? patch.gameGuardEnabled
          : current.gameGuardEnabled,
      confirmExecLocally:
        typeof patch?.confirmExecLocally === "boolean"
          ? patch.confirmExecLocally
          : current.confirmExecLocally,
      guideMode:
        typeof patch?.guideMode === "boolean"
          ? patch.guideMode
          : current.guideMode === true,
      actionSpeed:
        patch?.actionSpeed === "deliberate" ||
        patch?.actionSpeed === "balanced" ||
        patch?.actionSpeed === "fast"
          ? patch.actionSpeed
          : (current.actionSpeed ?? "balanced"),
    };
    const confirmResolution = resolveConfirmExecLocally(
      this.policy,
      next.confirmExecLocally,
    );
    next.confirmExecLocally = confirmResolution.confirmExecLocally;
    this.preferences = normalizeDesktopPreferences(next);
    this.savePreferences({ ...this.preferences });
    this.pushPermissionsToController();
    this.emit();
    return this.getState();
  }

  /** Reload the active profile's preferences (e.g. after switching servers). */
  reloadPreferences(): DesktopControlState {
    this.preferences = this.readPreferences();
    this.pushPermissionsToController();
    this.emit();
    return this.getState();
  }

  setController(controller: DesktopControllerLike | null): void {
    this.controller = controller;
    if (controller) this.wireController(controller);
  }

  /** Hooks for DeviceBridge / the device engine (exec + desktop actions). */
  getControllerHooks(): DesktopControlHooks {
    return {
      allowScreen: () => this.getState().allowScreen,
      allowInput: () => this.getState().allowInput,
      confirmCallback: (request) => this.confirmAction(request),
      onStatus: (status) => this.handleControllerStatus(status),
      stop: () => {
        this.stop("stopped_by_user");
      },
    };
  }

  /** Route an exec / desktop action through the local confirmation policy. */
  confirmAction(request: LocalConfirmRequest): Promise<LocalConfirmResult> {
    const state = this.getState();
    const dangerous = this.requestIsDangerousHotkey(request);
    const riskyControl = this.requestIsRiskyControl(request);
    const required = shouldRequireLocalConfirm({
      toolName: String(request?.toolName ?? ""),
      isDangerousHotkey: dangerous,
      isRiskyControl: riskyControl,
      policyConfirmExecLocally: this.policy.confirmExecLocally === true,
      userConfirmExecLocally: state.confirmExecLocally,
    });
    if (!required) {
      return Promise.resolve({ approved: true, reason: "approved" });
    }
    return this.confirm.request({
      ...request,
      toolName: String(request?.toolName ?? ""),
      isDangerousHotkey: dangerous,
      isRiskyControl: riskyControl,
    });
  }

  /** Apply status updates from the GUI-automation controller. */
  handleControllerStatus(status: DesktopAutomationStatus): void {
    if (!status || typeof status !== "object") return;
    if (typeof status.action === "string" && status.action) {
      this.lastAction = status.action;
    } else if (typeof status.lastAction === "string" && status.lastAction) {
      this.lastAction = status.lastAction;
    }
    if (typeof status.pausedReason === "string" || status.pausedReason === null) {
      if (status.pausedByHuman === true) this.pausedReason = status.pausedReason;
    }
    if (status.active) {
      this.active = true;
      if (status.pausedByHuman !== true) {
        this.pausedByHuman = false;
        this.pausedReason = null;
      }
      this.killSwitch.arm();
    } else {
      this.active = false;
      this.killSwitch.disarm();
      this.overlay.hide();
    }
    if (status.pausedByHuman === true) {
      this.pausedByHuman = true;
      this.pausedReason = status.pausedReason ?? this.pausedReason ?? "paused_by_human";
    }
    this.emit();
  }

  showOverlay(status?: DesktopOverlayStatus | string | null): void {
    const resolved: DesktopOverlayStatus =
      typeof status === "string"
        ? { action: status.trim() || this.lastAction || DESKTOP_CONTROL_DEFAULT_ACTION }
        : status && typeof status === "object" && typeof status.action === "string"
          ? status
          : { action: this.lastAction || DESKTOP_CONTROL_DEFAULT_ACTION };
    this.overlay.show(resolved);
  }

  hideOverlay(): void {
    this.overlay.hide();
  }

  markInjectedPoint(x: number, y: number): void {
    this.killSwitch.markInjectedPoint(x, y);
    this.controller?.markInjectedPoint?.(x, y);
  }

  pollHumanTakeover(point?: DesktopPoint | null): boolean {
    return this.killSwitch.pollHumanTakeover(point);
  }

  /** Soft-pause automation: keeps task resumable while pausing local input. */
  pause(reason: string = "paused_by_user"): DesktopControlState {
    const effective = reason || "paused_by_user";
    this.pausedByHuman = true;
    this.pauseMode = "soft_pause";
    this.pausedReason = effective;
    this.overlay.update({ action: "已暂停桌面控制", detail: effective });
    this.emit();
    return this.getState();
  }

  /** Resume from a soft pause or clear the human pause latch. */
  resume(): DesktopControlState {
    this.pausedByHuman = false;
    this.pauseMode = "none";
    this.pausedReason = null;
    this.emit();
    return this.getState();
  }

  /** Human kill-switch / UI Stop: stop automation and latch pausedByHuman. */
  stop(reason: string = "stopped_by_user"): DesktopControlState {
    this.killSwitch.triggerStop(reason || "stopped_by_user");
    // If the kill-switch was already disarmed without our callback, make
    // sure the paused latch is still applied.
    if (!this.pausedByHuman) this.handleStop(reason || "stopped_by_user");
    return this.getState();
  }

  /** Called by the kill-switch abort callback (Esc takeover / Stop button). */
  handleStop(reason: string = "paused_by_human"): void {
    const effective = reason || "paused_by_human";
    this.active = false;
    this.pausedByHuman = true;
    this.pauseMode = "hard_stop";
    this.pausedReason = effective;
    this.killSwitch.disarm();
    this.overlay.hide();
    try {
      this.controller?.stop?.();
    } catch {
      // Controller teardown must never block the local stop latch.
    }
    this.emit();
  }

  destroy(): void {
    this.unsubscribeKillSwitch();
    this.killSwitch.destroy();
    this.overlay.destroy?.();
    try {
      this.confirm.destroy?.();
    } catch {
      // best effort
    }
    this.listeners.clear();
  }

  private readPreferences(): DesktopPreferences {
    let loaded: DesktopPreferences;
    try {
      loaded = normalizeDesktopPreferences(this.loadPreferences());
    } catch {
      loaded = defaultDesktopPreferences();
    }
    const resolution = resolveConfirmExecLocally(
      this.policy,
      loaded.confirmExecLocally,
    );
    return {
      ...loaded,
      confirmExecLocally: resolution.confirmExecLocally,
    };
  }

  private wireController(controller: DesktopControllerLike): void {
    const state = this.getState();
    configureDesktopController(controller, {
      allowScreen: state.allowScreen,
      allowInput: state.allowInput,
      gameGuardEnabled: state.gameGuardEnabled,
      confirmExecLocally: state.confirmExecLocally,
      guideMode: state.guideMode,
      actionSpeed: state.actionSpeed,
      confirmCallback: this.boundConfirmCallback,
      onStatus: this.boundStatusCallback,
    });
  }

  private readonly boundConfirmCallback: DesktopConfirmCallback = (request) =>
    this.confirmAction(request);

  private readonly boundStatusCallback = (status: DesktopAutomationStatus) => {
    this.handleControllerStatus(status);
  };

  private pushPermissionsToController(): void {
    const controller = this.controller;
    if (!controller) return;
    const state = this.getState();
    if (typeof controller.configure === "function") {
      configureDesktopController(controller, {
        allowScreen: state.allowScreen,
        allowInput: state.allowInput,
        gameGuardEnabled: state.gameGuardEnabled,
        confirmExecLocally: state.confirmExecLocally,
        confirmCallback: this.boundConfirmCallback,
        onStatus: this.boundStatusCallback,
      });
      return;
    }
    controller.setAllowScreen?.(state.allowScreen);
    controller.setAllowInput?.(state.allowInput);
  }

  private requestIsDangerousHotkey(request: LocalConfirmRequest): boolean {
    if (request?.isDangerousHotkey === true) return true;
    if (isDangerousHotkeyString(request?.toolName)) return true;
    const args = request?.arguments;
    if (args && typeof args === "object" && !Array.isArray(args)) {
      const record = args as Record<string, unknown>;
      for (const key of ["hotkey", "keys", "shortcut", "key_combo", "combo"]) {
        const value = record[key];
        if (typeof value === "string" && isDangerousHotkeyString(value)) return true;
        if (
          Array.isArray(value) &&
          isDangerousHotkeyString(value.map((part) => String(part)).join("+"))
        ) {
          return true;
        }
      }
    }
    return false;
  }

  private requestIsRiskyControl(request: LocalConfirmRequest): boolean {
    if (request?.isRiskyControl === true) return true;
    const args = request?.arguments;
    if (args && typeof args === "object" && !Array.isArray(args)) {
      const record = args as Record<string, unknown>;
      for (const key of ["label", "controlName", "button", "target", "action"]) {
        const value = record[key];
        if (typeof value === "string" && isRiskyControlLabel(value)) return true;
      }
    }
    return false;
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
      this.onStateChange?.(state);
    } catch {
      // ignore listener failures
    }
  }
}

const noopOverlay: DesktopOverlayLike = {
  show: () => undefined,
  update: () => undefined,
  hide: () => undefined,
  destroy: () => undefined,
};

const noopConfirm: DesktopConfirmLike = {
  request: () => Promise.resolve({ approved: false, reason: "closed" }),
};

const noopGlobalShortcut = {
  register: () => false,
  unregister: () => undefined,
  unregisterAll: () => undefined,
};

export { DesktopControlManager as DesktopControlStateManager };
