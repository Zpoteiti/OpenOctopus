/**
 * DesktopController — orchestrates capability gates, the human-pause latch,
 * GameGuard, confirmation callbacks, the screen cache and the OS adapter.
 *
 * Gate order on every tool call:
 *   1. capability check (allow_screen / allow_input)
 *   2. pausedByHuman latch
 *   3. GameGuard (when enabled) -> paused_for_fullscreen_game
 *   4. confirmation (dangerous hotkey / lock_screen / confirmExecLocally)
 *   5. OS adapter + ScreenCache
 */

import {
  ACTION_SPEED_DELAY_MS,
  denormalizePoint,
  isDangerousHotkey,
  isRiskyControlLabel,
  normalizeActionSpeed,
  resolveDesktopCapabilities,
  type DesktopActionSpeed,
  type DesktopGuideCallback,
  type DesktopGuideStep,
  type DesktopPauseMode,
  type DesktopStepTelemetry,
  type ClickInput,
  type DesktopAdapter,
  type DesktopAdapterResult,
  type DesktopConfirmCallback,
  type DesktopConfirmRequest,
  type DesktopControllerOptions,
  type DesktopControllerStatus,
  type DesktopElement,
  type DesktopStatusCallback,
  type DesktopToolResult,
  type ElementsOptions,
  type ExecRunner,
  type FastActionInput,
  type GameGuardStatus,
  type HotkeyInput,
  type PartialDeviceCapabilities,
  type ScreenCaptureOptions,
  type ScrollInput,
  type TypeInput,
} from "./types";
import { FastPath, fastActionRequiresConfirm, getFastActionSpec } from "./fast-path";
import { GameGuard } from "./game-guard";
import { ScreenCache } from "./screen-cache";
import { createDesktopAdapter } from "./adapters";

export interface ScreenCaptureToolArgs extends ScreenCaptureOptions {
  maxDim?: number;
  diffThreshold?: number;
  forceFull?: boolean;
}

export interface ClickToolArgs extends ClickInput {
  modifiers?: string[];
}

export interface ScrollToolArgs extends ScrollInput {
  deltaX?: number;
  deltaY?: number;
}

export class DesktopController {
  private readonly adapter: DesktopAdapter;
  private readonly gameGuard: GameGuard;
  private readonly screenCache: ScreenCache;
  private readonly fastPath: FastPath;
  private confirmCallback?: DesktopConfirmCallback;
  private confirmExecLocally: boolean;
  private onStatus?: DesktopStatusCallback;

  private allowScreen: boolean;
  private allowInput: boolean;
  private guideModeFlag: boolean;
  private actionSpeedValue: DesktopActionSpeed;
  private readonly enableActionPacing: boolean;
  private readonly sleepFn: (ms: number) => Promise<void>;
  private onGuideHighlight?: DesktopGuideCallback;
  private pausedByHumanFlag = false;
  private pauseModeValue: DesktopPauseMode = "none";
  private pausedByHumanReason: string | null = null;
  private lastGameGuard: GameGuardStatus | null = null;
  private lastStatusSignature = "";
  private readonly telemetry: DesktopStepTelemetry[] = [];
  private readonly maxTelemetryEntries = 100;

  constructor(options: DesktopControllerOptions = {}) {
    const platform = options.platform ?? process.platform;
    const execRunner = options.execRunner;
    const resolved = resolveDesktopCapabilities(options.capabilities);
    this.allowScreen = options.allowScreen ?? resolved.allowScreen;
    this.allowInput = options.allowInput ?? resolved.allowInput;
    this.guideModeFlag = options.guideMode === true;
    this.actionSpeedValue = normalizeActionSpeed(options.actionSpeed);
    this.enableActionPacing = options.enableActionPacing === true || typeof options.sleep === "function";
    this.sleepFn = options.sleep ?? ((ms) => new Promise((resolve) => setTimeout(resolve, ms)));
    this.onGuideHighlight = options.onGuideHighlight;
    this.adapter = options.adapter ?? createDesktopAdapter(platform, execRunner);
    this.gameGuard =
      options.gameGuard ??
      new GameGuard({
        enabled: options.gameGuardEnabled !== false,
        platform,
        ...(execRunner ? { execRunner } : {}),
      });
    this.screenCache = options.screenCache ?? new ScreenCache();
    this.fastPath = options.fastPath ?? new FastPath(platform, execRunner);
    this.confirmCallback = options.confirmCallback;
    this.confirmExecLocally = options.confirmExecLocally === true;
    this.onStatus = options.onStatus;
  }

