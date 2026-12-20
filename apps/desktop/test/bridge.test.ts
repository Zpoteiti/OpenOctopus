/** DeviceBridge: pairing / re-pairing / server switch / unpair state flow. */

import { describe, expect, it } from "vitest";

import type { DeviceAgentOptions, DeviceAgentStatus } from "@ovo/device-agent";

import { DeviceBridge, type DeviceAgentLike, type DeviceConfig } from "../src/device/bridge";

class FakeAgent implements DeviceAgentLike {
  status: DeviceAgentStatus = "idle";
  deviceId: string | null = null;
  teamId: string | null = null;
  deviceName: string | null = null;
  started = 0;
  stopped = 0;
  codeUpdates: string[] = [];
  options: DeviceAgentOptions | null = null;

  async start(): Promise<void> {
    this.started += 1;
    this.status = "online";
    this.deviceId = "device-uuid";
    this.teamId = "team-uuid";
    this.deviceName = this.options?.deviceName ?? "fake";
  }

  stop(): void {
    this.stopped += 1;
    this.status = "idle";
  }

  setPairingCode(code: string): void {
    this.codeUpdates.push(code);
  }
}

function makeBridge(initialConfig: DeviceConfig | null = null) {
  const savedConfigs: DeviceConfig[] = [];
  let cleared = 0;
  const statuses: DeviceAgentStatus[] = [];
  const agents: FakeAgent[] = [];

  const bridge = new DeviceBridge({
    agentFactory: (options, onStatus) => {
      const agent = new FakeAgent();
      agent.options = options;
      agents.push(agent);
      // Wire the fake's status changes through the bridge callback path.
      const originalStart = agent.start.bind(agent);
      agent.start = async () => {
        onStatus("pairing");
        await originalStart();
        onStatus("online");
      };
      return agent;
    },
    loadConfig: () => initialConfig,
    saveConfig: (config) => savedConfigs.push(config),
    clearConfig: () => {
      cleared += 1;
    },
    onStatus: (status) => statuses.push(status),
  });

  return { bridge, savedConfigs, agents, statuses, clearedCount: () => cleared };
}

describe("DeviceBridge", () => {
  it("starts nothing when no configuration is saved", async () => {
    const { bridge, agents } = makeBridge(null);
    await bridge.startIfConfigured();
    expect(agents.length).toBe(0);
    expect(bridge.getStatus()).toBe("idle");
    expect(bridge.getSnapshot().paired).toBe(false);
  });

  it("pairs: persists config, starts the engine with declared capabilities", async () => {
    const { bridge, savedConfigs, agents } = makeBridge(null);
    await bridge.pair(
      "CODE0001",
      "http://127.0.0.1:8090",
      "ovo_pat_test",
      "unit-desktop",
      "/tmp/ovo-desktop-root",
    );

    expect(savedConfigs.length).toBe(1);
    expect(savedConfigs[0]?.pairingCode).toBe("CODE0001");
    expect(agents.length).toBe(1);
    expect(agents[0]?.started).toBe(1);

    const options = agents[0]?.options;
    expect(options?.serverUrl).toBe("http://127.0.0.1:8090");
    expect(options?.deviceName).toBe("unit-desktop");
    expect(options?.fileRoot).toBe("/tmp/ovo-desktop-root");
    expect(options?.capabilities?.allow_exec).toBe(true);
    expect(options?.capabilities?.allow_browser).toBe(false); // P3-PR3 flips this

    expect(bridge.getStatus()).toBe("online");
    expect(bridge.getSnapshot().paired).toBe(true);
    expect(bridge.getSnapshot().deviceName).toBe("unit-desktop");
  });

  it("re-pairing updates the code on a running engine (no restart)", async () => {
    const { bridge, agents, savedConfigs } = makeBridge(null);
    await bridge.pair("CODE0001", "http://127.0.0.1:8090", "tok", "d", "/tmp");
    expect(agents.length).toBe(1);

    await bridge.pair("CODE0002", "http://127.0.0.1:8090", "tok", "d", "/tmp");
    expect(agents.length).toBe(1); // same engine, no restart
    expect(agents[0]?.codeUpdates).toEqual(["CODE0002"]);
    expect(savedConfigs.at(-1)?.pairingCode).toBe("CODE0002");
  });

  it("auto-starts from the saved configuration", async () => {
    const config: DeviceConfig = {
      serverUrl: "http://127.0.0.1:8090",
      token: "tok",
      deviceName: "saved-device",
      pairingCode: "CODE0009",
      fileRoot: "/tmp",
    };
    const { bridge, agents } = makeBridge(config);
    await bridge.startIfConfigured();
    expect(agents.length).toBe(1);
    expect(agents[0]?.options?.pairingCode).toBe("CODE0009");
    expect(bridge.getStatus()).toBe("online");
  });

  it("setServer restarts the engine against the new server", async () => {
    const { bridge, agents } = makeBridge(null);
    await bridge.pair("CODE0001", "http://old:8090", "tok", "d", "/tmp");
    expect(agents.length).toBe(1);

    await bridge.setServer("http://new:8090", "tok2");
    expect(agents.length).toBe(2);
    expect(agents[0]?.stopped).toBe(1);
    expect(agents[1]?.options?.serverUrl).toBe("http://new:8090");
    expect(agents[1]?.options?.token).toBe("tok2");
  });

  it("unpair stops the engine and forgets everything", async () => {
    const { bridge, agents, statuses, clearedCount } = makeBridge(null);
    await bridge.pair("CODE0001", "http://127.0.0.1:8090", "tok", "d", "/tmp");

    await bridge.unpair();
    expect(agents[0]?.stopped).toBe(1);
    expect(bridge.getStatus()).toBe("idle");
    expect(bridge.getSnapshot().serverUrl).toBeNull();
    expect(clearedCount()).toBe(1);
    expect(statuses).toContain("idle");
  });
});