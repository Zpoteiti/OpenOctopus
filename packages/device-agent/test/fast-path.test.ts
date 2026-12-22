import { describe, expect, it, vi } from "vitest";

import {
  FastPath,
  fastActionRequiresConfirm,
  getFastActionSpec,
  validateFastActionTarget,
} from "../src/desktop/fast-path";

describe("FastPath", () => {
  it("dispatches deterministic argv-only commands", async () => {
    const calls: Array<{ command: string; args: string[]; env?: NodeJS.ProcessEnv }> = [];
    const runner = vi.fn(async (command: string, args: string[], options?: { env?: NodeJS.ProcessEnv }) => {
      calls.push({ command, args, env: options?.env });
      return { stdout: "", stderr: "", code: 0 };
    });
    const fastPath = new FastPath("linux", runner);
    const result = await fastPath.execute("open_app", "firefox");
    expect(result).toMatchObject({ ok: true, action: "open_app", target: "firefox" });
    expect(calls[0]).toMatchObject({ command: "xdg-open", args: ["firefox"] });

    await fastPath.execute("media_play_pause");
    expect(calls[1]).toMatchObject({ command: "playerctl", args: ["play-pause"] });

    await fastPath.execute("volume_mute");
    expect(calls[2]?.command).toBe("wpctl");
    expect(calls[2]?.args).toEqual(["set-mute", "@DEFAULT_AUDIO_SINK@", "toggle"]);
  });

  it("marks lock_screen as requiresConfirm", async () => {
    expect(fastActionRequiresConfirm("lock_screen")).toBe(true);
    expect(getFastActionSpec("lock_screen")?.requiresConfirm).toBe(true);
    expect(getFastActionSpec("copy")?.requiresConfirm).toBe(false);
    expect(new FastPath("linux").requiresConfirm("lock_screen")).toBe(true);

    const runner = vi.fn(async () => ({ stdout: "", stderr: "", code: 0 }));
    const fastPath = new FastPath("linux", runner);
    const result = await fastPath.execute("lock_screen");
    expect(result.ok).toBe(true);
    expect(runner).toHaveBeenCalledWith("loginctl", ["lock-session"], expect.any(Object));
  });

  it("rejects shell metacharacters and option injection in targets", async () => {
    const unsafe = [
      "firefox; rm -rf /",
      "firefox && whoami",
      "firefox | cat",
      "$(whoami)",
      "`id`",
      "foo > bar",
      "--dangerous-option",
      "line\nbreak",
    ];
    for (const target of unsafe) {
      expect(validateFastActionTarget(target).ok).toBe(false);
    }
    expect(validateFastActionTarget("Firefox Browser").ok).toBe(true);
    expect(validateFastActionTarget(undefined)).toEqual({ ok: true });

    const runner = vi.fn(async () => ({ stdout: "", stderr: "", code: 0 }));
    const fastPath = new FastPath("linux", runner);
    const result = await fastPath.execute("open_app", "firefox; rm -rf /");
    expect(result.ok).toBe(false);
    expect(result.error).toBe("adapter_unavailable");
    expect(runner).not.toHaveBeenCalled();
  });

  it("requires a target for open_app/focus_window and reports missing helpers", async () => {
    const runner = vi.fn(async () => ({ stdout: "", stderr: "not found", code: 127 }));
    const fastPath = new FastPath("linux", runner);
    const missingTarget = await fastPath.execute("open_app");
    expect(missingTarget).toMatchObject({ ok: false, error: "adapter_unavailable" });
    expect(runner).not.toHaveBeenCalled();

    const failed = await fastPath.execute("open_app", "firefox");
    expect(failed).toMatchObject({ ok: false, error: "adapter_unavailable" });
    expect(failed.reason).toContain("not found");

    const unknown = await fastPath.execute("format_disk");
    expect(unknown).toMatchObject({ ok: false, error: "adapter_unavailable" });
  });

  it("uses platform-specific argv commands on Windows and macOS", async () => {
    const winCalls: Array<{ command: string; args: string[]; env?: NodeJS.ProcessEnv }> = [];
    const winRunner = vi.fn(async (command: string, args: string[], options?: { env?: NodeJS.ProcessEnv }) => {
      winCalls.push({ command, args, env: options?.env });
      return { stdout: "", stderr: "", code: 0 };
    });
    const winFast = new FastPath("win32", winRunner);
    await winFast.execute("open_app", "notepad.exe");
    expect(winCalls[0]?.command).toBe("powershell.exe");
    expect(winCalls[0]?.env?.OVO_FAST_TARGET).toBe("notepad.exe");
    expect(winCalls[0]?.args.join(" ")).toContain("Start-Process");

    const macCalls: Array<{ command: string; args: string[] }> = [];
    const macRunner = vi.fn(async (command: string, args: string[]) => {
      macCalls.push({ command, args });
      return { stdout: "", stderr: "", code: 0 };
    });
    const macFast = new FastPath("darwin", macRunner);
    await macFast.execute("open_app", "Safari");
    expect(macCalls[0]).toMatchObject({ command: "open", args: ["-a", "Safari"] });
  });
});