  get pausedByHuman(): boolean {
    return this.pausedByHumanFlag;
  }

  get pausedForGame(): boolean {
    return this.lastGameGuard?.blocked === true;
  }

  get pauseMode(): DesktopPauseMode {
    return this.pauseModeValue;
  }

  get guideMode(): boolean {
    return this.guideModeFlag;
  }

  get actionSpeed(): DesktopActionSpeed {
    return this.actionSpeedValue;
  }

  get capabilities(): { allowScreen: boolean; allowInput: boolean } {
    return { allowScreen: this.allowScreen, allowInput: this.allowInput };
  }

  getStepTelemetry(): DesktopStepTelemetry[] {
    return this.telemetry.map((entry) => ({ ...entry }));
  }

  clearStepTelemetry(): void {
    this.telemetry.length = 0;
  }

  updateCapabilities(capabilities: PartialDeviceCapabilities): void {
    if (capabilities.allowScreen !== undefined) this.allowScreen = Boolean(capabilities.allowScreen);
    if (capabilities.allow_screen !== undefined) this.allowScreen = Boolean(capabilities.allow_screen);
    if (capabilities.allowInput !== undefined) this.allowInput = Boolean(capabilities.allowInput);
    if (capabilities.allow_input !== undefined) this.allowInput = Boolean(capabilities.allow_input);
  }

  setCapabilities(capabilities: PartialDeviceCapabilities): void {
    this.updateCapabilities(capabilities);
  }

  configure(patch: {
    allowScreen?: boolean;
    allowInput?: boolean;
    gameGuardEnabled?: boolean;
    confirmExecLocally?: boolean;
    guideMode?: boolean;
    actionSpeed?: DesktopActionSpeed;
    confirmCallback?: DesktopConfirmCallback | null;
    onGuideHighlight?: DesktopGuideCallback | null;
    onStatus?: DesktopStatusCallback | null;
  }): void {
    if (patch.allowScreen !== undefined) this.allowScreen = Boolean(patch.allowScreen);
    if (patch.allowInput !== undefined) this.allowInput = Boolean(patch.allowInput);
    if (patch.gameGuardEnabled !== undefined) {
      this.gameGuard.setEnabled(Boolean(patch.gameGuardEnabled));
      if (!patch.gameGuardEnabled) this.lastGameGuard = { blocked: false };
    }
    if (patch.confirmExecLocally !== undefined) {
      this.confirmExecLocally = Boolean(patch.confirmExecLocally);
    }
    if (patch.guideMode !== undefined) {
      this.guideModeFlag = Boolean(patch.guideMode);
    }
    if (patch.actionSpeed !== undefined) {
      this.actionSpeedValue = normalizeActionSpeed(patch.actionSpeed);
    }
    if (patch.confirmCallback !== undefined) {
      this.confirmCallback = patch.confirmCallback ?? undefined;
    }
    if (patch.onGuideHighlight !== undefined) {
      this.onGuideHighlight = patch.onGuideHighlight ?? undefined;
    }
    if (patch.onStatus !== undefined) {
      this.onStatus = patch.onStatus ?? undefined;
    }
    this.emitStatus();
  }

  /** Soft-pause automation (resumable without losing task context). */
  softPause(reason = "desktop control paused by human"): void {
    this.pausedByHumanFlag = true;
    this.pauseModeValue = "soft_pause";
    this.pausedByHumanReason = reason;
    this.emitStatus();
  }

  /** Hard-stop automation (kill-switch / explicit abort). */
  hardStop(reason = "desktop control stopped by human"): void {
    this.pausedByHumanFlag = true;
    this.pauseModeValue = "hard_stop";
    this.pausedByHumanReason = reason;
    this.emitStatus();
  }

  pauseByHuman(reason = "desktop control paused by human"): void {
    this.softPause(reason);
  }

  resume(): void {
    this.pausedByHumanFlag = false;
    this.pauseModeValue = "none";
    this.pausedByHumanReason = null;
    this.emitStatus();
  }

