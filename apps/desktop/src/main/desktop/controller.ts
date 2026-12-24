/**
 * Minimal local interface for wiring the desktop shell to the device engine's
 * GUI-automation controller. PR #147 (`@ovo/device-agent` DesktopController)
 * is being built in parallel; until it merges this clean structural surface
 * keeps `apps/desktop` compiling and testable standalone and can be connected
 * directly during the PR merge.
 */

import type {
  LocalConfirmRequest,
  LocalConfirmResult,
} from "./confirm";

export type DesktopConfirmCallback = (
  request: LocalConfirmRequest,
) => Promise<LocalConfirmResult>;

export interface DesktopAutomationStatus {
  active: boolean;
  /** Current human-readable action label shown in the overlay pill. */
  action?: string | null;
  lastAction?: string | null;
  pausedByHuman?: boolean;
  pausedReason?: string | null;
}

export type DesktopStatusCallback = (status: DesktopAutomationStatus) => void;

/** Structural subset of `@ovo/device-agent`'s DesktopController used here. */
export interface DesktopControllerLike {
  configure?(options: DesktopControllerConfig): void;
  setAllowScreen?(allow: boolean): void;
  setAllowInput?(allow: boolean): void;
  setConfirmCallback?(callback: DesktopConfirmCallback | null): void;
  setOnStatus?(callback: DesktopStatusCallback | null): void;
  stop?(): void;
  markInjectedPoint?(x: number, y: number): void;
  pollHumanTakeover?(): boolean;
}

export interface DesktopControllerConfig {
  allowScreen: boolean;
  allowInput: boolean;
  gameGuardEnabled?: boolean;
  confirmExecLocally?: boolean;
  guideMode?: boolean;
  actionSpeed?: "deliberate" | "balanced" | "fast";
  confirmCallback: DesktopConfirmCallback | null;
  onStatus: DesktopStatusCallback | null;
}

/** Hooks handed to DeviceBridge / the engine for exec + desktop actions. */
export interface DesktopControlHooks {
  allowScreen: () => boolean;
  allowInput: () => boolean;
  confirmCallback: DesktopConfirmCallback;
  onStatus: DesktopStatusCallback;
  stop: () => void;
}

/** Wire allowScreen/allowInput/confirmCallback/onStatus into a controller. */
export function configureDesktopController(
  controller: DesktopControllerLike | null | undefined,
  config: DesktopControllerConfig,
): void {
  if (!controller) return;
  if (typeof controller.configure === "function") {
    controller.configure(config);
    return;
  }
  controller.setAllowScreen?.(config.allowScreen);
  controller.setAllowInput?.(config.allowInput);
  controller.setConfirmCallback?.(config.confirmCallback);
  controller.setOnStatus?.(config.onStatus);
}
