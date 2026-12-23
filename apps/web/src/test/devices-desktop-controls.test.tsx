import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { DevicesPage } from "../pages/DevicesPage";
import type { DesktopApi, DesktopControlState } from "../lib/desktop";
import type { Device, ModelConnection } from "../lib/types";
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

function makeModelConnection(overrides: Partial<ModelConnection> = {}): ModelConnection {
  return {
    id: "c-default",
    owner_type: "user",
    owner_id: TEST_USER.id,
    name: "DefaultConn",
    provider: "openai",
    api_key_set: true,
    api_key_masked: "sk-****",
    base_url: null,
    default_model: "gpt-4o",
    default_variant: null,
    allowed_models: null,
    is_default: true,
    enabled: true,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    owner_name: "Test User",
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

  it("shows missing Realtime Voice / STT / Fast Decision readiness links when only chat exists", async () => {
    let device = makeDevice();
    installFetchMock((url, init) => {
      const method = init?.method ?? "GET";
      if (url.endsWith("/api/v2/auth/me")) return jsonResponse(TEST_USER);
      if (url.endsWith("/api/v2/teams")) return jsonResponse([TEAM_PERSONAL]);
      if (url.endsWith("/api/v2/me/devices")) return jsonResponse([device]);
      if (url.endsWith(`/api/v2/teams/${TEAM_PERSONAL.id}/devices`)) return jsonResponse([device]);
      if (url.endsWith(`/api/v2/teams/${TEAM_PERSONAL.id}/devices/pairing-codes`)) {
        return jsonResponse({ code: "PAIR12", expires_at: "2099-01-01T00:00:00Z" });
      }
      if (url.endsWith("/api/v2/models/available")) {
        return jsonResponse({ org: [], personal: [makeModelConnection()] });
      }
      if (
        url.endsWith(`/api/v2/teams/${TEAM_PERSONAL.id}/devices/${device.id}`) &&
        method === "PATCH"
      ) {
        const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        device = { ...device, ...body } as Device;
        return jsonResponse(device);
      }
      return jsonResponse({});
    });

    renderWithProviders(<DevicesPage />);

    const strip = await screen.findByTestId("devices-model-readiness");
    const desktop = within(strip).getByTestId("readiness-desktop");
    expect(desktop.textContent).toContain("Uses Chat LLM · Add Fast Decision →");
    expect(within(desktop).getByTestId("readiness-desktop-link")).toHaveAttribute(
      "href",
      "#/settings?modelCategory=fast_decision",
    );
    const realtime = within(strip).getByTestId("readiness-realtime");
    expect(realtime.textContent).toContain("Needs Realtime Voice model · Configure →");
    expect(within(realtime).getByTestId("readiness-realtime-link")).toHaveAttribute(
      "href",
      "#/settings?modelCategory=voice_realtime",
    );
    const stt = within(strip).getByTestId("readiness-stt");
    expect(stt.textContent).toContain("Needs STT model · Configure →");
    expect(within(stt).getByTestId("readiness-stt-link")).toHaveAttribute(
      "href",
      "#/settings?modelCategory=stt",
    );

    // Chat exists, so desktop toggles stay enabled.
    const screenToggle = (await screen.findByTestId(
      `capability-${device.id}-allow_screen`,
    )) as HTMLInputElement;
    expect(screenToggle).not.toBeDisabled();
    expect(screen.getByTestId(`capability-${device.id}-allow_input`)).not.toBeDisabled();

    // Toggling screen on reveals the optional Fast Decision tip below the warning.
    fireEvent.click(screenToggle);
    const tip = await screen.findByTestId(`device-fast-decision-tip-${device.id}`);
    expect(tip.textContent).toContain("Using your Chat LLM for desktop steps");
    expect(within(tip).getByRole("link")).toHaveAttribute(
      "href",
      "#/settings?modelCategory=fast_decision",
    );
    expect(screen.getByTestId(`device-native-warning-${device.id}`)).toBeInTheDocument();
  });

  it("disables desktop toggles with a calm hint when no Chat or Fast Decision model exists", async () => {
    const device = makeDevice();
    installFetchMock((url) => {
      if (url.endsWith("/api/v2/auth/me")) return jsonResponse(TEST_USER);
      if (url.endsWith("/api/v2/teams")) return jsonResponse([TEAM_PERSONAL]);
      if (url.endsWith("/api/v2/me/devices")) return jsonResponse([device]);
      if (url.endsWith(`/api/v2/teams/${TEAM_PERSONAL.id}/devices`)) return jsonResponse([device]);
      if (url.endsWith(`/api/v2/teams/${TEAM_PERSONAL.id}/devices/pairing-codes`)) {
        return jsonResponse({ code: "PAIR12", expires_at: "2099-01-01T00:00:00Z" });
      }
      if (url.endsWith("/api/v2/models/available")) {
        return jsonResponse({
          org: [],
          personal: [
            makeModelConnection({
              id: "c-stt",
              name: "SttOnly",
              model_capabilities: ["stt"],
            }),
          ],
        });
      }
      return jsonResponse({});
    });

    renderWithProviders(<DevicesPage />);

    const strip = await screen.findByTestId("devices-model-readiness");
    const desktop = within(strip).getByTestId("readiness-desktop");
    expect(desktop.textContent).toContain("Needs model · Configure →");
    expect(within(desktop).getByTestId("readiness-desktop-link")).toHaveAttribute(
      "href",
      "#/settings?modelCategory=fast_decision",
    );

    const screenToggle = (await screen.findByTestId(
      `capability-${device.id}-allow_screen`,
    )) as HTMLInputElement;
    const inputToggle = screen.getByTestId(`capability-${device.id}-allow_input`);
    expect(screenToggle).toBeDisabled();
    expect(inputToggle).toBeDisabled();
    expect(screenToggle.title).toContain("Desktop control requires an LLM or Fast Decision model.");

    const hint = screen.getByTestId(`device-desktop-model-hint-${device.id}`);
    expect(hint.textContent).toContain("Desktop control requires an LLM or Fast Decision model.");
    expect(within(hint).getByRole("link")).toHaveAttribute(
      "href",
      "#/settings?modelCategory=fast_decision",
    );
  });

  it("shows Ready for all three readiness items when models are configured", async () => {
    const device = makeDevice();
    installFetchMock((url) => {
      if (url.endsWith("/api/v2/auth/me")) return jsonResponse(TEST_USER);
      if (url.endsWith("/api/v2/teams")) return jsonResponse([TEAM_PERSONAL]);
      if (url.endsWith("/api/v2/me/devices")) return jsonResponse([device]);
      if (url.endsWith(`/api/v2/teams/${TEAM_PERSONAL.id}/devices`)) return jsonResponse([device]);
      if (url.endsWith(`/api/v2/teams/${TEAM_PERSONAL.id}/devices/pairing-codes`)) {
        return jsonResponse({ code: "PAIR12", expires_at: "2099-01-01T00:00:00Z" });
      }
      if (url.endsWith("/api/v2/models/available")) {
        return jsonResponse({
          org: [],
          personal: [
            makeModelConnection({
              id: "c-fast",
              name: "Fast",
              model_capabilities: ["fast_decision"],
            }),
            makeModelConnection({
              id: "c-rt",
              name: "Realtime",
              model_capabilities: ["voice_realtime"],
            }),
            makeModelConnection({ id: "c-stt", name: "Stt", model_capabilities: ["stt"] }),
          ],
        });
      }
      return jsonResponse({});
    });

    renderWithProviders(<DevicesPage />);

    const strip = await screen.findByTestId("devices-model-readiness");
    for (const id of ["readiness-desktop", "readiness-realtime", "readiness-stt"]) {
      expect(within(strip).getByTestId(id).textContent).toContain("Ready");
    }
  });
});
