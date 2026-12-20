/**
 * End-to-end headless E2E (Phase 3 P3-PR4 DoD): the headless CLI engine
 * pairs against a REAL running ovo-server, and multi-device `target_device`
 * routing hits the headless Linux client precisely (name -> device id ->
 * NATS Device RPC -> shell/file execution on the headless host).
 *
 * Runs when OVO_E2E_SERVER_URL points at a live server; skipped in CI.
 */

import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { DeviceAgent } from "@ovo/device-agent";
import { describe, expect, it } from "vitest";

import { pairCommand, type CommandDeps } from "../src/commands";
import { ConfigStore } from "../src/config";

const SERVER_URL = process.env.OVO_E2E_SERVER_URL ?? "";
const describeE2e = SERVER_URL ? describe : describe.skip;

interface DeviceRow {
  id: string;
  name: string;
  online: boolean;
  platform: string;
  allow_browser: boolean;
  allow_exec: boolean;
}

async function apiFetch(
  token: string | null,
  method: string,
  urlPath: string,
  body?: Record<string, unknown>,
): Promise<Response> {
  const headers: Record<string, string> = {};
  if (token) headers.Authorization = `Bearer ${token}`;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  return fetch(`${SERVER_URL}/api/v2${urlPath}`, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

async function listDevices(token: string, teamId: string): Promise<DeviceRow[]> {
  const response = await apiFetch(token, "GET", `/teams/${teamId}/devices`);
  return (await response.json()) as DeviceRow[];
}

describeE2e("headless CLI <-> real ovo-server (multi-device target_device routing)", () => {
  it(
    "pairs headless devices; precise name-targeted exec/file hits each one",
    async () => {
      // 1) Register + personal space + four fresh pairing codes
      //    (two CLI pair verifications + two long-running engines).
      const email = `headless-e2e-${Date.now()}@ovo-e2e.dev`;
      const register = await apiFetch(null, "POST", "/auth/register", {
        email,
        password: "HeadlessE2e123!",
        display_name: "Headless E2E Tester",
      });
      expect(register.status).toBe(201);
      const auth = (await register.json()) as { access_token: string };
      const token = auth.access_token;

      const space = await apiFetch(token, "GET", "/teams/me/space");
      const team = (await space.json()) as { id: string };

      const codes: string[] = [];
      for (let index = 0; index < 4; index += 1) {
        const codeResponse = await apiFetch(token, "POST", `/teams/${team.id}/devices/pairing-codes`, {});
        expect(codeResponse.status).toBe(201);
        codes.push(String(((await codeResponse.json()) as { code: string }).code));
      }

      // 2) Two root directories with distinct markers.
      const rootA = await mkdtemp(join(tmpdir(), "ovo-headless-a-"));
      const rootB = await mkdtemp(join(tmpdir(), "ovo-headless-b-"));
      await writeFile(join(rootA, "marker.txt"), "headless-a-marker\n", "utf-8");
      await writeFile(join(rootB, "marker.txt"), "headless-b-marker\n", "utf-8");

      const makeDeps = (configPath: string): CommandDeps => ({
        config: new ConfigStore(configPath),
        agentFactory: (options, onStatus) =>
          new DeviceAgent({ ...options, onStatusChange: onStatus }),
      });

      // 3) Pair TWO headless devices through the CLI command layer.
      const depsA = makeDeps(join(rootA, "config-a.json"));
      const depsB = makeDeps(join(rootB, "config-b.json"));

      const pairA = await pairCommand(
        depsA,
        {
          server: SERVER_URL,
          code: codes[0]!,
          name: "headless-box-a",
          token,
          platform: "linux-headless",
          fileRoot: rootA,
        },
        20_000,
      );
      const pairB = await pairCommand(
        depsB,
        {
          server: SERVER_URL,
          code: codes[1]!,
          name: "headless-box-b",
          token,
          platform: "linux-headless",
          fileRoot: rootB,
        },
        20_000,
      );
      expect(pairA.ok).toBe(true);
      expect(pairB.ok).toBe(true);
      expect(pairA.deviceId).toBeTruthy();
      expect(pairB.deviceId).toBeTruthy();

      // 4) Long-running engines (what `ovo-agent start` / systemd runs) keep
      //    the devices online for the routing test.
      const headlessCapabilities = {
        allow_exec: true,
        allow_file_write: true,
        allow_web_fetch: true,
        allow_browser: false,
      };
      const runnerA = new DeviceAgent({
        serverUrl: SERVER_URL,
        token,
        pairingCode: codes[2]!,
        deviceName: "headless-runner-a",
        platform: "linux-headless",
        fileRoot: rootA,
        capabilities: headlessCapabilities,
        heartbeatIntervalMs: 5000,
      });
      const runnerB = new DeviceAgent({
        serverUrl: SERVER_URL,
        token,
        pairingCode: codes[3]!,
        deviceName: "headless-runner-b",
        platform: "linux-headless",
        fileRoot: rootB,
        capabilities: headlessCapabilities,
        heartbeatIntervalMs: 5000,
      });
      const cycles = [runnerA.start(), runnerB.start()];

      try {
        // 5) The server roster lists the runners online with the explicit
        //    headless hello declaration (browser capability off).
        let devices: DeviceRow[] = [];
        const deadline = Date.now() + 20_000;
        while (Date.now() < deadline) {
          devices = await listDevices(token, team.id);
          const runnersOnline =
            devices.filter((device) => device.name.startsWith("headless-runner-")).filter((device) => device.online).length;
          if (runnersOnline === 2) break;
          await new Promise((resolve) => setTimeout(resolve, 250));
        }

        const byName = new Map(devices.map((device) => [device.name, device]));
        expect(byName.get("headless-runner-a")?.online).toBe(true);
        expect(byName.get("headless-runner-b")?.online).toBe(true);

        // device.hello: browser: false on the headless clients.
        expect(byName.get("headless-runner-a")?.allow_browser).toBe(false);
        expect(byName.get("headless-runner-b")?.allow_browser).toBe(false);
        expect(byName.get("headless-runner-a")?.allow_exec).toBe(true);

        // The CLI pair-verification devices were registered too (they went
        // offline when the verification engine stopped — honest semantics).
        expect(byName.has("headless-box-a")).toBe(true);
        expect(byName.has("headless-box-b")).toBe(true);

        // 6) MULTI-DEVICE target_device routing: resolve the name exactly the
        //    way the harness does (case-insensitive name -> device id), then
        //    drive each headless host through the server's NATS RPC bridge.
        const resolveByName = (name: string) =>
          devices.find((device) => device.name.toLowerCase() === name.toLowerCase()) ?? null;

        const hitA = resolveByName("HEADLESS-RUNNER-A");
        const hitB = resolveByName("headless-runner-b");
        expect(hitA?.id).toBe(runnerA.deviceId);
        expect(hitB?.id).toBe(runnerB.deviceId);

        const execA = await apiFetch(
          token,
          "POST",
          `/teams/${team.id}/devices/${hitA?.id}/exec`,
          { command: "cat marker.txt" },
        );
        expect(execA.status).toBe(200);
        const execABody = (await execA.json()) as { output: string; exit_code: number };
        expect(execABody.output).toContain("headless-a-marker");
        expect(execABody.exit_code).toBe(0);

        const execB = await apiFetch(
          token,
          "POST",
          `/teams/${team.id}/devices/${hitB?.id}/exec`,
          { command: "cat marker.txt" },
        );
        const execBBody = (await execB.json()) as { output: string };
        expect(execBBody.output).toContain("headless-b-marker");

        // File listing through the same bridge (empty path -> root).
        const filesA = await apiFetch(
          token,
          "GET",
          `/teams/${team.id}/devices/${hitA?.id}/files?path=`,
        );
        const filesABody = (await filesA.json()) as { entries: Array<{ path: string }> };
        expect(filesABody.entries.map((entry) => entry.path)).toContain("marker.txt");

        // 7) Disconnect -> the server sees the offline transition.
        runnerA.stop();
        const dropDeadline = Date.now() + 15_000;
        let dropObserved = false;
        while (Date.now() < dropDeadline) {
          devices = await listDevices(token, team.id);
          const row = devices.find((device) => device.name === "headless-runner-a");
          if (row && !row.online) {
            dropObserved = true;
            break;
          }
          await new Promise((resolve) => setTimeout(resolve, 250));
        }
        expect(dropObserved).toBe(true);
      } finally {
        runnerA.stop();
        runnerB.stop();
        await Promise.all(cycles.map((cycle) => cycle.catch(() => undefined)));
        await rm(rootA, { recursive: true, force: true });
        await rm(rootB, { recursive: true, force: true });
      }
    },
    90_000,
  );
});