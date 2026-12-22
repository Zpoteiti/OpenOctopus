/**
 * LoginPage desktop server switcher: current host, probe, explicit trust
 * confirmation (hostname + Ed25519 fingerprint), and managed/locked servers.
 */

import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { DesktopApi, DeviceServerInfoOut } from "../lib/desktop";
import { LoginPage } from "../pages/LoginPage";
import {
  installFetchMock,
  jsonResponse,
  renderWithProviders,
  TEST_USER,
} from "./helpers";

function makeServerInfo(overrides: Partial<DeviceServerInfoOut> = {}): DeviceServerInfoOut {
  return {
    serverUrl: "https://old.example.com",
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
    deviceProbeServer: vi.fn(async () => ({
      ok: true,
      normalizedUrl: "https://new.example.com",
      host: "new.example.com",
      publicKeyB64: "cHVibGlj",
      fingerprint: "SHA256:abc123def456",
      identitySupported: true,
    })),
    deviceSetServerUrl: vi.fn(async () =>
      makeServerInfo({ serverUrl: "https://new.example.com" }),
    ),
    onDeviceStatus: vi.fn(() => () => undefined),
    ...overrides,
  } as unknown as DesktopApi;
}

function installBaseFetch() {
  let capabilityCalls = 0;
  const mock = installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/auth/oauth/providers")) {
      capabilityCalls += 1;
      return jsonResponse({ providers: ["google"], email_enabled: false });
    }
    return null;
  });
  return { ...mock, capabilityCalls: () => capabilityCalls };
}

beforeEach(() => {
  localStorage.clear();
  localStorage.setItem("ovo-locale", "en");
  delete window.ovoDesktop;
});

afterEach(() => {
  delete window.ovoDesktop;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("LoginPage desktop server switcher", () => {
  it("shows the current host, probes, confirms hostname + fingerprint, then switches", async () => {
    const api = makeDesktopApi();
    window.ovoDesktop = api;
    const fetchMock = installBaseFetch();

    renderWithProviders(<LoginPage />);

    expect((await screen.findByTestId("login-server-host")).textContent).toContain(
      "old.example.com",
    );

    fireEvent.click(screen.getByTestId("login-server-change"));
    fireEvent.change(screen.getByTestId("login-server-input"), {
      target: { value: "https://new.example.com" },
    });
    fireEvent.click(screen.getByTestId("login-server-verify"));

    await waitFor(() =>
      expect(api.deviceProbeServer).toHaveBeenCalledWith({
        serverUrl: "https://new.example.com",
      }),
    );

    const card = await screen.findByTestId("login-server-trust-card");
    expect(card.textContent).toContain("new.example.com");
    expect(screen.getByTestId("login-server-trust-host").textContent).toBe("new.example.com");
    expect(screen.getByTestId("login-server-fingerprint").textContent).toBe(
      "SHA256:abc123def456",
    );

    // No switch happens before explicit trust confirmation.
    expect(api.deviceSetServerUrl).not.toHaveBeenCalled();
    const callsBefore = fetchMock.capabilityCalls();

    fireEvent.click(screen.getByTestId("login-server-trust-switch"));

    await waitFor(() =>
      expect(api.deviceSetServerUrl).toHaveBeenCalledWith({
        serverUrl: "https://new.example.com",
      }),
    );
    await waitFor(() => expect(fetchMock.capabilityCalls()).toBeGreaterThan(callsBefore));
    await waitFor(() =>
      expect(screen.getByTestId("login-server-host").textContent).toContain("new.example.com"),
    );
  });

  it("shows a Managed badge and hides Change server when lockedServerUrl is set", async () => {
    const api = makeDesktopApi({
      deviceGetServerInfo: vi.fn(async () =>
        makeServerInfo({
          serverUrl: "https://managed.example.com",
          lockedServerUrl: "https://managed.example.com",
        }),
      ),
    });
    window.ovoDesktop = api;
    installBaseFetch();

    renderWithProviders(<LoginPage />);

    expect((await screen.findByTestId("login-server-host")).textContent).toContain(
      "managed.example.com",
    );
    expect(screen.getByTestId("login-server-managed")).toBeInTheDocument();
    expect(screen.queryByTestId("login-server-change")).toBeNull();
    expect(api.deviceProbeServer).not.toHaveBeenCalled();
  });
});
