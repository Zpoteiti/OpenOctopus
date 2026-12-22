import { describe, expect, it, vi } from "vitest";

import {
  DesktopController,
  GameGuard,
  type DesktopAdapter,
  type GameGuardStatus,
} from "../src/desktop";

function makeAdapter(overrides: Partial<DesktopAdapter> = {}): DesktopAdapter {
  const frame = Buffer.from("fake-frame-bytes");
  const adapter: DesktopAdapter = {
    platform: "linux",
    captureScreen: vi.fn(async () => ({
      ok: true,
      data: {
        imageBase64: frame.toString("base64"),
        mimeType: "image/png",
        width: 64,
        height: 36,
      },
    })),
    getElements: vi.fn(async () => ({
      ok: true,
      data: { elements: [{ role: "push button", name: "OK" }] },
    })),
    click: vi.fn(async () => ({ ok: true, data: { clicked: true } })),
    scroll: vi.fn(async () => ({ ok: true, data: { scrolled: true } })),
    typeText: vi.fn(async () => ({ ok: true, data: { typed: true } })),
    hotkey: vi.fn(async () => ({ ok: true, data: { pressed: true } })),
    fastAction: vi.fn(async () => ({ ok: true, data: { acted: true } })),
    getActiveWindowTitle: vi.fn(async () => "Terminal"),
    ...overrides,
  };
  return adapter;
}

function makeGuard(initial: GameGuardStatus) {
  let current = initial;
  const check = vi.fn(async () => current);
  const guard = { check } as unknown as GameGuard;
  return {
    guard,
    check,
    set(status: GameGuardStatus) {
      current = status;
    },
  };
}

describe("DesktopController gate order", () => {
  it("enforces capability -> human pause -> game guard -> confirmation -> adapter", async () => {
    const adapter = makeAdapter();
    const guard = makeGuard({ blocked: true, reason: "fullscreen", detected: ["steam_app_1"] });

    const noCaps = new DesktopController({
      adapter,
      gameGuard: guard.guard,
      allowScreen: false,
      allowInput: false,
    });
    expect(await noCaps.inputClick({ x: 10, y: 10 })).toMatchObject({
      ok: false,
      error: "capability_disabled",
    });
    expect(guard.check).not.toHaveBeenCalled();
    expect(adapter.click).not.toHaveBeenCalled();

    const controller = new DesktopController({
      adapter,
      gameGuard: guard.guard,
      allowScreen: true,
      allowInput: true,
    });
    controller.pauseByHuman("user pressed pause");
    expect(await controller.inputClick({ x: 10, y: 10 })).toMatchObject({
      ok: false,
      error: "paused_by_human",
    });
    expect(guard.check).not.toHaveBeenCalled();
    expect(adapter.click).not.toHaveBeenCalled();

    controller.resume();
    expect(await controller.inputClick({ x: 10, y: 10 })).toMatchObject({
      ok: false,
      error: "paused_for_fullscreen_game",
      detected: ["steam_app_1"],
    });
    expect(guard.check).toHaveBeenCalledTimes(1);
    expect(adapter.click).not.toHaveBeenCalled();

    guard.set({ blocked: false });
    const confirmRequests: unknown[] = [];
    const confirming = new DesktopController({
      adapter,
      gameGuard: guard.guard,
      allowScreen: true,
      allowInput: true,
      confirmCallback: async (request) => {
        confirmRequests.push(request);
        return true;
      },
    });
    const result = await confirming.inputHotkey({ keys: ["Ctrl", "Q"] });
    expect(result.ok).toBe(true);
    expect(confirmRequests).toHaveLength(1);
    expect(confirmRequests[0]).toMatchObject({
      tool: "desktop_input_hotkey",
      keys: ["Ctrl", "Q"],
    });
    expect(adapter.hotkey).toHaveBeenCalledWith({ keys: ["Ctrl", "Q"], confirmed: undefined });
  });
});

