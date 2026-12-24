import { describe, expect, it, vi } from "vitest";
import { isRiskyControlLabel, shouldRequireLocalConfirm } from "../src/main/desktop/confirm";
import { DesktopControlManager } from "../src/main/desktop/manager";

describe("P2 Desktop shell Skydive UX", () => {
  it("always requires confirmation for risky control labels even when confirmExecLocally is false", async () => {
    expect(isRiskyControlLabel("Delete")).toBe(true);
    expect(isRiskyControlLabel("确认支付")).toBe(true);
    expect(
      shouldRequireLocalConfirm({
        toolName: "desktop_input_click",
        isRiskyControl: true,
        policyConfirmExecLocally: false,
        userConfirmExecLocally: false,
      }),
    ).toBe(true);

    const confirmReq = vi.fn(async () => ({ approved: false, reason: "denied" as const }));
    const mgr = new DesktopControlManager({
      confirm: { request: confirmReq },
    });

    const res = await mgr.confirmAction({
      toolName: "desktop_input_click",
      arguments: { label: "删除文件" },
    });
    expect(res.approved).toBe(false);
    expect(confirmReq).toHaveBeenCalledTimes(1);

    const safeRes = await mgr.confirmAction({
      toolName: "desktop_input_click",
      arguments: { label: "查看日志" },
    });
    expect(safeRes.approved).toBe(true);
    expect(confirmReq).toHaveBeenCalledTimes(1);
  });

  it("tracks guideMode, actionSpeed, and distinct pause vs stop states", () => {
    const overlay = { show: vi.fn(), update: vi.fn(), hide: vi.fn() };
    const mgr = new DesktopControlManager({ overlay });

    const updated = mgr.setConfig({ guideMode: true, actionSpeed: "fast" });
    expect(updated.guideMode).toBe(true);
    expect(updated.actionSpeed).toBe("fast");

    const paused = mgr.pause("checking_form");
    expect(paused.pausedByHuman).toBe(true);
    expect(paused.pauseMode).toBe("soft_pause");
    expect(overlay.update).toHaveBeenCalled();

    const resumed = mgr.resume();
    expect(resumed.pausedByHuman).toBe(false);
    expect(resumed.pauseMode).toBe("none");

    const stopped = mgr.stop("esc_kill");
    expect(stopped.pausedByHuman).toBe(true);
    expect(stopped.pauseMode).toBe("hard_stop");
    expect(overlay.hide).toHaveBeenCalled();
  });
});
