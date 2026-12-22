/**
 * DeviceAgent state machine: pairing, heartbeat, RPC dispatch, exponential
 * backoff reconnect, token-based code refresh, needs_pairing recovery.
 */

import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";

import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { DeviceAgent, type DeviceAgentStatus } from "../src/agent";
import type { BrowserHandler } from "../src/browser-handler";
import { FakeWebSocket, PAIRED_FRAME } from "./fake-ws";

describe("DeviceAgent state machine", () => {
  let root: string;

  beforeEach(async () => {
    root = await mkdtemp(path.join(tmpdir(), "ovo-agent-"));
    await writeFile(path.join(root, "marker.txt"), "agent-marker\n", "utf-8");
  });

  afterEach(async () => {
    await rm(root, { recursive: true, force: true });
  });

  function makeAgent(
    fakes: FakeWebSocket[],
    overrides: Record<string, unknown> = {},
  ): DeviceAgent {
    return new DeviceAgent({
      serverUrl: "http://127.0.0.1:8090",
      token: "ovo_pat_test",
      pairingCode: "CODE0001",
      deviceName: "unit-test-device",
      platform: "linux-test",
      fileRoot: root,
      heartbeatIntervalMs: 20,
      reconnectBaseMs: 10,
      reconnectMaxMs: 50,
      wsFactory: (url: string) => {
        const fake = new FakeWebSocket(url);
        fakes.push(fake);
        return fake;
      },
      ...overrides,
    } as never);
  }

  it("pairs, goes online, heartbeats and answers RPCs", async () => {
    const fakes: FakeWebSocket[] = [];
    const agent = makeAgent(fakes);
    const cycle = agent.start();

    await vi.waitFor(() => expect(fakes.length).toBe(1));
    const fake = fakes[0]!;

    // The first frame is a v4 pair frame carrying the code + capabilities.
    await vi.waitFor(() => expect(fake.frames().length).toBeGreaterThanOrEqual(1));
    const pairFrame = fake.frames()[0]!;
    expect(pairFrame.type).toBe("pair");
    expect(pairFrame.pairing_code).toBe("CODE0001");
    expect(fake.url).toContain("/api/v2/devices/ws?token=ovo_pat_test");

    fake.receive(PAIRED_FRAME);
    await vi.waitFor(() => expect(agent.status).toBe("online"));
    expect(agent.deviceId).toBe(PAIRED_FRAME.device_id);
    expect(agent.teamId).toBe(PAIRED_FRAME.team_id);

    // Heartbeats keep last_seen_at fresh inside the server's online window.
    await vi.waitFor(() => expect(fake.heartbeats()).toBeGreaterThanOrEqual(1));

    // exec.run over the v4 bridge.
    fake.receive({
      type: "rpc.request",
      request_id: "r1",
      op: "exec.run",
      payload: { command: "cat marker.txt" },
    });
    await vi.waitFor(() => expect(fake.responses().length).toBe(1));
    const response = fake.responses()[0]!;
    expect(response.ok).toBe(true);
    const execPayload = response.result as { output?: string } | null;
    expect(String(execPayload?.output ?? "")).toContain("agent-marker");

    // file.list with an EMPTY path lists the root (iron law).
    fake.receive({
      type: "rpc.request",
      request_id: "r2",
      op: "file.list",
      payload: { path: "" },
    });
    await vi.waitFor(() => expect(fake.responses().length).toBe(2));
    const listing = fake.responses()[1]!;
    expect(listing.ok).toBe(true);
    const entries = (listing.result as { entries: Array<{ path: string }> }).entries;
    expect(entries.map((entry) => entry.path)).toContain("marker.txt");

    agent.stop();
    await cycle;
    expect(agent.status).toBe("idle");
  });

  it("answers unknown ops and browser ops without a surface", async () => {
    const fakes: FakeWebSocket[] = [];
    const agent = makeAgent(fakes);
    const cycle = agent.start();
    await vi.waitFor(() => expect(fakes.length).toBe(1));
    const fake = fakes[0]!;
    fake.receive(PAIRED_FRAME);
    await vi.waitFor(() => expect(agent.status).toBe("online"));

    fake.receive({
      type: "rpc.request",
      request_id: "r9",
      op: "browser.snapshot",
      payload: {},
    });
    await vi.waitFor(() => expect(fake.responses().length).toBe(1));
    expect(fake.responses()[0]!.ok).toBe(false);
    expect((fake.responses()[0]!.error as { code: string }).code).toBe("browser_unavailable");

    fake.receive({
      type: "rpc.request",
      request_id: "r10",
      op: "teleport",
      payload: {},
    });
    await vi.waitFor(() => expect(fake.responses().length).toBe(2));
    expect((fake.responses()[1]!.error as { code: string }).code).toBe("unknown_op");

    agent.stop();
    await cycle;
  });

  it("routes browser actions through an injected handler (co-browser slot)", async () => {
    const fakes: FakeWebSocket[] = [];
    const handler: BrowserHandler = {
      action: async (action, payload) => ({
        ok: true,
        result: { action, url: payload.url, browser: "fake-cobrowser" },
      }),
    };
    const agent = makeAgent(fakes, { browserHandler: handler });
    const cycle = agent.start();
    await vi.waitFor(() => expect(fakes.length).toBe(1));
    const fake = fakes[0]!;
    fake.receive(PAIRED_FRAME);
    await vi.waitFor(() => expect(agent.status).toBe("online"));

    fake.receive({
      type: "rpc.request",
      request_id: "b1",
      op: "browser.navigate",
      payload: { url: "https://ovo.example" },
    });
    await vi.waitFor(() => expect(fake.responses().length).toBe(1));
    const response = fake.responses()[0]!;
    expect(response.ok).toBe(true);
    expect((response.result as { browser: string }).browser).toBe("fake-cobrowser");

    agent.stop();
    await cycle;
  });

  it("reconnects with exponential backoff after a drop", async () => {
    const fakes: FakeWebSocket[] = [];
    const statuses: DeviceAgentStatus[] = [];
    const agent = makeAgent(fakes, {
      onStatusChange: (status: DeviceAgentStatus) => statuses.push(status),
    });
    const cycle = agent.start();
    await vi.waitFor(() => expect(fakes.length).toBe(1));
    const fake = fakes[0]!;
    fake.receive(PAIRED_FRAME);
    await vi.waitFor(() => expect(agent.status).toBe("online"));

    // The connection drops -> reconnecting with backoff, then a fresh attempt.
    fake.close();
    await vi.waitFor(() => expect(fakes.length).toBeGreaterThanOrEqual(2));
    expect(agent.status === "online" || agent.status === "reconnecting" || agent.status === "pairing").toBe(true);
    expect(statuses).toContain("online");
    expect(statuses.some((status) => status === "reconnecting")).toBe(true);

    // The second attempt re-pairs with the SAME stored code.
    const second = fakes[1]!;
    await vi.waitFor(() => expect(second.frames().length).toBeGreaterThanOrEqual(1));
    expect((second.frames()[0] as { pairing_code: string }).pairing_code).toBe("CODE0001");

    agent.stop();
    await cycle;
  });

  it("refreshes the pairing code via token when re-pairing fails", async () => {
    const fakes: FakeWebSocket[] = [];
    const agent = makeAgent(fakes, {
      fetchFreshPairingCode: async () => "CODE0002",
    });
    const cycle = agent.start();
    await vi.waitFor(() => expect(fakes.length).toBe(1));

    // First attempt: pairing rejected (stale code).
    fakes[0]!.receive({
      type: "pair_failed",
      error: { code: "invalid_pairing_code", message: "code already used" },
    });

    // Token-based refresh produced a fresh code -> the retry uses it.
    await vi.waitFor(() => expect(fakes.length).toBeGreaterThanOrEqual(2));
    const second = fakes[1]!;
    await vi.waitFor(() => expect(second.frames().length).toBeGreaterThanOrEqual(1));
    expect((second.frames()[0] as { pairing_code: string }).pairing_code).toBe("CODE0002");

    second.receive(PAIRED_FRAME);
    await vi.waitFor(() => expect(agent.status).toBe("online"));

    agent.stop();
    await cycle;
  });

  it("degrades to needs_pairing and resumes when a new code arrives", async () => {
    const fakes: FakeWebSocket[] = [];
    const agent = makeAgent(fakes, {
      fetchFreshPairingCode: async () => {
        throw new Error("no token access");
      },
    });
    const cycle = agent.start();
    await vi.waitFor(() => expect(fakes.length).toBe(1));

    fakes[0]!.receive({
      type: "pair_failed",
      error: { code: "invalid_pairing_code", message: "code expired" },
    });
    await vi.waitFor(() => expect(agent.status).toBe("needs_pairing"));

    // The UI supplies a fresh code -> the loop resumes pairing.
    agent.setPairingCode("CODE0003");
    await vi.waitFor(() => expect(fakes.length).toBeGreaterThanOrEqual(2));
    const second = fakes[1]!;
    await vi.waitFor(() => expect(second.frames().length).toBeGreaterThanOrEqual(1));
    expect((second.frames()[0] as { pairing_code: string }).pairing_code).toBe("CODE0003");

    second.receive(PAIRED_FRAME);
    await vi.waitFor(() => expect(agent.status).toBe("online"));

    agent.stop();
    await cycle;
  });

  it("dispatches browser.action (co-browser vocabulary) and device.mcp_call ops", async () => {
    const fakes: FakeWebSocket[] = [];
    const browserCalls: Array<{ action: string; payload: Record<string, unknown> }> = [];
    const agent = makeAgent(fakes, {
      browserHandler: {
        action: async (action: string, payload: Record<string, unknown>) => {
          browserCalls.push({ action, payload });
          return { ok: true, result: { action, browser: "fake-cobrowser" } };
        },
      },
      mcpManager: {
        callTool: async (tool: string, args: Record<string, unknown>) => ({
          tool,
          args,
          engine: "fake-mcp",
        }),
      },
    });
    const cycle = agent.start();
    await vi.waitFor(() => expect(fakes.length).toBe(1));
    const fake = fakes[0]!;
    fake.receive(PAIRED_FRAME);
    await vi.waitFor(() => expect(agent.status).toBe("online"));

    // browser.action: the full co-browser vocabulary rides the generic op.
    fake.receive({
      type: "rpc.request",
      request_id: "ba1",
      op: "browser.action",
      payload: { action: "click", x: 10, y: 20 },
    });
    await vi.waitFor(() => expect(fake.responses().length).toBe(1));
    expect(fake.responses()[0]!.ok).toBe(true);
    expect(browserCalls[0]?.action).toBe("click");

    // device.mcp_call: tools of MCP servers mounted on the device.
    fake.receive({
      type: "rpc.request",
      request_id: "mc1",
      op: "device.mcp_call",
      payload: { tool: "freefall_click", arguments: { x: 1, y: 2 } },
    });
    await vi.waitFor(() => expect(fake.responses().length).toBe(2));
    const mcpResponse = fake.responses()[1]!;
    expect(mcpResponse.ok).toBe(true);
    expect(mcpResponse.result).toMatchObject({ tool: "freefall_click", engine: "fake-mcp" });

    agent.stop();
    await cycle;
  });

  it("keeps desktop capability flags local while pairing with frozen wire capabilities", async () => {
    const fakes: FakeWebSocket[] = [];
    const setCapabilities = vi.fn();
    const agent = makeAgent(fakes, {
      capabilities: {
        allow_exec: true,
        allow_file_write: true,
        allow_web_fetch: true,
        allow_browser: true,
        allowScreen: true,
        allowInput: false,
      },
      mcpManager: {
        callTool: async (tool: string, args: Record<string, unknown>) => ({ tool, args }),
        setCapabilities,
      },
    });
    const cycle = agent.start();
    await vi.waitFor(() => expect(fakes.length).toBe(1));
    const fake = fakes[0]!;
    await vi.waitFor(() => expect(fake.frames().length).toBeGreaterThanOrEqual(1));
    const pairFrame = fake.frames()[0]!;
    // Frozen v4 PairRequest.capabilities is closed: only the four wire flags.
    expect(pairFrame.capabilities).toEqual({
      allow_exec: true,
      allow_file_write: true,
      allow_web_fetch: true,
      allow_browser: true,
    });
    expect(pairFrame.capabilities).not.toHaveProperty("allowScreen");
    expect(pairFrame.capabilities).not.toHaveProperty("allow_screen");
    expect(pairFrame.capabilities).not.toHaveProperty("allowInput");
    expect(pairFrame.capabilities).not.toHaveProperty("allow_input");

    fake.receive(PAIRED_FRAME);
    await vi.waitFor(() => expect(agent.status).toBe("online"));
    expect(agent.capabilities).toMatchObject({
      allow_exec: true,
      allowScreen: true,
      allowInput: false,
    });
    expect(setCapabilities).toHaveBeenLastCalledWith(
      expect.objectContaining({
        allow_exec: true,
        allowScreen: true,
        allowInput: false,
      }),
    );

    agent.stop();
    await cycle;
  });

  it("accepts top-level allowScreen/allowInput options for local desktop gating", async () => {
    const fakes: FakeWebSocket[] = [];
    const setCapabilities = vi.fn();
    const agent = makeAgent(fakes, {
      allowScreen: true,
      allowInput: true,
      mcpManager: {
        callTool: async (tool: string, args: Record<string, unknown>) => ({ tool, args }),
        setCapabilities,
      },
    });
    const cycle = agent.start();
    await vi.waitFor(() => expect(fakes.length).toBe(1));
    fakes[0]!.receive(PAIRED_FRAME);
    await vi.waitFor(() => expect(agent.status).toBe("online"));
    expect(agent.capabilities).toMatchObject({ allowScreen: true, allowInput: true });
    expect(setCapabilities).toHaveBeenLastCalledWith(
      expect.objectContaining({ allowScreen: true, allowInput: true }),
    );
    agent.stop();
    await cycle;
  });

  // -- QA P1-5: persistent device credential lifecycle -------------------------

  it("captures the issued credential and reconnects with it (no drift)", async () => {
    const fakes: FakeWebSocket[] = [];
    let refreshCalls = 0;
    const agent = makeAgent(fakes, {
      fetchFreshPairingCode: async () => {
        refreshCalls += 1;
        return "CODE0002";
      },
    });
    const cycle = agent.start();
    await vi.waitFor(() => expect(fakes.length).toBe(1));
    fakes[0]!.receive({ ...PAIRED_FRAME, device_credential: "ovo_dev_issued_token" });
    await vi.waitFor(() => expect(agent.status).toBe("online"));
    expect(agent.deviceCredential).toBe("ovo_dev_issued_token");

    // Drop -> the reconnect MUST use the credential, never a REST code
    // refresh (which used to mint a duplicate device in Personal Space).
    fakes[0]!.close();
    await vi.waitFor(() => expect(fakes.length).toBeGreaterThanOrEqual(2));
    const second = fakes[1]!;
    expect(second.url).toContain("token=ovo_dev_issued_token");
    await vi.waitFor(() => expect(second.frames().length).toBeGreaterThanOrEqual(1));
    expect(second.frames()[0]!.device_id).toBe(PAIRED_FRAME.device_id);
    expect(refreshCalls).toBe(0);

    // The same device record resumes online.
    second.receive(PAIRED_FRAME);
    await vi.waitFor(() => expect(agent.status).toBe("online"));
    expect(agent.deviceId).toBe(PAIRED_FRAME.device_id);
    expect(agent.teamId).toBe(PAIRED_FRAME.team_id);

    agent.stop();
    await cycle;
  });

  it("restores the saved credential + device identity across restarts", async () => {
    const fakes: FakeWebSocket[] = [];
    const agent = makeAgent(fakes, {
      deviceCredential: "ovo_dev_saved",
      deviceId: "11111111-2222-3333-4444-555555555555",
      teamId: "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    });
    expect(agent.deviceId).toBe("11111111-2222-3333-4444-555555555555");
    expect(agent.teamId).toBe("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee");
    expect(agent.deviceCredential).toBe("ovo_dev_saved");

    const cycle = agent.start();
    await vi.waitFor(() => expect(fakes.length).toBe(1));
    expect(fakes[0]!.url).toContain("token=ovo_dev_saved");
    await vi.waitFor(() => expect(fakes[0]!.frames().length).toBeGreaterThanOrEqual(1));
    // The pair frame declares the saved device so the server rebinds it.
    expect(fakes[0]!.frames()[0]!.device_id).toBe("11111111-2222-3333-4444-555555555555");

    agent.stop();
    await cycle;
  });

  it("pairs with the code alone when no token is configured", async () => {
    const fakes: FakeWebSocket[] = [];
    const agent = makeAgent(fakes, { token: "" });
    const cycle = agent.start();
    await vi.waitFor(() => expect(fakes.length).toBe(1));
    // No token -> no token query parameter: pure code-only pairing.
    expect(fakes[0]!.url).not.toContain("token=");
    await vi.waitFor(() => expect(fakes[0]!.frames().length).toBeGreaterThanOrEqual(1));
    expect(fakes[0]!.frames()[0]!.type).toBe("pair");
    expect(fakes[0]!.frames()[0]!.pairing_code).toBe("CODE0001");
    // First pairing does NOT declare a device_id (nothing saved yet).
    expect(fakes[0]!.frames()[0]!.device_id).toBeUndefined();

    fakes[0]!.receive({ ...PAIRED_FRAME, device_credential: "ovo_dev_new" });
    await vi.waitFor(() => expect(agent.status).toBe("online"));
    expect(agent.deviceCredential).toBe("ovo_dev_new");

    agent.stop();
    await cycle;
  });

  it("gates exec.run on confirmExecLocally when provided", async () => {
    const fakes: FakeWebSocket[] = [];
    let allow = false;
    const seen: Array<{ toolName: string; arguments: Record<string, unknown> }> = [];
    const agent = makeAgent(fakes, {
      confirmExecLocally: async (req: { toolName: string; arguments: Record<string, unknown> }) => {
        seen.push(req);
        return { approved: allow, reason: allow ? undefined : "user_denied" };
      },
    });
    const cycle = agent.start();
    await vi.waitFor(() => expect(fakes.length).toBe(1));
    const fake = fakes[0]!;
    fake.receive(PAIRED_FRAME);
    await vi.waitFor(() => expect(agent.status).toBe("online"));

    fake.receive({
      type: "rpc.request",
      request_id: "exec-deny",
      op: "exec.run",
      payload: { command: "echo denied" },
    });
    await vi.waitFor(() => expect(fake.responses().length).toBe(1));
    expect(fake.responses()[0]!.ok).toBe(false);
    expect((fake.responses()[0]!.error as { code: string }).code).toBe("confirmation_denied");
    expect(seen[0]?.toolName).toBe("device_exec");
    expect(seen[0]?.arguments).toMatchObject({ command: "echo denied" });

    allow = true;
    fake.receive({
      type: "rpc.request",
      request_id: "exec-ok",
      op: "exec.run",
      payload: { command: "echo approved" },
    });
    await vi.waitFor(() => expect(fake.responses().length).toBe(2));
    expect(fake.responses()[1]!.ok).toBe(true);
    expect(String((fake.responses()[1]!.result as { output?: string } | null)?.output ?? "")).toContain(
      "approved",
    );

    agent.stop();
    await cycle;
  });
});

// vitest globals are imported explicitly for strict TS.
import { vi } from "vitest";