import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { DevicesPage } from "../pages/DevicesPage";
import type { DesktopApi, DesktopControlState } from "../lib/desktop";
import type { Device } from "../lib/types";
import {
  installFetchMock,
  jsonResponse,
  renderWithProviders,
  TEAM_PERSONAL,
  TEST_USER,
} from "./helpers";

function makeDevice(overrides: Partial<Device> = {}): Device {
  return {
    id: "dev-1",
    team_id: TEAM_PERSONAL.id,
    user_id: TEST_USER.id,
    name: "workstation",
    platform: "linux",
    allow_exec: true,
    allow_file_write: false,
    allow_web_fetch: true,
    allow_browser: false,
    allow_screen: false,
    allow_input: false,
    last_seen_at: null,
    online: true,
    ...overrides,
  };
}

function makeControlState(overrides: Partial<DesktopControlState> = {}): DesktopControlState {
  return {
    allowScreen: false,
    allowInput: false,
    gameGuardEnabled: true,
    confirmExecLocally: false,
    confirmExecPolicyLocked: false,
    active: false,
    pausedByHuman: false,
    pausedReason: null,
    lastAction: null,
    platformNote: "Wayland requires portal approval for screen capture.",
    ...overrides,
  };
}

function makeDesktopApi(state: DesktopControlState): DesktopApi & {
  setConfig: ReturnType<typeof vi.fn>;
  stop: ReturnType<typeof vi.fn>;
} {
  const setConfig = vi.fn(async (patch: Partial<DesktopControlState>) => ({
    ...state,
    ...patch,
  }));
  const stop = vi.fn(async () => ({ ...state, active: false, pausedByHuman: false }));
  return {
    getAppInfo: vi.fn(async () => ({ version: "0.1.0", platform: "linux", webDist: "/web" })),
    getDeviceState: vi.fn(async () => ({
      status: "online",
      deviceName: "dev",
      deviceId: "d",
      teamId: "t",
      serverUrl: "http://127.0.0.1:8090",
      paired: true,
    })),
    pairDevice: vi.fn(async () => ({ ok: true })),
    unpairDevice: vi.fn(async () => ({ ok: true })),
    setDeviceServer: vi.fn(async () => ({ ok: true })),
    onDeviceStatus: vi.fn(() => () => undefined),
    desktopControlGetState: vi.fn(async () => state),
    desktopControlSetConfig: setConfig,
    desktopControlStop: stop,
    desktopControlShowOverlay: vi.fn(async () => undefined),
    desktopControlHideOverlay: vi.fn(async () => undefined),
    onDesktopControlStateChanged: vi.fn(() => () => undefined),
    cobrowserState: vi.fn(async () => ({
      visible: false,
      widthPercent: 40,
      takeover: "cooperative" as const,
      tabs: [],
    })),
    cobrowserTakeover: vi.fn(async () => ({
      visible: false,
      widthPercent: 40,
      takeover: "cooperative" as const,
      tabs: [],
    })),
    cobrowserHandBack: vi.fn(async () => ({
      visible: false,
      widthPercent: 40,
      takeover: "cooperative" as const,
      tabs: [],
    })),
    cobrowserSetVisible: vi.fn(async () => ({
      visible: false,
      widthPercent: 40,
      takeover: "cooperative" as const,
      tabs: [],
    })),
    cobrowserSetWidth: vi.fn(async () => ({
      visible: false,
      widthPercent: 40,
      takeover: "cooperative" as const,
      tabs: [],
    })),
    cobrowserSetBounds: vi.fn(async () => ({
      visible: false,
      widthPercent: 40,
      takeover: "cooperative" as const,
      tabs: [],
    })),
    cobrowserNavigate: vi.fn(async () => ({
      visible: false,
      widthPercent: 40,
      takeover: "cooperative" as const,
      tabs: [],
    })),
    cobrowserGoBack: vi.fn(async () => ({
      visible: false,
      widthPercent: 40,
      takeover: "cooperative" as const,
      tabs: [],
    })),
    cobrowserGoForward: vi.fn(async () => ({
      visible: false,
      widthPercent: 40,
      takeover: "cooperative" as const,
      tabs: [],
    })),
    cobrowserReload: vi.fn(async () => ({
      visible: false,
      widthPercent: 40,
      takeover: "cooperative" as const,
      tabs: [],
    })),
    cobrowserTabOpen: vi.fn(async () => ({
      visible: false,
      widthPercent: 40,
      takeover: "cooperative" as const,
      tabs: [],
    })),
    cobrowserTabActivate: vi.fn(async () => ({
      visible: false,
      widthPercent: 40,
      takeover: "cooperative" as const,
      tabs: [],
    })),
    cobrowserTabClose: vi.fn(async () => ({
      visible: false,
      widthPercent: 40,
      takeover: "cooperative" as const,
      tabs: [],
    })),
    cobrowserOpenExternal: vi.fn(async () => ({
      visible: false,
      widthPercent: 40,
      takeover: "cooperative" as const,
      tabs: [],
    })),
    cobrowserSendContext: vi.fn(async () => true),
    onCoBrowserStatus: vi.fn(() => () => undefined),
    onCoBrowserContext: vi.fn(() => () => undefined),
    setConfig,
    stop,
  } as unknown as DesktopApi & {
    setConfig: ReturnType<typeof vi.fn>;
    stop: ReturnType<typeof vi.fn>;
  };
}