  getStatus(): DesktopControllerStatus {
    const pausedForGame = this.lastGameGuard?.blocked === true;
    const reason = this.pausedByHumanFlag
      ? (this.pausedByHumanReason ?? "paused_by_human")
      : pausedForGame
        ? (this.lastGameGuard?.reason ?? "paused_for_fullscreen_game")
        : undefined;
    return {
      paused: this.pausedByHumanFlag || pausedForGame,
      pausedByHuman: this.pausedByHumanFlag,
      pausedForGame,
      pauseMode: this.pauseModeValue,
      guideMode: this.guideModeFlag,
      actionSpeed: this.actionSpeedValue,
      ...(reason ? { reason } : {}),
      ...(this.lastGameGuard ? { gameGuard: this.lastGameGuard } : {}),
    };
  }

  async screenCapture(args: ScreenCaptureToolArgs = {}): Promise<DesktopToolResult> {
    const blocked = await this.gate("screen", "desktop_screen_capture");
    if (blocked) return blocked;

    const options: ScreenCaptureOptions = {
      ...(args.max_dim ?? args.maxDim ? { max_dim: args.max_dim ?? args.maxDim } : {}),
      ...(args.quality !== undefined ? { quality: args.quality } : {}),
      ...(args.diff_threshold !== undefined ? { diff_threshold: args.diff_threshold } : {}),
      ...(args.diffThreshold !== undefined ? { diff_threshold: args.diffThreshold } : {}),
      ...(args.force_full !== undefined ? { force_full: args.force_full } : {}),
      ...(args.forceFull !== undefined ? { force_full: args.forceFull } : {}),
      ...(args.region ? { region: args.region } : {}),
    };

    const outcome = await this.callAdapter(() => this.adapter.captureScreen(options));
    if (!outcome.ok) return adapterFailure(outcome);
    const captured = extractCapture(outcome);
    if (!captured || !captured.imageBase64) {
      return { ok: false, error: "adapter_unavailable", reason: "adapter returned no image" };
    }
    const buffer = Buffer.from(captured.imageBase64, "base64");
    const processed = this.screenCache.processFrame(
      buffer,
      captured.mimeType || "image/png",
      captured.width || 0,
      captured.height || 0,
      {
        ...(options.diff_threshold !== undefined ? { diffThreshold: options.diff_threshold } : {}),
        ...(options.force_full !== undefined ? { forceFull: options.force_full } : {}),
      },
    );
    return { ok: true, ...processed };
  }

  async captureScreen(args: ScreenCaptureToolArgs = {}): Promise<DesktopToolResult> {
    return this.screenCapture(args);
  }

  async inputElements(args: ElementsOptions = {}): Promise<DesktopToolResult> {
    const blocked = await this.gate("screen", "desktop_input_elements");
    if (blocked) return blocked;
    const outcome = await this.callAdapter(() => this.adapter.getElements(args));
    if (!outcome.ok) return adapterFailure(outcome);
    const elements = extractElements(outcome);
    return { ok: true, elements };
  }

  async getElements(args: ElementsOptions = {}): Promise<DesktopToolResult> {
    return this.inputElements(args);
  }

  async inputClick(args: ClickInput): Promise<DesktopToolResult> {
    const startedAt = Date.now();
    const riskyLabel = isRiskyControlLabel(args.label);
    const confirm: DesktopConfirmRequest | null = riskyLabel
      ? {
          tool: "desktop_input_click",
          label: args.label,
          reason: `risky_control_label:${args.label ?? ""}`,
        }
      : this.confirmExecLocally
        ? {
            tool: "desktop_input_click",
            label: args.label,
            reason: "confirm_exec_locally",
          }
        : null;
    const blocked = await this.gate("input", "desktop_input_click", {
      mutating: !this.guideModeFlag,
      confirm: this.guideModeFlag ? null : confirm,
    });
    if (blocked) return this.finishStep("desktop_input_click", startedAt, blocked);
    if (this.guideModeFlag) {
      return this.emitGuideStep("desktop_input_click", startedAt, {
        tool: "desktop_input_click",
        label: args.label,
        x: args.x,
        y: args.y,
      });
    }
    await this.paceAction();
    const outcome = await this.callAdapter(() =>
      this.adapter.click({
        ...args,
        modifiers: args.modifiers ? [...args.modifiers] : undefined,
      }),
    );
    if (!outcome.ok) return this.finishStep("desktop_input_click", startedAt, adapterFailure(outcome));
    return this.finishStep("desktop_input_click", startedAt, { ok: true, ...extractData(outcome) });
  }

