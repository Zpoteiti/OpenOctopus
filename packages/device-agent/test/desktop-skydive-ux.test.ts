import { describe, expect, it, vi } from "vitest";
import { DesktopController } from "../src/desktop/desktop-controller";
import { isRiskyControlLabel, type DesktopAdapter } from "../src/desktop/types";

function makeFakeAdapter(): DesktopAdapter {
  return {
    platform: "linux",
    captureScreen: vi.fn(async () => ({
      ok: true,
      data: { imageBase64: Buffer.from("png").toString("base64"), mimeType: "image/png", width: 100, height: 100 },
    })),
    getElements: vi.fn(async () => ({ ok: true, data: { elements: [] } })),
    click: vi.fn(async () => ({ ok: true, data: { clicked: true } })),
    scroll: vi.fn(async () => ({ ok: true, data: { scrolled: true } })),
    typeText: vi.fn(async () => ({ ok: true, data: { typed: true } })),
    hotkey: vi.fn(async () => ({ ok: true, data: { sent: true } })),
    fastAction: vi.fn(async () => ({ ok: true, data: { ran: true } })),
    getActiveWindowTitle: vi.fn(async () => "TestWindow"),
  };
}

describe("P2 Skydive-aligned DesktopController UX", () => {
  it("detects bilingual risky control labels", () => {
    expect(isRiskyControlLabel("Send")).toBe(true);
    expect(isRiskyControlLabel("Delete Forever")).toBe(true);
    expect(isRiskyControlLabel("Pay Now")).toBe(true);
    expect(isRiskyControlLabel("提交")).toBe(true);
    expect(isRiskyControlLabel("确认支付")).toBe(true);
    expect(isRiskyControlLabel("发送")).toBe(true);
    expect(isRiskyControlLabel("Settings")).toBe(false);
  });

  it("enforces risky control-name hard confirmation floor even when confirmExecLocally is false", async () => {
    const adapter = makeFakeAdapter();
    const confirmCallback = vi.fn(async () => false);
    const controller = new DesktopController({
      adapter,
      allowInput: true,
      gameGuardEnabled: false,
      confirmExecLocally: false,
      confirmCallback,
    });

    const denied = await controller.inputClick({ x: 100, y: 200, label: "发送" });
    expect(denied.ok).toBe(false);
    expect(denied.error).toBe("confirmation_denied");
    expect(confirmCallback).toHaveBeenCalledTimes(1);
    expect(adapter.click).not.toHaveBeenCalled();

    const safe = await controller.inputClick({ x: 100, y: 200, label: "Settings" });
    expect(safe.ok).toBe(true);
    expect(adapter.click).toHaveBeenCalledTimes(1);
  });

  it("supports Guide Mode (highlights target without clicking) and actionSpeed pacing", async () => {
    const adapter = makeFakeAdapter();
    const highlights: unknown[] = [];
    const delays: number[] = [];
    const controller = new DesktopController({
      adapter,
      allowInput: true,
      gameGuardEnabled: false,
      guideMode: true,
      actionSpeed: "deliberate",
      sleep: async (ms) => {
        delays.push(ms);
      },
      onGuideHighlight: (step) => highlights.push(step),
    });

    const guided = await controller.inputClick({ x: 500, y: 400, label: "Submit" });
    expect(guided.ok).toBe(true);
    expect(guided.guided).toBe(true);
    expect(adapter.click).not.toHaveBeenCalled();
    expect(highlights).toHaveLength(1);

    controller.configure({ guideMode: false, actionSpeed: "deliberate" });
    const clicked = await controller.inputClick({ x: 500, y: 400, label: "Next" });
    expect(clicked.ok).toBe(true);
    expect(delays).toEqual([350]);
    expect(typeof clicked.durationMs).toBe("number");
  });

  it("distinguishes softPause vs hardStop and records step telemetry", async () => {
    const adapter = makeFakeAdapter();
    const controller = new DesktopController({
      adapter,
      allowInput: true,
      gameGuardEnabled: false,
    });

    controller.softPause("user_typing");
    expect(controller.getStatus().pauseMode).toBe("soft_pause");
    const blocked = await controller.inputClick({ x: 10, y: 10, label: "Tab" });
    expect(blocked.ok).toBe(false);
    expect(blocked.error).toBe("paused_by_human");

    controller.hardStop("esc_pressed");
    expect(controller.getStatus().pauseMode).toBe("hard_stop");

    controller.resume();
    expect(controller.getStatus().pauseMode).toBe("none");
    await controller.inputClick({ x: 10, y: 10, label: "Tab" });

    const telemetry = controller.getStepTelemetry();
    expect(telemetry.length).toBeGreaterThanOrEqual(2);
    expect(telemetry[0]?.error).toBe("paused_by_human");
    expect(telemetry[telemetry.length - 1]?.ok).toBe(true);
  });
});