describe("DevicesPage native desktop controls", () => {
  beforeEach(() => {
    localStorage.setItem("ovo-locale", "en");
    delete window.ovoDesktop;
  });

  afterEach(() => {
    delete window.ovoDesktop;
    vi.restoreAllMocks();
    localStorage.clear();
  });

  it("allow_screen/allow_input toggles PATCH the device and show an amber warning", async () => {
    let device = makeDevice();
    const patchBodies: Array<Record<string, unknown>> = [];
    installFetchMock((url, init) => {
      const method = init?.method ?? "GET";
      if (url.endsWith("/api/v2/auth/me")) return jsonResponse(TEST_USER);
      if (url.endsWith("/api/v2/teams")) return jsonResponse([TEAM_PERSONAL]);
      if (url.endsWith("/api/v2/me/devices")) return jsonResponse([device]);
      if (url.endsWith(`/api/v2/teams/${TEAM_PERSONAL.id}/devices`)) return jsonResponse([device]);
      if (url.endsWith(`/api/v2/teams/${TEAM_PERSONAL.id}/devices/pairing-codes`)) {
        return jsonResponse({ code: "PAIR12", expires_at: "2099-01-01T00:00:00Z" });
      }
      if (
        url.endsWith(`/api/v2/teams/${TEAM_PERSONAL.id}/devices/${device.id}`) &&
        method === "PATCH"
      ) {
        const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        patchBodies.push(body);
        device = { ...device, ...body } as Device;
        return jsonResponse(device);
      }
      return jsonResponse({});
    });

    renderWithProviders(<DevicesPage />);

    const screenToggle = (await screen.findByTestId(
      `capability-${device.id}-allow_screen`,
    )) as HTMLInputElement;
    expect(screenToggle.checked).toBe(false);
    expect(screen.queryByTestId(`device-native-warning-${device.id}`)).not.toBeInTheDocument();

    fireEvent.click(screenToggle);
    await waitFor(() =>
      expect(patchBodies.some((body) => body.allow_screen === true)).toBe(true),
    );
    await waitFor(() =>
      expect(screen.getByTestId(`device-native-warning-${device.id}`)).toBeInTheDocument(),
    );

    const inputToggle = screen.getByTestId(
      `capability-${device.id}-allow_input`,
    ) as HTMLInputElement;
    fireEvent.click(inputToggle);
    await waitFor(() =>
      expect(patchBodies.some((body) => body.allow_input === true)).toBe(true),
    );
    expect(screen.getByTestId(`capability-${device.id}-allow_input`)).toBeChecked();
  });

  it("renders the Electron safety card with Game Guard ON, locked confirmation disabled, and Emergency Stop", async () => {
    const state = makeControlState({
      confirmExecPolicyLocked: true,
      active: true,
      lastAction: "move_mouse",
    });
    const api = makeDesktopApi(state);
    window.ovoDesktop = api;

    installFetchMock((url) => {
      if (url.endsWith("/api/v2/auth/me")) return jsonResponse(TEST_USER);
      if (url.endsWith("/api/v2/teams")) return jsonResponse([TEAM_PERSONAL]);
      if (url.endsWith("/api/v2/me/devices")) return jsonResponse([makeDevice()]);
      if (url.endsWith(`/api/v2/teams/${TEAM_PERSONAL.id}/devices`)) {
        return jsonResponse([makeDevice()]);
      }
      if (url.endsWith(`/api/v2/teams/${TEAM_PERSONAL.id}/devices/pairing-codes`)) {
        return jsonResponse({ code: "PAIR12", expires_at: "2099-01-01T00:00:00Z" });
      }
      return jsonResponse({});
    });

    renderWithProviders(<DevicesPage />);

    expect(await screen.findByTestId("desktop-control-card")).toBeInTheDocument();
    await waitFor(() => expect(api.desktopControlGetState).toHaveBeenCalled());

    // Game / Anti-Cheat Guard defaults ON and shows its badge.
    expect(screen.getByTestId("desktop-game-guard-toggle")).toBeChecked();
    expect(screen.getByTestId("desktop-game-guard-badge").textContent).toContain("ON");

    // Locked local confirmation is disabled with the policy note.
    expect(screen.getByTestId("desktop-confirm-exec-toggle")).toBeDisabled();
    expect(screen.getByTestId("desktop-confirm-hint").textContent).toContain("locked");

    // Platform caveat note is rendered.
    expect(screen.getByTestId("desktop-platform-note").textContent).toContain("Wayland");

    // Emergency Stop stops active native control.
    fireEvent.click(screen.getByTestId("desktop-emergency-stop"));
    await waitFor(() => expect(api.desktopControlStop).toHaveBeenCalledTimes(1));

    // Toggling Game Guard sends the config patch.
    fireEvent.click(screen.getByTestId("desktop-game-guard-toggle"));
    await waitFor(() =>
      expect(api.desktopControlSetConfig).toHaveBeenCalledWith({ gameGuardEnabled: false }),
    );
  });
});