  async click(args: ClickInput): Promise<DesktopToolResult> {
    return this.inputClick(args);
  }

  async inputScroll(args: ScrollToolArgs): Promise<DesktopToolResult> {
    const startedAt = Date.now();
    const deltaX = args.delta_x ?? args.deltaX ?? 0;
    const deltaY = args.delta_y ?? args.deltaY ?? 0;
    const blocked = await this.gate("input", "desktop_input_scroll", {
      mutating: !this.guideModeFlag,
      confirm:
        !this.guideModeFlag && this.confirmExecLocally
          ? { tool: "desktop_input_scroll", reason: "confirm_exec_locally" }
          : null,
    });
    if (blocked) return this.finishStep("desktop_input_scroll", startedAt, blocked);
    if (this.guideModeFlag) {
      return this.emitGuideStep("desktop_input_scroll", startedAt, {
        tool: "desktop_input_scroll",
        x: args.x,
        y: args.y,
      });
    }
    await this.paceAction();
    const outcome = await this.callAdapter(() =>
      this.adapter.scroll({ x: args.x, y: args.y, delta_x: deltaX, delta_y: deltaY }),
    );
    if (!outcome.ok) return this.finishStep("desktop_input_scroll", startedAt, adapterFailure(outcome));
    return this.finishStep("desktop_input_scroll", startedAt, { ok: true, ...extractData(outcome) });
  }

  async scroll(args: ScrollToolArgs): Promise<DesktopToolResult> {
    return this.inputScroll(args);
  }

  async inputType(args: TypeInput): Promise<DesktopToolResult> {
    const startedAt = Date.now();
    const blocked = await this.gate("input", "desktop_input_type", {
      mutating: !this.guideModeFlag,
      confirm:
        !this.guideModeFlag && this.confirmExecLocally
          ? { tool: "desktop_input_type", reason: "confirm_exec_locally" }
          : null,
    });
    if (blocked) return this.finishStep("desktop_input_type", startedAt, blocked);
    if (this.guideModeFlag) {
      return this.emitGuideStep("desktop_input_type", startedAt, {
        tool: "desktop_input_type",
        text: args.text,
      });
    }
    await this.paceAction();
    const outcome = await this.callAdapter(() =>
      this.adapter.typeText({ text: args.text, submit: args.submit }),
    );
    if (!outcome.ok) return this.finishStep("desktop_input_type", startedAt, adapterFailure(outcome));
    return this.finishStep("desktop_input_type", startedAt, { ok: true, ...extractData(outcome) });
  }

  async typeText(args: TypeInput): Promise<DesktopToolResult> {
    return this.inputType(args);
  }

  async inputHotkey(args: HotkeyInput): Promise<DesktopToolResult> {
    const startedAt = Date.now();
    const keys = Array.isArray(args.keys) ? args.keys : [];
    const dangerous = isDangerousHotkey(keys);
    const confirm: DesktopConfirmRequest | null = dangerous
      ? {
          tool: "desktop_input_hotkey",
          keys: [...keys],
          reason: `dangerous_hotkey:${keys.join("+")}`,
        }
      : this.confirmExecLocally
        ? { tool: "desktop_input_hotkey", keys: [...keys], reason: "confirm_exec_locally" }
        : null;
    const blocked = await this.gate("input", "desktop_input_hotkey", {
      mutating: !this.guideModeFlag,
      confirm: this.guideModeFlag ? null : confirm,
    });
    if (blocked) return this.finishStep("desktop_input_hotkey", startedAt, blocked);
    if (this.guideModeFlag) {
      return this.emitGuideStep("desktop_input_hotkey", startedAt, {
        tool: "desktop_input_hotkey",
        keys: [...keys],
      });
    }
    await this.paceAction();
    const outcome = await this.callAdapter(() =>
      this.adapter.hotkey({ keys: [...keys], confirmed: args.confirmed }),
    );
    if (!outcome.ok) return this.finishStep("desktop_input_hotkey", startedAt, adapterFailure(outcome));
    return this.finishStep("desktop_input_hotkey", startedAt, { ok: true, ...extractData(outcome) });
  }

  async hotkey(args: HotkeyInput): Promise<DesktopToolResult> {
    return this.inputHotkey(args);
  }

