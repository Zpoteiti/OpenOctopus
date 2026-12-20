/**
 * End-to-end integration (Phase 3 P3-PR2 DoD): the shared Device engine
 * connects over WSS to a REAL running ovo-server; the server reaches it through
 * NATS Device RPC (file listing + command execution), and the local Device MCP
 * manager exposes the identical capability surface.
 *
 * Runs when OVO_E2E_SERVER_URL points at a live server (e.g.
 * http://127.0.0.1:8090); skipped in CI without it.
 */

import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";

import {
  CommandExecutor,
  DeviceAgent,
  DeviceMcpManager,
  FileExecutor,
} from "@ovo/device-agent";

import { describe, expect, it } from "vitest";

const SERVER_URL = process.env.OVO_E2E_SERVER_URL ?? "";
const describeE2e = SERVER_URL ? describe : describe.skip;

async function apiFetch(
  serverUrl: string,
  token: string | null,
  method: string,
  urlPath: string,
  body?: Record<string, unknown>,
): Promise<Response> {
  const headers: Record<string, string> = {};
  if (token) headers.Authorization = `Bearer ${token}`;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  return fetch(`${serverUrl}/api/v2${urlPath}`, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

describeE2e("device engine <-> real ovo-server (WSS + NATS RPC)", () => {
  it("pairs, answers file/exec RPCs from the server, and serves the MCP surface", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "ovo-e2e-device-"));
    await writeFile(path.join(root, "e2e-marker.txt"), "e2e-device-marker\n", "utf-8");

    // 1) Register + personal space + one-time pairing code (REST).
    const email = `e2e-${Date.now()}@ovo-e2e.dev`;
    const register = await apiFetch(SERVER_URL, null, "POST", "/auth/register", {
      email,
      password: "E2ePass123!",
      display_name: "E2E Device Tester",
    });
    expect(register.status).toBe(201);
    const auth = (await register.json()) as { access_token: string };
    const token = auth.access_token;

    const space = await apiFetch(SERVER_URL, token, "GET", "/teams/me/space");
    expect(space.status).toBe(200);
    const team = (await space.json()) as { id: string };

    const codeResponse = await apiFetch(
      SERVER_URL,
      token,
      "POST",
      `/teams/${team.id}/devices/pairing-codes`,
      {},
    );
    expect(codeResponse.status).toBe(201);
    const pairing = (await codeResponse.json()) as { code: string };

    // 2) The shared engine pairs over WSS (real `ws`, real server).
    const agent = new DeviceAgent({
      serverUrl: SERVER_URL,
      token,
      pairingCode: pairing.code,
      deviceName: "e2e-headless-device",
      platform: "linux-e2e",
      fileRoot: root,
      capabilities: {
        allow_exec: true,
        allow_file_write: true,
        allow_web_fetch: true,
        allow_browser: false,
      },
      heartbeatIntervalMs: 5000,
    });

    const cycle = agent.start();
    try {
      // Wait until the server sees the device online.
      let deviceRow: { id: string; online: boolean; name: string } | null = null;
      const deadline = Date.now() + 20_000;
      while (Date.now() < deadline) {
        const list = await apiFetch(SERVER_URL, token, "GET", `/teams/${team.id}/devices`);
        const devices = (await list.json()) as Array<{
          id: string;
          online: boolean;
          name: string;
        }>;
        deviceRow = devices.find((device) => device.name === "e2e-headless-device") ?? null;
        if (deviceRow?.online) break;
        await new Promise((resolve) => setTimeout(resolve, 250));
      }
      expect(deviceRow).not.toBeNull();
      expect(deviceRow?.online).toBe(true);
      expect(agent.status).toBe("online");

      // 3) Server -> NATS RPC -> device: file listing (empty path = root).
      const files = await apiFetch(
        SERVER_URL,
        token,
        "GET",
        `/teams/${team.id}/devices/${deviceRow?.id}/files?path=`,
      );
      expect(files.status).toBe(200);
      const fileBody = (await files.json()) as { entries: Array<{ path: string }> };
      expect(fileBody.entries.map((entry) => entry.path)).toContain("e2e-marker.txt");

      // 4) Server -> NATS RPC -> device: command execution.
      const exec = await apiFetch(
        SERVER_URL,
        token,
        "POST",
        `/teams/${team.id}/devices/${deviceRow?.id}/exec`,
        { command: "cat e2e-marker.txt" },
      );
      expect(exec.status).toBe(200);
      const execBody = (await exec.json()) as { output: string; exit_code: number };
      expect(execBody.output).toContain("e2e-device-marker");
      expect(execBody.exit_code).toBe(0);

      // 5) The local Device MCP manager exposes the identical surface.
      const manager = new DeviceMcpManager({
        fileExecutor: new FileExecutor(root),
        commandExecutor: new CommandExecutor(root),
      });
      const client = await manager.connectClient();
      const mcpList = await client.callTool({ name: "device_file_list", arguments: {} });
      const mcpPayload = JSON.parse(
        (mcpList as { content: Array<{ text?: string }> }).content[0]?.text ?? "{}",
      ) as { entries: Array<{ path: string }> };
      expect(mcpPayload.entries.map((entry) => entry.path)).toContain("e2e-marker.txt");

      const mcpExec = await client.callTool({
        name: "device_exec",
        arguments: { command: "echo mcp-e2e-ok" },
      });
      const mcpExecPayload = JSON.parse(
        (mcpExec as { content: Array<{ text?: string }> }).content[0]?.text ?? "{}",
      ) as { output: string };
      expect(mcpExecPayload.output).toContain("mcp-e2e-ok");
    } finally {
      agent.stop();
      await cycle.catch(() => undefined);
      await rm(root, { recursive: true, force: true });
    }
  }, 45_000);
});