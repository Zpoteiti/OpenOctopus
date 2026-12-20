/**
 * Freefall mount orchestration (PURE logic — injected manager + config store,
 * unit-testable without spawning anything).
 *
 * The one-click card flow:
 *   detect -> choose strategy -> mount `freefall mcp` as a child of the
 *   Device MCP manager -> persist the choice -> the cloud Agent reaches
 *   Freefall tools through `target_device` routing (v4 `device.mcp_call`).
 *
 * RED LINE honoured: no Freefall source is ever bundled — only the local
 * `freefall` / `uvx` command is mounted.
 */

import type { DeviceMcpManager } from "@ovo/device-agent";

import {
  detectFreefallEnvironment,
  mountCommandFor,
  type EnvironmentProbe,
  type FreefallEnvironment,
} from "./detect";

export interface FreefallConfig {
  mounted: boolean;
  command: string | null;
  args: string[];
  mountedAt: string | null;
}

export interface FreefallMountDeps {
  manager: Pick<DeviceMcpManager, "mountChild" | "listMountedChildren" | "unmountChild">;
  probe: EnvironmentProbe;
  loadConfig: () => FreefallConfig | null;
  saveConfig: (config: FreefallConfig) => void;
}

export interface FreefallMountResult {
  mounted: boolean;
  strategy: string;
  command: string | null;
  args: string[];
  tools: string[];
  error?: string;
}

export const FREEFALL_CHILD_NAME = "freefall";

export async function detectEnvironment(deps: Pick<FreefallMountDeps, "probe">): Promise<FreefallEnvironment> {
  return detectFreefallEnvironment(deps.probe);
}

/** One-click detect + mount. Idempotent: re-mounting replaces the child. */
export async function mountFreefall(deps: FreefallMountDeps): Promise<FreefallMountResult> {
  const environment = await detectFreefallEnvironment(deps.probe);
  const command = mountCommandFor(environment);
  if (!command) {
    return {
      mounted: false,
      strategy: environment.strategy,
      command: null,
      args: [],
      tools: [],
      error: environment.guidance,
    };
  }

  // Replace any previous mount (idempotent one-click).
  if (deps.manager.listMountedChildren().includes(FREEFALL_CHILD_NAME)) {
    await deps.manager.unmountChild(FREEFALL_CHILD_NAME).catch(() => undefined);
  }

  try {
    const tools = await deps.manager.mountChild(FREEFALL_CHILD_NAME, command.command, command.args);
    deps.saveConfig({
      mounted: true,
      command: command.command,
      args: command.args,
      mountedAt: new Date().toISOString(),
    });
    return {
      mounted: true,
      strategy: environment.strategy,
      command: command.command,
      args: command.args,
      tools,
    };
  } catch (error) {
    return {
      mounted: false,
      strategy: environment.strategy,
      command: command.command,
      args: command.args,
      tools: [],
      error: error instanceof Error ? error.message : String(error),
    };
  }
}

/** Restore a previously mounted Freefall at app start (best effort). */
export async function restoreFreefallMount(deps: FreefallMountDeps): Promise<FreefallMountResult | null> {
  const config = deps.loadConfig();
  if (!config || !config.mounted || !config.command) return null;
  if (deps.manager.listMountedChildren().includes(FREEFALL_CHILD_NAME)) {
    return {
      mounted: true,
      strategy: "restored",
      command: config.command,
      args: config.args,
      tools: [],
    };
  }
  try {
    const tools = await deps.manager.mountChild(FREEFALL_CHILD_NAME, config.command, config.args);
    return { mounted: true, strategy: "restored", command: config.command, args: config.args, tools };
  } catch {
    // Stale mount (binary gone): keep the config so the UI can re-guide.
    return null;
  }
}

export function unmountFreefall(deps: FreefallMountDeps): { ok: boolean } {
  if (!deps.manager.listMountedChildren().includes(FREEFALL_CHILD_NAME)) {
    deps.saveConfig({ mounted: false, command: null, args: [], mountedAt: null });
    return { ok: true };
  }
  void deps.manager.unmountChild(FREEFALL_CHILD_NAME).catch(() => undefined);
  deps.saveConfig({ mounted: false, command: null, args: [], mountedAt: null });
  return { ok: true };
}