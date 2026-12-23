import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { SettingsPage } from "../pages/SettingsPage";
import { useAuth } from "../state/auth";
import {
  installFetchMock,
  jsonResponse,
  renderWithProviders,
  TEAM_PERSONAL,
  TEST_USER,
} from "./helpers";

function spyBrowserTimezone(timeZone: string) {
  return vi
    .spyOn(Intl.DateTimeFormat.prototype, "resolvedOptions")
    .mockReturnValue({ timeZone } as Intl.ResolvedDateTimeFormatOptions);
}

function installSettingsMocks(initialUser: Record<string, unknown>, onPatch?: (body: unknown) => void) {
  return installFetchMock((url, init) => {
    const method = init?.method ?? "GET";
    if (url.endsWith("/auth/me") && method === "PATCH") {
      const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      onPatch?.(body);
      return jsonResponse({ ...initialUser, timezone: body.timezone ?? null });
    }
    if (url.endsWith("/auth/me")) return jsonResponse(initialUser);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/channels/connections`)) {
      return jsonResponse([]);
    }
    if (url.endsWith("/me/model-connections")) return jsonResponse([]);
    if (url.endsWith("/models/catalog")) return jsonResponse({ providers: [] });
    if (url.endsWith("/tokens")) return jsonResponse([]);
    return null;
  });
}

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  vi.restoreAllMocks();
});

it("changing the timezone dropdown PATCHes /api/v2/auth/me with the chosen timezone", async () => {
  const patches: unknown[] = [];
  installSettingsMocks({ ...TEST_USER, timezone: "UTC" }, (body) => patches.push(body));

  renderWithProviders(<SettingsPage />);
  await waitFor(() => expect(screen.getByTestId("pref-timezone")).toBeInTheDocument());

  fireEvent.change(screen.getByTestId("pref-timezone"), {
    target: { value: "Asia/Tokyo" },
  });

  await waitFor(() => expect(patches).toEqual([{ timezone: "Asia/Tokyo" }]));
  expect(screen.getByTestId("pref-timezone")).toHaveValue("Asia/Tokyo");
});

it("the Detect browser timezone button PATCHes /api/v2/auth/me with the detected IANA zone", async () => {
  spyBrowserTimezone("America/New_York");
  const patches: unknown[] = [];
  installSettingsMocks({ ...TEST_USER, timezone: "UTC" }, (body) => patches.push(body));

  renderWithProviders(<SettingsPage />);
  await waitFor(() =>
    expect(screen.getByTestId("pref-timezone-detect")).toBeInTheDocument(),
  );

  fireEvent.click(screen.getByTestId("pref-timezone-detect"));

  await waitFor(() => expect(patches).toEqual([{ timezone: "America/New_York" }]));
});

function AuthProbe() {
  const { user } = useAuth();
  return <div data-testid="auth-tz-probe">{user?.timezone ?? "none"}</div>;
}

it("auth provider silently auto-syncs the browser timezone once when unset", async () => {
  spyBrowserTimezone("Asia/Tokyo");
  const patches: unknown[] = [];
  installSettingsMocks({ ...TEST_USER, timezone: null }, (body) => patches.push(body));

  renderWithProviders(<AuthProbe />);

  await waitFor(() => expect(patches).toEqual([{ timezone: "Asia/Tokyo" }]));
  await waitFor(() =>
    expect(screen.getByTestId("auth-tz-probe").textContent).toBe("Asia/Tokyo"),
  );
  expect(patches).toHaveLength(1);
});

it("auth provider does not PATCH when the user already has a timezone", async () => {
  spyBrowserTimezone("Asia/Tokyo");
  const patches: unknown[] = [];
  installSettingsMocks({ ...TEST_USER, timezone: "Europe/London" }, (body) =>
    patches.push(body),
  );

  renderWithProviders(<AuthProbe />);

  await waitFor(() =>
    expect(screen.getByTestId("auth-tz-probe").textContent).toBe("Europe/London"),
  );
  expect(patches).toEqual([]);
});