  async fastAction(args: FastActionInput): Promise<DesktopToolResult> {
    const startedAt = Date.now();
    const action = String(args.action ?? "");
    const spec = getFastActionSpec(action);
    if (!spec) {
      return this.finishStep(
        "desktop_fast_action",
        startedAt,
        { ok: false, error: "adapter_unavailable", reason: `unknown fast action: ${action}` },
        action,
      );
    }
    const needsConfirm =
      fastActionRequiresConfirm(action) || this.fastPath.requiresConfirm(action) || this.confirmExecLocally;
    const confirm: DesktopConfirmRequest | null = needsConfirm
      ? {
          tool: "desktop_fast_action",
          action,
          target: args.target,
          reason: spec.requiresConfirm ? "lock_screen" : "confirm_exec_locally",
        }
      : null;
    const blocked = await this.gate("input", "desktop_fast_action", {
      mutating: !this.guideModeFlag,
      confirm: this.guideModeFlag ? null : confirm,
    });
    if (blocked) return this.finishStep("desktop_fast_action", startedAt, blocked, action);
    if (this.guideModeFlag) {
      return this.emitGuideStep("desktop_fast_action", startedAt, {
        tool: "desktop_fast_action",
        action,
        target: args.target,
      });
    }
    await this.paceAction();
    const outcome = await this.callAdapter(() =>
      this.adapter.fastAction({ action, target: args.target, confirmed: args.confirmed }),
    );
    if (!outcome.ok) {
      return this.finishStep("desktop_fast_action", startedAt, adapterFailure(outcome), action);
    }
    return this.finishStep("desktop_fast_action", startedAt, { ok: true, ...extractData(outcome) }, action);
  }

  /** Dispatch by protocol tool name (used by the MCP manager). */
  async handleTool(tool: string, args: Record<string, unknown> = {}): Promise<DesktopToolResult> {
    switch (tool) {
      case "desktop_screen_capture":
        return this.screenCapture(args as ScreenCaptureToolArgs);
      case "desktop_input_elements":
        return this.inputElements(args as ElementsOptions);
      case "desktop_input_click":
        return this.inputClick(args as unknown as ClickInput);
      case "desktop_input_scroll":
        return this.inputScroll(args as unknown as ScrollToolArgs);
      case "desktop_input_type":
        return this.inputType(args as unknown as TypeInput);
      case "desktop_input_hotkey":
        return this.inputHotkey(args as unknown as HotkeyInput);
      case "desktop_fast_action":
        return this.fastAction(args as unknown as FastActionInput);
      default:
        return { ok: false, error: "adapter_unavailable", reason: `unknown desktop tool: ${tool}` };
    }
  }

  // -- internals -----------------------------------------------------------------

  private async gate(
    kind: "screen" | "input",
    tool: string,
    options: { mutating?: boolean; confirm?: DesktopConfirmRequest | null } = {},
  ): Promise<DesktopToolResult | null> {
    if (kind === "screen" && !this.allowScreen) {
      return {
        ok: false,
        error: "capability_disabled",
        reason: "capability 'allow_screen' is disabled on this device",
      };
    }
    if (kind === "input" && !this.allowInput) {
      return {
        ok: false,
        error: "capability_disabled",
        reason: "capability 'allow_input' is disabled on this device",
      };
    }
    if (this.pausedByHumanFlag) {
      return {
        ok: false,
        error: "paused_by_human",
        reason: this.pausedByHumanReason ?? "desktop control paused by human",
      };
    }

    const guardStatus = await this.gameGuard.check();
    const previousBlocked = this.lastGameGuard?.blocked === true;
    this.lastGameGuard = guardStatus;
    if (previousBlocked !== guardStatus.blocked) {
      this.emitStatus();
    }
    if (guardStatus.blocked) {
      return {
        ok: false,
        error: "paused_for_fullscreen_game",
        reason: guardStatus.reason ?? "fullscreen game detected",
        ...(guardStatus.detected ? { detected: guardStatus.detected } : {}),
      };
    }

    const confirm = options.confirm ?? null;
    const needsConfirm = confirm !== null || options.mutating === true && this.confirmExecLocally;
    if (needsConfirm) {
      const request: DesktopConfirmRequest =
        confirm ?? { tool, reason: "confirm_exec_locally" };
      if (!this.confirmCallback) {
        return {
          ok: false,
          error: "confirmation_required",
          reason: request.reason,
        };
      }
      let approved = false;
      try {
        approved = Boolean(await this.confirmCallback(request));
      } catch {
        approved = false;
      }
      if (!approved) {
        return {
          ok: false,
          error: "confirmation_denied",
          reason: request.reason,
        };
      }
    }
    return null;
  }

