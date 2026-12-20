/** Config store persistence (injectable path, zero globals). */

import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { ConfigStore, type AgentCliConfig, defaultConfigPath } from "../src/config";

describe("ConfigStore", () => {
  let dir: string;
  let store: ConfigStore;

  beforeEach(async () => {
    dir = await mkdtemp(join(tmpdir(), "ovo-cli-config-"));
    store = new ConfigStore(join(dir, "nested", "config.json"));
  });

  afterEach(async () => {
    await rm(dir, { recursive: true, force: true });
  });

  const sample: AgentCliConfig = {
    serverUrl: "http://127.0.0.1:8090",
    token: "ovo_pat_abc",
    deviceCredential: "ovo_dev_abc",
    deviceName: "headless-box",
    pairingCode: "ABCD1234",
    platform: "linux-headless",
    fileRoot: "/home/ovo/work",
    deviceId: "dev-1",
    teamId: "team-1",
    pairedAt: "2026-01-01T00:00:00Z",
  };

  it("returns null when nothing is stored", () => {
    expect(store.load()).toBeNull();
    expect(store.exists()).toBe(false);
  });

  it("round-trips the full configuration (mkdir -p semantics)", () => {
    store.save(sample);
    expect(store.exists()).toBe(true);
    const loaded = store.load();
    expect(loaded).toEqual(sample);
  });

  it("normalises partial/legacy configurations", () => {
    store.save({
      serverUrl: "http://x",
      token: "t",
    } as AgentCliConfig);
    const loaded = store.load();
    expect(loaded?.deviceName).toBe("ovo-agent");
    expect(loaded?.platform).toBe("linux");
    expect(loaded?.deviceId).toBeNull();
    expect(loaded?.pairedAt).toBeNull();
    expect(loaded?.deviceCredential).toBeNull();
  });

  it("loads a code-only configuration (no user token, QA P1-5)", () => {
    store.save({
      serverUrl: "http://x",
      token: "",
      deviceCredential: "ovo_dev_secret",
      deviceName: "headless-box",
      pairingCode: "ABCD1234",
      platform: "linux-headless",
      fileRoot: "/tmp",
      deviceId: "dev-1",
      teamId: "team-1",
      pairedAt: "2026-01-01T00:00:00Z",
    } as AgentCliConfig);
    const loaded = store.load();
    expect(loaded).not.toBeNull();
    expect(loaded?.token).toBe("");
    expect(loaded?.deviceCredential).toBe("ovo_dev_secret");
    expect(loaded?.deviceId).toBe("dev-1");
    expect(loaded?.teamId).toBe("team-1");
  });

  it("rejects malformed configurations", async () => {
    const { mkdirSync, writeFileSync } = await import("node:fs");
    mkdirSync(join(dir, "nested"), { recursive: true });
    writeFileSync(join(dir, "nested", "config.json"), "{not valid json", "utf-8");
    expect(store.load()).toBeNull();

    // Valid JSON but missing required fields -> also null.
    writeFileSync(join(dir, "nested", "config.json"), JSON.stringify({ deviceName: "x" }), "utf-8");
    expect(store.load()).toBeNull();
  });

  it("clear removes the configuration", () => {
    store.save(sample);
    store.clear();
    expect(store.load()).toBeNull();
    expect(store.exists()).toBe(false);
  });

  it("defaultConfigPath honours XDG_CONFIG_HOME", () => {
    const original = process.env.XDG_CONFIG_HOME;
    process.env.XDG_CONFIG_HOME = "/xdg-test";
    try {
      expect(defaultConfigPath()).toContain("/xdg-test/ovo-agent/config.json");
    } finally {
      if (original === undefined) delete process.env.XDG_CONFIG_HOME;
      else process.env.XDG_CONFIG_HOME = original;
    }
  });
});