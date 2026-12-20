/** CLI commands: pair / start / status / unpair / install-service (injected deps). */

import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";

import type { DeviceAgentOptions, DeviceAgentStatus } from "@ovo/device-agent";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import {
  headlessCapabilities,
  installServiceCommand,
  pairCommand,
  startCommand,
  statusCommand,
  unpairCommand,
  type AgentLike,
  type CommandDeps,
} from "../src/commands";
import { ConfigStore } from "../src/config";

class FakeAgent implements AgentLike {
  status: DeviceAgentStatus = "idle";
  deviceId: string | null = null;
  teamId: string | null = null;
  /** Simulates the server-issued persistent credential (QA P1-5). */
  deviceCredential: string | null = null;
  started = 0;
  stopped = 0;
  options: DeviceAgentOptions | null = null;
  /** Simulated server response timing. */
  private onlineAfterMs = 50;

  constructor(options: DeviceAgentOptions) {
    this.options = options;
    this.deviceCredential = options.deviceCredential ?? null;
  }

  setOnlineAfterMs(ms: number) {
    this.onlineAfterMs = ms;
  }

  async start(): Promise<void> {
    this.started += 1;
    const deadline = Date.now() + this.onlineAfterMs;
    while (Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
    if (this.status === "idle" || this.status === "pairing") {
      this.status = "online";
      this.deviceId = "device-uuid-1";
      this.teamId = "team-uuid-1";
      if (!this.deviceCredential) {
        // The server mints the credential exactly once, at first pairing.
        this.deviceCredential = "ovo_dev_fake_credential";
      }
    }
    // Stay "running" until stop() flips the stopped counter.
    while (this.stopped === 0) {
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
  }

  stop(): void {
    this.stopped += 1;
    this.status = "idle";
  }

  setPairingCode(code: string): void {
    if (this.options) this.options.pairingCode = code;
  }
}

function makeDeps(initial?: Record<string, unknown>): {
  deps: CommandDeps;
  agents: FakeAgent[];
  store: ConfigStore;
  writtenUnits: Array<{ path: string; content: string }>;
  ranCommands: string[];
} {
  const dir = tmpdir();
  const store = new ConfigStore(join(dir, `ovo-cli-test-${Date.now()}-${Math.random()}.json`));
  if (initial) {
    store.save(initial as never);
  }
  const agents: FakeAgent[] = [];
  const writtenUnits: Array<{ path: string; content: string }> = [];
  const ranCommands: string[] = [];

  const deps: CommandDeps = {
    config: store,
    agentFactory: (options, _onStatus) => {
      const agent = new FakeAgent(options);
      agents.push(agent);
      return agent;
    },
    writeUnit: (path, content) => writtenUnits.push({ path, content }),
    run: async (command) => {
      ranCommands.push(command);
      return { ok: true, output: "" };
    },
    execStart: "node /opt/ovo-agent/dist/cli.cjs start",
  };
  return { deps, agents, store, writtenUnits, ranCommands };
}

describe("headless device.hello capabilities", () => {
  it("declares browser: false explicitly (no co-browser on headless Linux)", () => {
    const capabilities = headlessCapabilities();
    expect(capabilities.allow_browser).toBe(false);
    expect(capabilities.allow_exec).toBe(true);
    expect(capabilities.allow_file_write).toBe(true);
    expect(capabilities.allow_web_fetch).toBe(true);
  });
});

describe("pairCommand", () => {
  let cleanup: string[] = [];

  beforeEach(() => {
    cleanup = [];
  });

  afterEach(async () => {
    for (const path of cleanup) {
      await rm(path, { force: true });
    }
  });

  it("saves config, verifies pairing, records device/team ids", async () => {
    const { deps, agents, store } = makeDeps();
    cleanup.push(store.path);

    const result = await pairCommand(
      deps,
      { server: "http://127.0.0.1:8090", code: "ABCD1234", name: "headless-box", token: "ovo_pat_x" },
      2000,
    );

    expect(result.ok).toBe(true);
    expect(result.deviceId).toBe("device-uuid-1");
    expect(result.teamId).toBe("team-uuid-1");
    expect(result.deviceName).toBe("headless-box");

    const config = store.load();
    expect(config?.deviceName).toBe("headless-box");
    expect(config?.pairingCode).toBe("ABCD1234");
    expect(config?.deviceId).toBe("device-uuid-1");
    expect(config?.pairedAt).toBeTruthy();
    // QA P1-5: the issued device credential is persisted for restarts.
    expect(config?.deviceCredential).toBe("ovo_dev_fake_credential");

    // The engine declared the headless hello capabilities.
    const agent = agents[0]!;
    expect(agent.started).toBe(1);
    expect(agent.stopped).toBe(1); // pair stops after verification
    expect(agent.options?.capabilities?.allow_browser).toBe(false);
    expect(agent.options?.platform).toBe("linux-headless");
  });

  it("pairs with the code alone — no --token required (QA P1-5)", async () => {
    const { deps, store } = makeDeps();
    cleanup.push(store.path);

    const result = await pairCommand(
      deps,
      { server: "http://127.0.0.1:8090", code: "ABCD1234", name: "headless-box" },
      2000,
    );

    expect(result.ok).toBe(true);
    expect(result.deviceId).toBe("device-uuid-1");
    expect(result.teamId).toBe("team-uuid-1");

    const config = store.load();
    expect(config?.token).toBe("");
    expect(config?.deviceCredential).toBe("ovo_dev_fake_credential");
    expect(config?.deviceId).toBe("device-uuid-1");
    expect(config?.teamId).toBe("team-uuid-1");
  });

  it("times out honestly when the server never answers", async () => {
    const { deps, agents, store } = makeDeps();
    cleanup.push(store.path);
    agents.push(new FakeAgent({ serverUrl: "", token: "", pairingCode: "", deviceName: "", platform: "", fileRoot: "" } as never));
    // Force a slow fake: replace factory to return a never-online agent.
    deps.agentFactory = (options) => {
      const agent = new FakeAgent(options);
      agent.setOnlineAfterMs(10_000);
      // Override start to hang until stop.
      agent.start = async () => {
        agent.started += 1;
        while (agent.stopped === 0) {
          await new Promise((resolve) => setTimeout(resolve, 10));
        }
      };
      agents.push(agent);
      return agent;
    };

    const result = await pairCommand(
      deps,
      { server: "http://x", code: "C", name: "n", token: "t" },
      200,
    );
    expect(result.ok).toBe(false);
    expect(result.error).toContain("timed out");
  });
});

describe("startCommand / statusCommand / unpairCommand", () => {
  it("start refuses without a configuration", async () => {
    const { deps } = makeDeps();
    const result = await startCommand(deps);
    expect(result.ok).toBe(false);
    expect(result.error).toContain("not paired");
  });

  it("start runs the engine until the abort signal", async () => {
    const { deps, agents, store } = makeDeps({
      serverUrl: "http://127.0.0.1:8090",
      token: "t",
      deviceName: "headless-box",
      pairingCode: "C",
      platform: "linux",
      fileRoot: "/tmp",
      deviceId: null,
      teamId: null,
      pairedAt: null,
    });
    store.path; // no cleanup needed (temp path)

    const controller = new AbortController();
    const runPromise = startCommand(deps, undefined, controller.signal);
    await new Promise((resolve) => setTimeout(resolve, 120));
    expect(agents[0]?.started).toBe(1);
    expect(agents[0]?.status).toBe("online");
    controller.abort();
    const result = await runPromise;
    expect(result.ok).toBe(true);
    expect(agents[0]?.stopped).toBe(1);
  });

  it("status queries the server for the live online state (name-targeted)", async () => {
    const { deps, store } = makeDeps({
      serverUrl: "http://ovo.test",
      token: "t",
      deviceName: "headless-box",
      pairingCode: "C",
      platform: "linux",
      fileRoot: "/tmp",
      deviceId: "device-uuid-1",
      teamId: "team-uuid-1",
      pairedAt: null,
    });

    deps.rest = async (url) => {
      if (url.includes("/teams/me/space")) {
        return new Response(JSON.stringify({ id: "team-uuid-1" }), { status: 200 });
      }
      if (url.includes("/devices")) {
        return new Response(
          JSON.stringify([
            { id: "device-uuid-1", name: "headless-box", online: true },
            { id: "device-uuid-2", name: "other-box", online: false },
          ]),
          { status: 200 },
        );
      }
      return new Response("{}", { status: 404 });
    };

    const result = await statusCommand(deps);
    expect(result.configured).toBe(true);
    expect(result.online).toBe(true);
    expect(result.deviceId).toBe("device-uuid-1");
    void store;
  });

  it("status uses /devices/me with the device credential (QA P1-5)", async () => {
    const { deps } = makeDeps({
      serverUrl: "http://ovo.test",
      token: "",
      deviceCredential: "ovo_dev_secret",
      deviceName: "headless-box",
      pairingCode: "C",
      platform: "linux",
      fileRoot: "/tmp",
      deviceId: "device-uuid-1",
      teamId: "team-uuid-1",
      pairedAt: null,
    });

    const seenUrls: string[] = [];
    deps.rest = async (url, init) => {
      seenUrls.push(url);
      const auth = (init?.headers as Record<string, string> | undefined)?.Authorization ?? "";
      expect(auth).toBe("Bearer ovo_dev_secret");
      if (url.includes("/api/v2/devices/me")) {
        return new Response(
          JSON.stringify({
            device_id: "device-uuid-1",
            team_id: "team-uuid-1",
            name: "headless-box",
            online: true,
          }),
          { status: 200 },
        );
      }
      return new Response("{}", { status: 404 });
    };

    const result = await statusCommand(deps);
    expect(result.configured).toBe(true);
    expect(result.online).toBe(true);
    expect(result.deviceId).toBe("device-uuid-1");
    // The legacy personal-space path must NOT be used when a credential exists.
    expect(seenUrls.some((url) => url.includes("/teams/me/space"))).toBe(false);
  });

  it("status reports unreachable servers gracefully", async () => {
    const { deps } = makeDeps({
      serverUrl: "http://down",
      token: "t",
      deviceName: "box",
      pairingCode: "C",
      platform: "linux",
      fileRoot: "/tmp",
      deviceId: null,
      teamId: null,
      pairedAt: null,
    });
    deps.rest = async () => new Response("boom", { status: 502 });
    const result = await statusCommand(deps);
    expect(result.configured).toBe(true);
    expect(result.detail).toContain("502");
  });

  it("status on a fresh machine reports not configured", async () => {
    const { deps } = makeDeps();
    const result = await statusCommand(deps);
    expect(result.configured).toBe(false);
  });

  it("unpair clears the configuration", async () => {
    const { deps, store } = makeDeps({
      serverUrl: "http://x",
      token: "t",
      deviceName: "box",
      pairingCode: "C",
      platform: "linux",
      fileRoot: "/tmp",
      deviceId: null,
      teamId: null,
      pairedAt: null,
    });
    const result = await unpairCommand(deps);
    expect(result.ok).toBe(true);
    expect(store.load()).toBeNull();
  });
});

describe("installServiceCommand", () => {
  it("renders the unit without installing (instructions printed)", async () => {
    const { deps, writtenUnits, ranCommands } = makeDeps();
    const result = await installServiceCommand(deps);
    expect(result.ok).toBe(true);
    expect(writtenUnits).toHaveLength(0);
    expect(ranCommands).toHaveLength(0);
    expect(result.instructions.join("\n")).toContain("[Unit]");
    expect(result.instructions.join("\n")).toContain("systemctl --user enable --now ovo-agent.service");
  });

  it("with --install writes the unit and runs the systemctl commands", async () => {
    const { deps, writtenUnits, ranCommands } = makeDeps();
    const result = await installServiceCommand(deps, {
      serviceName: "ovo-agent-lab",
      install: true,
    });
    expect(result.ok).toBe(true);
    expect(writtenUnits).toHaveLength(1);
    expect(writtenUnits[0]?.content).toContain("(ovo-agent-lab)");
    expect(writtenUnits[0]?.path).toContain("ovo-agent-lab.service");
    expect(ranCommands).toEqual([
      "systemctl --user daemon-reload",
      "systemctl --user enable --now ovo-agent-lab.service",
      "systemctl --user status ovo-agent-lab.service --no-pager",
    ]);
    expect(result.unitPath).toContain("ovo-agent-lab.service");
  });

  it("survives a failing systemctl (instructions still surfaced)", async () => {
    const { deps } = makeDeps();
    deps.run = async () => ({ ok: false, output: "systemctl: missing" });
    const result = await installServiceCommand(deps, { install: true });
    expect(result.ok).toBe(true);
    expect(result.instructions.join("\n")).toContain("exit issue");
  });
});