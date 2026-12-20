/** Freefall environment detection + mount orchestration (fake probe/manager). */

import { describe, expect, it } from "vitest";

import type { DeviceMcpManager } from "@ovo/device-agent";

import { detectFreefallEnvironment, mountCommandFor, type EnvironmentProbe } from "../src/main/freefall/detect";
import {
  FREEFALL_CHILD_NAME,
  mountFreefall,
  restoreFreefallMount,
  unmountFreefall,
  type FreefallConfig,
} from "../src/main/freefall/mount";

function makeProbe(present: Record<string, string | null>): EnvironmentProbe {
  return {
    which: async (binary: string) => present[binary] ?? null,
    capture: async (command: string, _args: string[]) =>
      command === "freefall" ? "freefall 1.2.3" : "Python 3.12.4",
  };
}

describe("Freefall environment detection", () => {
  it("prefers the native freefall binary", async () => {
    const environment = await detectFreefallEnvironment(
      makeProbe({ freefall: "/usr/local/bin/freefall", uv: "/usr/bin/uv", python3: "/usr/bin/python3" }),
    );
    expect(environment.freefall.available).toBe(true);
    expect(environment.freefall.version).toBe("freefall 1.2.3");
    expect(environment.strategy).toBe("freefall-mcp");
    expect(mountCommandFor(environment)).toEqual({ command: "freefall", args: ["mcp"] });
  });

  it("falls back to uvx when freefall is absent but uv exists", async () => {
    const environment = await detectFreefallEnvironment(makeProbe({ uv: "/usr/bin/uv" }));
    expect(environment.freefall.available).toBe(false);
    expect(environment.strategy).toBe("uvx-freefall");
    expect(mountCommandFor(environment)).toEqual({ command: "uvx", args: ["freefall", "mcp"] });
  });

  it("guides pip install when only python exists", async () => {
    const environment = await detectFreefallEnvironment(makeProbe({ python3: "/usr/bin/python3" }));
    expect(environment.python.available).toBe(true);
    expect(environment.strategy).toBe("python-pip");
    expect(environment.guidance).toContain("pip install freefall");
  });

  it("reports nothing usable when the environment is empty", async () => {
    const environment = await detectFreefallEnvironment(makeProbe({}));
    expect(environment.strategy).toBe("none");
    expect(mountCommandFor(environment)).toBeNull();
  });
});

class FakeManager {
  children = new Map<string, { command: string; args: string[]; tools: string[] }>();
  mountCalls: Array<{ name: string; command: string; args: string[] }> = [];
  failNextMount = false;

  async mountChild(name: string, command: string, args: string[]): Promise<string[]> {
    if (this.failNextMount) {
      this.failNextMount = false;
      throw new Error("freefall mcp crashed on startup");
    }
    this.mountCalls.push({ name, command, args });
    this.children.set(name, { command, args, tools: ["freefall_click", "freefall_type", "freefall_screenshot"] });
    return this.children.get(name)?.tools ?? [];
  }

  async unmountChild(name: string): Promise<void> {
    this.children.delete(name);
  }

  listMountedChildren(): string[] {
    return [...this.children.keys()];
  }
}

function makeDeps(probe: EnvironmentProbe, initial: FreefallConfig | null = null) {
  const manager = new FakeManager();
  let config = initial;
  const deps = {
    manager: manager as unknown as Pick<
      DeviceMcpManager,
      "mountChild" | "listMountedChildren" | "unmountChild"
    >,
    probe,
    loadConfig: () => config,
    saveConfig: (next: FreefallConfig) => {
      config = next;
    },
  };
  return { deps, manager, getConfig: () => config };
}

describe("Freefall one-click mount", () => {
  it("detects + mounts freefall mcp and persists the choice", async () => {
    const { deps, manager, getConfig } = makeDeps(makeProbe({ freefall: "/usr/local/bin/freefall" }));
    const result = await mountFreefall(deps);

    expect(result.mounted).toBe(true);
    expect(result.command).toBe("freefall");
    expect(result.args).toEqual(["mcp"]);
    expect(result.tools).toContain("freefall_click");
    expect(manager.mountCalls).toHaveLength(1);
    expect(manager.mountCalls[0]).toEqual({
      name: FREEFALL_CHILD_NAME,
      command: "freefall",
      args: ["mcp"],
    });
    expect(getConfig()?.mounted).toBe(true);
  });

  it("uses uvx when only uv is available", async () => {
    const { deps, manager } = makeDeps(makeProbe({ uv: "/usr/bin/uv" }));
    const result = await mountFreefall(deps);
    expect(result.mounted).toBe(true);
    expect(manager.mountCalls[0]?.command).toBe("uvx");
    expect(manager.mountCalls[0]?.args).toEqual(["freefall", "mcp"]);
  });

  it("fails gracefully with guidance when nothing is usable", async () => {
    const { deps, manager } = makeDeps(makeProbe({}));
    const result = await mountFreefall(deps);
    expect(result.mounted).toBe(false);
    expect(result.error).toBeTruthy();
    expect(manager.mountCalls).toHaveLength(0);
  });

  it("replaces a previous mount (idempotent one-click)", async () => {
    const { deps, manager } = makeDeps(makeProbe({ freefall: "/usr/local/bin/freefall" }));
    await manager.mountChild("freefall", "old-command", []);
    const result = await mountFreefall(deps);
    expect(result.mounted).toBe(true);
    expect(manager.listMountedChildren()).toEqual([FREEFALL_CHILD_NAME]);
    expect(manager.mountCalls.at(-1)?.command).toBe("freefall");
  });

  it("survives a crashing child (error surfaced, config untouched)", async () => {
    const { deps, manager, getConfig } = makeDeps(makeProbe({ freefall: "/usr/local/bin/freefall" }));
    manager.failNextMount = true;
    const result = await mountFreefall(deps);
    expect(result.mounted).toBe(false);
    expect(result.error).toContain("crashed");
    expect(getConfig()?.mounted).toBeUndefined();
  });

  it("restores a previously mounted child at app start", async () => {
    const { deps, manager } = makeDeps(makeProbe({ freefall: "/usr/local/bin/freefall" }), {
      mounted: true,
      command: "freefall",
      args: ["mcp"],
      mountedAt: "2026-01-01T00:00:00Z",
    });
    const result = await restoreFreefallMount(deps);
    expect(result?.mounted).toBe(true);
    expect(manager.listMountedChildren()).toContain(FREEFALL_CHILD_NAME);
  });

  it("unmount clears the manager child and the persisted config", async () => {
    const { deps, manager } = makeDeps(makeProbe({ freefall: "/usr/local/bin/freefall" }));
    await mountFreefall(deps);
    unmountFreefall(deps);
    expect(manager.listMountedChildren()).toHaveLength(0);
    expect(deps.loadConfig()?.mounted).toBe(false);
  });
});