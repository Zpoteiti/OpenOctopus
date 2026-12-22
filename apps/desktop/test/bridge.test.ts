/** DeviceBridge: pairing / re-pairing / server switch / identity persistence. */

import { describe, expect, it, vi } from "vitest";

import type { DeviceAgentOptions, DeviceAgentStatus } from "@ovo/device-agent";

import { DeviceBridge, type DeviceAgentLike, type DeviceConfig } from "../src/device/bridge";

class FakeAgent implements DeviceAgentLike {
  status: DeviceAgentStatus = "idle";
  deviceId: string | null = null;
  teamId: string | null = null;
  deviceName: string | null = null;
  deviceCredential: string | null = null;
  started = 0;
  stopped = 0;
  codeUpdates: string[] = [];
  options: DeviceAgentOptions | null = null;
  emitStatus: ((status: DeviceAgentStatus, detail?: string) => void) | null = null;

  async start(): Promise<void> {
    this.started += 1;
    this.status = "online";
    this.deviceId = this.options?.deviceId ?? "device-uuid";
    this.teamId = this.options?.teamId ?? "team-uuid";
    this.deviceCredential = this.options?.deviceCredential ?? "ovo_dev_fake_credential";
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
      agent.emitStatus = onStatus;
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

  it("pairs: persists config, declares allow_browser, and saves the identity on online", async () => {
    const { bridge, savedConfigs, agents } = makeBridge(null);
    await bridge.pair(
      "CODE0001",
      "http://127.0.0.1:8090",
      "ovo_pat_test",
      "unit-desktop",
      "/tmp/ovo-desktop-root",
    );

    expect(savedConfigs.length).toBe(2);
    expect(savedConfigs[0]?.pairingCode).toBe("CODE0001");
    expect(savedConfigs.at(-1)?.deviceCredential).toBe("ovo_dev_fake_credential");
    expect(savedConfigs.at(-1)?.deviceId).toBe("device-uuid");
    expect(savedConfigs.at(-1)?.teamId).toBe("team-uuid");
    expect(agents.length).toBe(1);
    expect(agents[0]?.started).toBe(1);

    const options = agents[0]?.options;
    expect(options?.serverUrl).toBe("http://127.0.0.1:8090");
    expect(options?.deviceName).toBe("unit-desktop");
    expect(options?.fileRoot).toBe("/tmp/ovo-desktop-root");
    expect(options?.capabilities?.allow_exec).toBe(true);
    expect(options?.capabilities?.allow_file_write).toBe(true);
    expect(options?.capabilities?.allow_web_fetch).toBe(true);
    expect(options?.capabilities?.allow_browser).toBe(true);

    expect(bridge.getStatus()).toBe("online");
    expect(bridge.getSnapshot().paired).toBe(true);
    expect(bridge.getSnapshot().deviceName).toBe("unit-desktop");
    expect(bridge.getSnapshot().deviceId).toBe("device-uuid");
    expect(bridge.getSnapshot().teamId).toBe("team-uuid");

    // Repeated online status with unchanged identity does not spam config saves.
    agents[0]?.emitStatus?.("online");
    expect(savedConfigs.length).toBe(2);
  });

  it("restores saved credential/deviceId/teamId on restart without re-saving", async () => {
    const config: DeviceConfig = {
      serverUrl: "http://127.0.0.1:8090",
      token: "tok",
      deviceName: "saved-device",
      pairingCode: "CODE0009",
      fileRoot: "/tmp",
      deviceCredential: "ovo_dev_saved",
      deviceId: "device-saved",
      teamId: "team-saved",
    };
    const { bridge, agents, savedConfigs } = makeBridge(config);
    await bridge.startIfConfigured();
    expect(agents.length).toBe(1);
    const options = agents[0]?.options;
    expect(options?.pairingCode).toBe("CODE0009");
    expect(options?.deviceCredential).toBe("ovo_dev_saved");
    expect(options?.deviceId).toBe("device-saved");
    expect(options?.teamId).toBe("team-saved");
    expect(bridge.getStatus()).toBe("online");
    expect(bridge.getSnapshot().deviceId).toBe("device-saved");
    expect(bridge.getSnapshot().teamId).toBe("team-saved");
    expect(savedConfigs).toEqual([]);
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

/** M4: per-server credential isolation, server identity pinning, lastError. */

import type { DeviceBridgeDeps } from "../src/device/bridge";

function makeBridgeWith(initialConfig: DeviceConfig | null, extra: Partial<DeviceBridgeDeps> = {}) {
  const savedConfigs: DeviceConfig[] = [];
  const agents: FakeAgent[] = [];
  const bridge = new DeviceBridge({
    agentFactory: (options, onStatus) => {
      const agent = new FakeAgent();
      agent.options = options;
      agent.emitStatus = onStatus;
      agents.push(agent);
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
    clearConfig: () => undefined,
    onStatus: () => undefined,
    ...extra,
  });
  return { bridge, savedConfigs, agents };
}

const PAIRED_WITH_SERVER: DeviceConfig = {
  serverUrl: "https://cloud.example.com",
  token: "tok",
  deviceName: "mac",
  pairingCode: "CODE0001",
  fileRoot: "/tmp",
  deviceCredential: "ovo_dev_cloud_secret",
  deviceId: "device-cloud",
  teamId: "team-cloud",
  serverPublicKey: "cloud-key-b64",
  serverFingerprint: "OVO-1111-2222-3333-4444",
};

describe("DeviceBridge server isolation & identity", () => {
  it("setServer to a different origin never carries credentials, identity or the pinned key", async () => {
    const { bridge, savedConfigs, agents } = makeBridgeWith(PAIRED_WITH_SERVER);
    await bridge.setServer("https://other.example.com", "tok2");

    const options = agents[0]?.options;
    expect(options?.serverUrl).toBe("https://other.example.com");
    expect(options?.deviceCredential).toBeUndefined();
    expect(options?.deviceId).toBeUndefined();
    expect(options?.teamId).toBeUndefined();
    expect(options?.serverPublicKey).toBeUndefined();
    expect(savedConfigs.at(-1)).toMatchObject({
      serverUrl: "https://other.example.com",
      token: "tok2",
      deviceName: "mac",
      fileRoot: "/tmp",
    });
    // Nothing bound to the OLD server was written for the new one...
    const firstSave = savedConfigs[0];
    expect(firstSave?.deviceCredential).toBeUndefined();
    expect(firstSave?.serverPublicKey).toBeUndefined();
    // ...and going online persists a credential freshly minted by the NEW
    // server, never the old server's.
    const onlineSave = savedConfigs.at(-1);
    expect(onlineSave?.deviceCredential).toBeDefined();
    expect(JSON.stringify(savedConfigs)).not.toContain("ovo_dev_cloud_secret");
    expect(JSON.stringify(savedConfigs)).not.toContain("cloud-key-b64");
  });

  it("setServer to the SAME origin (any spelling) keeps the saved identity", async () => {
    const { bridge, agents } = makeBridgeWith(PAIRED_WITH_SERVER);
    await bridge.setServer("https://cloud.example.com:443/", "tok2");
    expect(agents[0]?.options?.deviceCredential).toBe("ovo_dev_cloud_secret");
    expect(agents[0]?.options?.deviceId).toBe("device-cloud");
    expect(agents[0]?.options?.teamId).toBe("team-cloud");
    expect(agents[0]?.options?.serverPublicKey).toBe("cloud-key-b64");
  });

  it("switching back restores that server's own saved profile", async () => {
    const otherProfile: DeviceConfig = {
      serverUrl: "https://other.example.com",
      token: "other-token",
      deviceName: "mac",
      pairingCode: "",
      fileRoot: "/tmp",
      deviceCredential: "ovo_dev_other_secret",
      deviceId: "device-other",
      serverPublicKey: "other-key-b64",
    };
    const requested: string[] = [];
    const { bridge, agents } = makeBridgeWith(PAIRED_WITH_SERVER, {
      loadServerProfile: (serverUrl) => {
        requested.push(serverUrl);
        return serverUrl === otherProfile.serverUrl ? otherProfile : null;
      },
    });
    await bridge.setServer("https://other.example.com", "tok2");
    expect(requested).toEqual(["https://other.example.com"]);
    expect(agents[0]?.options?.deviceCredential).toBe("ovo_dev_other_secret");
    expect(agents[0]?.options?.deviceId).toBe("device-other");
    expect(agents[0]?.options?.serverPublicKey).toBe("other-key-b64");
    expect(agents[0]?.options?.token).toBe("tok2"); // the caller's token wins
    expect(bridge.getSnapshot().serverPublicKey).toBe("other-key-b64");
  });

  it("pairing against a different origin does not send the old server's credential", async () => {
    const { bridge, agents } = makeBridgeWith(PAIRED_WITH_SERVER);
    await bridge.pair("CODE0009", "http://127.0.0.1:8090", "tok", "mac", "/tmp");
    expect(agents[0]?.options?.deviceCredential).toBeUndefined();
    expect(agents[0]?.options?.deviceId).toBeUndefined();
    expect(agents[0]?.options?.teamId).toBeUndefined();
    expect(agents[0]?.options?.serverPublicKey).toBeUndefined();
    expect(agents[0]?.options?.pairingCode).toBe("CODE0009");
  });

  it("re-pairing the original server restores its own saved identity", async () => {
    const { bridge, agents } = makeBridgeWith(PAIRED_WITH_SERVER, {
      loadServerProfile: (serverUrl) =>
        serverUrl === PAIRED_WITH_SERVER.serverUrl ? PAIRED_WITH_SERVER : null,
    });
    await bridge.pair("CODE0009", "http://127.0.0.1:8090", "tok", "mac", "/tmp");
    expect(agents[0]?.options?.deviceCredential).toBeUndefined();

    // Back on the cloud server: the engine restarts against it with ITS own
    // credential/identity/key (never the local server's).
    expect(agents).toHaveLength(1);
    await bridge.pair("CODE0010", "https://cloud.example.com", "tok", "mac", "/tmp");
    expect(agents).toHaveLength(2);
    expect(agents[0]?.stopped).toBe(1);
    const cloudAgent = agents[1]?.options;
    expect(cloudAgent?.serverUrl).toBe("https://cloud.example.com");
    expect(cloudAgent?.deviceCredential).toBe("ovo_dev_cloud_secret");
    expect(cloudAgent?.deviceId).toBe("device-cloud");
    expect(cloudAgent?.serverPublicKey).toBe("cloud-key-b64");
    expect(cloudAgent?.pairingCode).toBe("CODE0010");
    // A later re-pair against the same server keeps the engine (no restart).
    await bridge.pair("CODE0011", "https://cloud.example.com", "tok", "mac", "/tmp");
    expect(agents).toHaveLength(2);
    expect(agents[1]?.codeUpdates).toEqual(["CODE0011"]);
    expect(bridge.getSnapshot().serverUrl).toBe("https://cloud.example.com");
  });

  it("passes the pinned key and identity policy into the engine", async () => {
    const { bridge, agents } = makeBridgeWith(PAIRED_WITH_SERVER, { requireServerIdentity: true });
    await bridge.startIfConfigured();
    expect(agents[0]?.options?.serverPublicKey).toBe("cloud-key-b64");
    expect(agents[0]?.options?.requireServerIdentity).toBe(true);
    const snapshot = bridge.getSnapshot();
    expect(snapshot.serverPublicKey).toBe("cloud-key-b64");
    expect(snapshot.serverFingerprint).toBe("OVO-1111-2222-3333-4444");
    expect(snapshot.lastError).toBeNull();
  });

  it("persists a newly pinned server key immediately", async () => {
    const pinned = vi.fn();
    const { bridge, savedConfigs, agents } = makeBridgeWith(null, {
      onServerIdentityPinned: pinned,
    });
    await bridge.pair("CODE0001", "https://cloud.example.com", "tok", "mac", "/tmp");

    agents[0]?.options?.onServerIdentityPinned?.({
      publicKeyB64: "newly-pinned-key",
      fingerprint: "OVO-AAAA-BBBB-CCCC-DDDD",
    });
    expect(savedConfigs.at(-1)).toMatchObject({
      serverUrl: "https://cloud.example.com",
      serverPublicKey: "newly-pinned-key",
      serverFingerprint: "OVO-AAAA-BBBB-CCCC-DDDD",
    });
    expect(pinned).toHaveBeenCalledWith({
      serverUrl: "https://cloud.example.com",
      publicKeyB64: "newly-pinned-key",
      fingerprint: "OVO-AAAA-BBBB-CCCC-DDDD",
    });
    expect(bridge.getSnapshot().serverPublicKey).toBe("newly-pinned-key");
  });

  it("tracks lastError from error statuses and clears it when back online", async () => {
    const { bridge, agents } = makeBridgeWith(null);
    await bridge.pair("CODE0001", "https://cloud.example.com", "tok", "mac", "/tmp");
    expect(bridge.getSnapshot().lastError).toBeNull();

    agents[0]?.emitStatus?.("error", "server_identity_mismatch: possible MITM");
    expect(bridge.getSnapshot().lastError).toBe("server_identity_mismatch: possible MITM");

    agents[0]?.emitStatus?.("reconnecting", "retry in 10ms");
    expect(bridge.getSnapshot().lastError).toBe("server_identity_mismatch: possible MITM");

    agents[0]?.emitStatus?.("online");
    expect(bridge.getSnapshot().lastError).toBeNull();

    agents[0]?.emitStatus?.("error");
    expect(bridge.getSnapshot().lastError).toBe("unknown error");
  });
});
