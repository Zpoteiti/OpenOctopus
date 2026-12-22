/**
 * Desktop auto-pair hook: single-flight under StrictMode, skip when already
 * online, and never auto-retry over a server identity mismatch.
 */

import { StrictMode } from "react";
import { act, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  useDesktopAutoPair,
  isSecurityServerError,
  shouldSkipAutoPair,
} from "../lib/desktopAutoPair";
import type { DesktopApi, DeviceServerInfoOut } from "../lib/desktop";
import {
  installFetchMock,
  jsonResponse,
  TEAM_PERSONAL,
  TEST_USER,
} from "./helpers";

function makeServerInfo(overrides: Partial<DeviceServerInfoOut> = {}): DeviceServerInfoOut {
  return {
    serverUrl: "https://server.example",
    defaultServerUrl: "https://openoctopus.yzzyc.workers.dev",
    lockedServerUrl: null,
    pinnedFingerprint: null,
    status: "idle",
    paired: false,
    deviceName: null,
    deviceId: null,
    lastError: null,
    ...overrides,
  };
}

function makeDesktopApi(overrides: Partial<DesktopApi> = {}): DesktopApi {
  return {
    deviceGetServerInfo: vi.fn(async () => makeServerInfo()),
    deviceAutoPair: vi.fn(async () => null),
    onDeviceStatus: vi.fn(() => () => undefined),
    ...overrides,
  } as unknown as DesktopApi;
}

function AutoPairProbe({ user = TEST_USER }: { user?: typeof TEST_USER | null }) {
  useDesktopAutoPair(user);
  return null;
}

beforeEach(() => {
  localStorage.clear();
  localStorage.setItem("ovo-token", "tok-auto-pair");
  delete window.ovoDesktop;
});

afterEach(() => {
  delete window.ovoDesktop;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("desktop auto-pair", () => {
  it("pairs once in a single flight even under StrictMode", async () => {
    const api = makeDesktopApi({
      deviceAutoPair: vi.fn(async () => ({
        status: "pairing",
        deviceName: "desktop",
        deviceId: null,
        teamId: null,
        serverUrl: "https://server.example",
        paired: false,
      })),
    });
    window.ovoDesktop = api;
    let pairingCalls = 0;
    const fetchMock = installFetchMock((url, init) => {
      if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
      if (
        url.endsWith(`/teams/${TEAM_PERSONAL.id}/devices/pairing-codes`) &&
        init?.method === "POST"
      ) {
        pairingCalls += 1;
        return jsonResponse({
          code: "PAIR-123",
          expires_at: "2026-12-22T00:10:00Z",
          ttl_seconds: 600,
        });
      }
      return null;
    });

    render(
      <StrictMode>
        <AutoPairProbe />
      </StrictMode>,
    );

    await waitFor(() => expect(api.deviceAutoPair).toHaveBeenCalledTimes(1));
    expect(pairingCalls).toBe(1);
    expect(fetchMock.callsTo(`/teams/${TEAM_PERSONAL.id}/devices/pairing-codes`)).toHaveLength(1);
    expect(api.deviceAutoPair).toHaveBeenCalledWith({
      serverUrl: "https://server.example",
      token: "tok-auto-pair",
      pairingCode: "PAIR-123",
      deviceName: "",
    });
  });

  it("skips pairing when the device is already online", async () => {
    const api = makeDesktopApi({
      deviceGetServerInfo: vi.fn(async () => makeServerInfo({ status: "online", paired: true })),
    });
    window.ovoDesktop = api;
    const fetchMock = installFetchMock((url) => {
      if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
      return null;
    });

    render(<AutoPairProbe />);
    await waitFor(() => expect(api.deviceGetServerInfo).toHaveBeenCalled());
    await act(async () => {
      await Promise.resolve();
    });

    expect(fetchMock.callsTo("/teams")).toHaveLength(0);
    expect(api.deviceAutoPair).not.toHaveBeenCalled();
  });

  it("skips pairing on server_identity_mismatch security errors", async () => {
    const api = makeDesktopApi({
      deviceGetServerInfo: vi.fn(async () =>
        makeServerInfo({
          status: "error",
          lastError: "server_identity_mismatch: expected fingerprint A, got B",
        }),
      ),
    });
    window.ovoDesktop = api;
    const fetchMock = installFetchMock((url) => {
      if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
      return null;
    });

    render(<AutoPairProbe />);
    await waitFor(() => expect(api.deviceGetServerInfo).toHaveBeenCalled());
    await act(async () => {
      await Promise.resolve();
    });

    expect(fetchMock.callsTo("/teams")).toHaveLength(0);
    expect(api.deviceAutoPair).not.toHaveBeenCalled();
  });

  it("classifies security errors and skip rules", () => {
    expect(isSecurityServerError("server_identity_mismatch: x")).toBe(true);
    expect(isSecurityServerError("insecure_server_url: x")).toBe(true);
    expect(isSecurityServerError("network_error")).toBe(false);
    expect(shouldSkipAutoPair(makeServerInfo({ status: "pairing" }))).toBe(true);
    expect(shouldSkipAutoPair(makeServerInfo({ status: "error", lastError: "insecure_server_url: x" }))).toBe(
      true,
    );
    expect(shouldSkipAutoPair(makeServerInfo({ status: "error", lastError: "transient" }))).toBe(
      false,
    );
  });
});