  private async callAdapter<T>(
    call: () => Promise<DesktopAdapterResult<T>>,
  ): Promise<DesktopAdapterResult<T>> {
    try {
      return await call();
    } catch (error) {
      return {
        ok: false,
        error: "adapter_unavailable",
        reason: error instanceof Error ? error.message : String(error),
      };
    }
  }

  private async paceAction(): Promise<void> {
    if (!this.enableActionPacing) return;
    const delayMs = ACTION_SPEED_DELAY_MS[this.actionSpeedValue] ?? 0;
    if (delayMs > 0) {
      await this.sleepFn(delayMs);
    }
  }

  private emitGuideStep(
    tool: string,
    startedAt: number,
    step: DesktopGuideStep,
  ): DesktopToolResult {
    try {
      this.onGuideHighlight?.(step);
    } catch {
      // Guide overlay failures must never crash tool execution.
    }
    return this.finishStep(
      tool,
      startedAt,
      {
        ok: true,
        guided: true,
        ...step,
      },
      step.action,
      true,
    );
  }

  private finishStep(
    tool: string,
    startedAt: number,
    result: DesktopToolResult,
    fastAction?: string,
    guided?: boolean,
  ): DesktopToolResult {
    const durationMs = Math.max(0, Date.now() - startedAt);
    this.telemetry.push({
      tool,
      ok: result.ok,
      durationMs,
      timestamp: Date.now(),
      ...(guided ? { guided: true } : {}),
      ...(fastAction ? { fastAction } : {}),
      ...(result.error ? { error: result.error } : {}),
    });
    if (this.telemetry.length > this.maxTelemetryEntries) {
      this.telemetry.splice(0, this.telemetry.length - this.maxTelemetryEntries);
    }
    return result.ok ? { ...result, durationMs } : result;
  }

  private emitStatus(): void {
    if (!this.onStatus) return;
    const status = this.getStatus();
    const signature = JSON.stringify(status);
    if (signature === this.lastStatusSignature) return;
    this.lastStatusSignature = signature;
    try {
      this.onStatus(status);
    } catch {
      // Status overlays must never break tool execution.
    }
  }
}

function adapterFailure(outcome: DesktopAdapterResult<unknown>): DesktopToolResult {
  return {
    ok: false,
    error: outcome.error ?? "adapter_unavailable",
    ...(outcome.reason ? { reason: outcome.reason } : {}),
  };
}

function extractData(outcome: DesktopAdapterResult<unknown>): Record<string, unknown> {
  if (outcome.data && typeof outcome.data === "object" && !Array.isArray(outcome.data)) {
    return outcome.data as Record<string, unknown>;
  }
  const extra: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(outcome)) {
    if (key === "ok" || key === "error" || key === "reason" || key === "data") continue;
    extra[key] = value;
  }
  return extra;
}

function extractCapture(outcome: DesktopAdapterResult<unknown>): {
  imageBase64?: string;
  mimeType?: string;
  width?: number;
  height?: number;
} | null {
  const data = extractData(outcome);
  const imageBase64 =
    typeof data.imageBase64 === "string"
      ? data.imageBase64
      : typeof data.base64 === "string"
        ? data.base64
        : undefined;
  if (!imageBase64) return null;
  return {
    imageBase64,
    mimeType: typeof data.mimeType === "string" ? data.mimeType : "image/png",
    width: typeof data.width === "number" ? data.width : 0,
    height: typeof data.height === "number" ? data.height : 0,
  };
}

function extractElements(outcome: DesktopAdapterResult<unknown>): DesktopElement[] {
  const data = extractData(outcome);
  if (Array.isArray(data.elements)) return data.elements as DesktopElement[];
  return [];
}

/** Exported for callers that want to pre-validate normalized coordinates. */
export function normalizeToPixels(x: number, y: number, width: number, height: number) {
  return denormalizePoint(x, y, width, height);
}

export function createDesktopController(
  options: DesktopControllerOptions = {},
): DesktopController {
  return new DesktopController(options);
}
