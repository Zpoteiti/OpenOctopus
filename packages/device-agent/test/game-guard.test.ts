import { describe, expect, it, vi } from "vitest";

import { GameGuard } from "../src/desktop/game-guard";

describe("GameGuard", () => {
  it("blocks Windows anti-cheat processes (Vanguard / EAC / BattlEye / ACE-Guard)", async () => {
    const tokens = [
      "vgc.exe",
      "vgk.sys",
      "easyanticheat",
      "easyanticheat_eos",
      "beservice",
      "bedaisy",
      "ace-guard",
      "sguard64",
    ];
    for (const token of tokens) {
      const guard = new GameGuard({
        platform: "win32",
        listProcesses: () => ["explorer.exe", token],
        getFullscreenWindow: () => null,
      });
      const status = await guard.check();
      expect(status.blocked).toBe(true);
      expect(status.detected?.map((name) => name.toLowerCase())).toContain(token);
    }
  });

  it("blocks Windows exclusive fullscreen game windows", async () => {
    const guard = new GameGuard({
      platform: "win32",
      listProcesses: () => ["explorer.exe", "steam.exe"],
      getFullscreenWindow: () => "Counter-Strike 2",
    });
    const status = await guard.check();
    expect(status.blocked).toBe(true);
    expect(status.detected).toContain("Counter-Strike 2");
    expect(status.reason).toBeTruthy();
  });

  it("blocks Linux gamescope/easyanticheat/battleye processes and steam_app_* fullscreen windows", async () => {
    for (const process of ["easyanticheat", "battleye", "gamescope"]) {
      const guard = new GameGuard({
        platform: "linux",
        listProcesses: () => ["bash", process],
        getFullscreenWindow: () => null,
      });
      expect((await guard.check()).blocked).toBe(true);
    }

    const steamGuard = new GameGuard({
      platform: "linux",
      listProcesses: () => ["bash", "steam"],
      getFullscreenWindow: () => "steam_app_730",
    });
    const status = await steamGuard.check();
    expect(status.blocked).toBe(true);
    expect(status.detected).toContain("steam_app_730");

    const desktopGuard = new GameGuard({
      platform: "linux",
      listProcesses: () => ["bash", "firefox"],
      getFullscreenWindow: () => "Firefox",
    });
    expect((await desktopGuard.check()).blocked).toBe(false);
  });

  it("blocks macOS anti-cheat processes and fullscreen game windows", async () => {
    const processGuard = new GameGuard({
      platform: "darwin",
      listProcesses: () => ["Finder", "EasyAntiCheat"],
      getFullscreenWindow: () => null,
    });
    expect((await processGuard.check()).blocked).toBe(true);

    const windowGuard = new GameGuard({
      platform: "darwin",
      listProcesses: () => ["Finder"],
      getFullscreenWindow: () => ({ title: "Valorant", fullscreen: true }),
    });
    const status = await windowGuard.check();
    expect(status.blocked).toBe(true);
    expect(status.detected?.[0]).toContain("Valorant");
  });

  it("caches probe results for the 2s TTL and refreshes afterwards", async () => {
    let now = 1_000;
    const listProcesses = vi.fn(() => [] as string[]);
    const getFullscreenWindow = vi.fn(() => null);
    const guard = new GameGuard({
      platform: "linux",
      ttlMs: 2000,
      now: () => now,
      listProcesses,
      getFullscreenWindow,
    });
    expect((await guard.check()).blocked).toBe(false);
    now += 1500;
    expect((await guard.check()).blocked).toBe(false);
    expect(listProcesses).toHaveBeenCalledTimes(1);
    expect(getFullscreenWindow).toHaveBeenCalledTimes(1);

    now += 600;
    expect((await guard.check()).blocked).toBe(false);
    expect(listProcesses).toHaveBeenCalledTimes(2);
    expect(getFullscreenWindow).toHaveBeenCalledTimes(2);

    guard.invalidate();
    await guard.check();
    expect(listProcesses).toHaveBeenCalledTimes(3);
  });

  it("honours enabled: false without probing", async () => {
    const listProcesses = vi.fn(() => ["vgc.exe"]);
    const guard = new GameGuard({
      enabled: false,
      platform: "win32",
      listProcesses,
      getFullscreenWindow: () => "Game",
    });
    const status = await guard.check();
    expect(status).toEqual({ blocked: false });
    expect(listProcesses).not.toHaveBeenCalled();
  });

  it("never throws when probes are missing or fail", async () => {
    const guard = new GameGuard({
      platform: "linux",
      listProcesses: () => {
        throw new Error("no /proc");
      },
      getFullscreenWindow: () => {
        throw new Error("no xprop");
      },
    });
    await expect(guard.check()).resolves.toEqual({ blocked: false });
  });
});