describe("DesktopController capabilities and caching", () => {
  it("gates screen tools by allow_screen and input tools by allow_input", async () => {
    const adapter = makeAdapter();
    const guard = makeGuard({ blocked: false });
    const controller = new DesktopController({
      adapter,
      gameGuard: guard.guard,
      capabilities: { allowScreen: true, allowInput: false },
    });

    expect(await controller.screenCapture({})).toMatchObject({ ok: true, unchanged: false });
    expect(await controller.inputElements({})).toMatchObject({
      ok: true,
      elements: [{ role: "push button", name: "OK" }],
    });
    expect(await controller.inputClick({ x: 1, y: 2 })).toMatchObject({
      ok: false,
      error: "capability_disabled",
    });
    expect(adapter.click).not.toHaveBeenCalled();

    controller.updateCapabilities({ allowInput: true, allow_screen: false });
    expect(await controller.captureScreen({})).toMatchObject({
      ok: false,
      error: "capability_disabled",
    });
    expect(await controller.inputClick({ x: 1, y: 2 })).toMatchObject({ ok: true, clicked: true });
  });

  it("uses ScreenCache to report unchanged frames and honour force_full", async () => {
    const adapter = makeAdapter();
    const guard = makeGuard({ blocked: false });
    const controller = new DesktopController({
      adapter,
      gameGuard: guard.guard,
      allowScreen: true,
      allowInput: true,
    });

    const first = await controller.screenCapture({
      max_dim: 800,
      quality: 80,
      diff_threshold: 0.02,
      region: { x: 1, y: 2, width: 300, height: 200 },
    });
    expect(first.ok).toBe(true);
    expect(first.unchanged).toBe(false);
    expect(first.imageBase64).toBeTruthy();
    expect(String(first.cacheKey)).toMatch(/^cache:\/\/sha256:/);
    expect(adapter.captureScreen).toHaveBeenCalledWith({
      max_dim: 800,
      quality: 80,
      diff_threshold: 0.02,
      region: { x: 1, y: 2, width: 300, height: 200 },
    });

    const second = await controller.screenCapture({});
    expect(second).toMatchObject({ ok: true, unchanged: true, cacheHit: true });
    expect(second.imageBase64).toBeUndefined();

    const forced = await controller.screenCapture({ force_full: true });
    expect(forced).toMatchObject({ ok: true, unchanged: false });
    expect(forced.imageBase64).toBeTruthy();
  });
});

describe("DesktopController confirmations", () => {
  it("requires confirmation for dangerous hotkeys, lock_screen, and confirmExecLocally", async () => {
    const adapter = makeAdapter();
    const guard = makeGuard({ blocked: false });

    const noConfirm = new DesktopController({
      adapter,
      gameGuard: guard.guard,
      allowInput: true,
    });
    expect(await noConfirm.inputHotkey({ keys: ["ctrl", "q"] })).toMatchObject({
      ok: false,
      error: "confirmation_required",
    });
    expect(await noConfirm.inputHotkey({ keys: ["Ctrl", "C"] })).toMatchObject({ ok: true });
    expect(await noConfirm.fastAction({ action: "lock_screen" })).toMatchObject({
      ok: false,
      error: "confirmation_required",
    });
    expect(await noConfirm.fastAction({ action: "open_app", target: "firefox" })).toMatchObject({
      ok: true,
    });

    const denied = new DesktopController({
      adapter,
      gameGuard: guard.guard,
      allowInput: true,
      confirmCallback: async () => false,
    });
    expect(await denied.inputHotkey({ keys: ["Alt", "F4"] })).toMatchObject({
      ok: false,
      error: "confirmation_denied",
    });

    const requests: Array<Record<string, unknown>> = [];
    const confirmed = new DesktopController({
      adapter,
      gameGuard: guard.guard,
      allowInput: true,
      confirmCallback: async (request) => {
        requests.push(request as unknown as Record<string, unknown>);
        return true;
      },
    });
    expect(await confirmed.fastAction({ action: "lock_screen" })).toMatchObject({ ok: true });
    expect(requests[0]).toMatchObject({ tool: "desktop_fast_action", action: "lock_screen" });

    const execLocally = new DesktopController({
      adapter,
      gameGuard: guard.guard,
      allowInput: true,
      confirmExecLocally: true,
    });
    expect(await execLocally.inputClick({ x: 5, y: 5 })).toMatchObject({
      ok: false,
      error: "confirmation_required",
    });
    expect(await execLocally.inputScroll({ x: 5, y: 5, delta_y: 1 })).toMatchObject({
      ok: false,
      error: "confirmation_required",
    });
    expect(await execLocally.inputType({ text: "hi" })).toMatchObject({
      ok: false,
      error: "confirmation_required",
    });

    const execLocallyConfirmed = new DesktopController({
      adapter,
      gameGuard: guard.guard,
      allowInput: true,
      confirmExecLocally: true,
      confirmCallback: async () => true,
    });
    expect(await execLocallyConfirmed.inputClick({ x: 5, y: 5 })).toMatchObject({ ok: true });
  });
});

describe("DesktopController pause latch, status and errors", () => {
  it("latches pauseByHuman/resume and emits status to the overlay callback", async () => {
    const adapter = makeAdapter();
    const guard = makeGuard({ blocked: false });
    const statuses: Array<{ paused: boolean; pausedByHuman: boolean }> = [];
    const controller = new DesktopController({
      adapter,
      gameGuard: guard.guard,
      allowInput: true,
      onStatus: (status) => statuses.push(status),
    });
    expect(await controller.inputClick({ x: 1, y: 1 })).toMatchObject({ ok: true });
    controller.pauseByHuman("manual pause");
    expect(controller.pausedByHuman).toBe(true);
    expect(statuses.at(-1)).toMatchObject({ paused: true, pausedByHuman: true });
    expect(await controller.inputType({ text: "x" })).toMatchObject({
      ok: false,
      error: "paused_by_human",
      reason: "manual pause",
    });
    controller.resume();
    expect(controller.pausedByHuman).toBe(false);
    expect(statuses.at(-1)).toMatchObject({ paused: false, pausedByHuman: false });
    expect(await controller.inputType({ text: "x" })).toMatchObject({ ok: true });
  });

  it("propagates adapter failures and catches adapter errors as adapter_unavailable", async () => {
    const failingAdapter = makeAdapter({
      click: vi.fn(async () => ({
        ok: false,
        error: "adapter_unavailable",
        reason: "xdotool missing",
      })),
      typeText: vi.fn(async () => {
        throw new Error("boom");
      }),
    });
    const guard = makeGuard({ blocked: false });
    const controller = new DesktopController({
      adapter: failingAdapter,
      gameGuard: guard.guard,
      allowInput: true,
    });
    expect(await controller.inputClick({ x: 1, y: 1 })).toEqual({
      ok: false,
      error: "adapter_unavailable",
      reason: "xdotool missing",
    });
    expect(await controller.inputType({ text: "hi" })).toEqual({
      ok: false,
      error: "adapter_unavailable",
      reason: "boom",
    });
  });

  it("supports live configure() updates for gameGuardEnabled and confirmExecLocally", async () => {
    const adapter = makeAdapter();
    const guard = new GameGuard({
      enabled: true,
      platform: "win32",
      listProcesses: () => ["vgc.exe"],
      getFullscreenWindow: () => null,
    });
    const controller = new DesktopController({
      adapter,
      gameGuard: guard,
      allowInput: false,
    });
    expect(await controller.inputClick({ x: 1, y: 1 })).toMatchObject({
      ok: false,
      error: "capability_disabled",
    });

    controller.configure({
      allowInput: true,
      gameGuardEnabled: true,
      confirmExecLocally: false,
    });
    expect(await controller.inputClick({ x: 1, y: 1 })).toMatchObject({
      ok: false,
      error: "paused_for_fullscreen_game",
    });

    controller.configure({
      gameGuardEnabled: false,
      confirmExecLocally: true,
      confirmCallback: async () => false,
    });
    expect(await controller.inputClick({ x: 1, y: 1 })).toMatchObject({
      ok: false,
      error: "confirmation_denied",
    });

    controller.configure({
      confirmCallback: async () => true,
    });
    expect(await controller.inputClick({ x: 1, y: 1 })).toMatchObject({ ok: true });
  });
});
