/**
 * QA regressions on the clean personal-only Settings page (v2.1):
 * - Exactly ONE permission-mode control (3-card radio group, NO duplicate
 *   <select>) and exactly ONE SearXNG toggle.
 * - Organization settings moved out to /organizations (helpful link shown).
 * - P1-5: a created PAT shows its plaintext exactly once with a copy button.
 * - P2-10: the "Test Connection" button probes and reports ok/failure.
 */

import { fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { SettingsPage } from "../pages/SettingsPage";
import {
  installFetchMock,
  jsonResponse,
  renderWithProviders,
  TEAM_PERSONAL,
  TEST_USER,
} from "./helpers";

/** Standard mock set for the personal-only settings page. */
function installSettingsMocks(overrides?: {
  testStatus?: number;
  testBody?: Record<string, unknown>;
}) {
  installFetchMock((url, init) => {
    const method = init?.method ?? "GET";
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/channels/connections`)) {
      return jsonResponse([]);
    }
    if (url.endsWith("/me/model-connections")) return jsonResponse([]);
    if (url.endsWith("/models/catalog")) return jsonResponse({ providers: [] });
    // PAT endpoints: POST mints, GET lists (order matters — both end in /tokens).
    if (url.endsWith("/tokens") && method === "POST") {
      return jsonResponse(
        {
          id: "token-1",
          name: "pat-test",
          created_at: "2026-01-01T00:00:00Z",
          last_used_at: null,
          expires_at: null,
          token: "ovo_pat_plain_secret_value",
        },
        201,
      );
    }
    if (url.endsWith("/tokens")) return jsonResponse([]);
    if (url.endsWith("/model-config/test")) {
      return jsonResponse(
        overrides?.testBody ?? {
          ok: true,
          provider: "openai",
          model_name: "gpt-4o",
          latency_ms: 42,
          reply_preview: "pong",
          error: null,
        },
        overrides?.testStatus ?? 200,
      );
    }
    return null;
  });
}

beforeEach(() => {
  localStorage.clear();
  // jsdom has no Clipboard API; attach one to the REAL navigator instance
  // (replacing the whole object breaks jsdom's Navigator brand checks).
  Object.defineProperty(globalThis.navigator, "clipboard", {
    value: { writeText: vi.fn(async () => undefined) },
    configurable: true,
    writable: true,
  });
});

it("renders the personal-only settings page without the legacy org migration banner", async () => {
  installSettingsMocks();

  renderWithProviders(<SettingsPage />);

  // The personal sections render (defaults + BYOK + channels + PATs + account).
  await waitFor(() => expect(screen.getByTestId("model-section-toggle-chat")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("model-section-toggle-chat"));
  await waitFor(() => expect(screen.getByTestId("model-provider")).toBeInTheDocument());
  expect(screen.getByTestId("settings-section-preferences")).toBeInTheDocument();
  expect(screen.getByTestId("settings-section-models")).toBeInTheDocument();
  expect(screen.getByTestId("settings-section-channels")).toBeInTheDocument();
  expect(screen.getByTestId("settings-section-tokens")).toBeInTheDocument();
  expect(screen.getByTestId("settings-section-account")).toBeInTheDocument();
  // Migration notice removed cleanly.
  expect(screen.queryByTestId("settings-org-link")).toBeNull();
  expect(screen.queryByTestId("settings-section-organization")).toBeNull();
});

it("has exactly ONE permission-mode control (radio cards, no duplicate select)", async () => {
  installSettingsMocks();

  renderWithProviders(<SettingsPage />);
  await waitFor(() => expect(screen.getByTestId("perm-card-turbo")).toBeInTheDocument());

  // The 3-card radio group is the single control.
  expect(screen.getByTestId("perm-card-read_only")).toBeInTheDocument();
  expect(screen.getByTestId("perm-card-request_review")).toBeInTheDocument();
  expect(screen.getByTestId("perm-card-turbo")).toBeInTheDocument();
  // NO duplicate <select> mirror.
  expect(screen.queryByTestId("team-permission-mode")).toBeNull();
  // Exactly three radios share the group name.
  const radios = document.querySelectorAll('input[type="radio"][name="default-permission-mode"]');
  expect(radios).toHaveLength(3);
  // Selecting a card persists through updateMyPreferences and reflects at once.
  fireEvent.click(screen.getByTestId("perm-card-turbo"));
  await waitFor(() => expect(screen.getByTestId("perm-card-turbo")).toBeChecked());
});

it("has exactly ONE Built-in Web Search (SearXNG) toggle", async () => {
  installSettingsMocks();

  renderWithProviders(<SettingsPage />);
  await waitFor(() => expect(screen.getByTestId("pref-native-search")).toBeInTheDocument());
  // getByTestId would throw on duplicates — a single match proves uniqueness.
  expect(screen.getByTestId("pref-native-search")).toBeInTheDocument();
});

it("P1-5: a created PAT shows its plaintext exactly once with a copy button", async () => {
  installSettingsMocks();

  renderWithProviders(<SettingsPage />);
  await waitFor(() => expect(screen.getByTestId("token-create")).toBeInTheDocument());

  fireEvent.click(screen.getByTestId("token-create"));

  // The plaintext banner appears with the one-time secret.
  await waitFor(() => expect(screen.getByTestId("token-plaintext")).toBeInTheDocument());
  expect(screen.getByTestId("token-plaintext").textContent).toBe("ovo_pat_plain_secret_value");
  expect(screen.getByTestId("token-copy")).toBeInTheDocument();

  // One-click copy works.
  fireEvent.click(screen.getByTestId("token-copy"));
  await waitFor(() => expect(screen.getByTestId("token-copy").textContent).toBe("Copied"));
});

it("P2-10: Test Connection reports success with latency", async () => {
  installSettingsMocks();

  renderWithProviders(<SettingsPage />);
  await waitFor(() => expect(screen.getByTestId("model-section-toggle-chat")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("model-section-toggle-chat"));
  await waitFor(() => expect(screen.getByTestId("model-test-connection")).toBeInTheDocument());

  fireEvent.click(screen.getByTestId("model-test-connection"));

  await waitFor(() => expect(screen.getByTestId("model-test-result")).toBeInTheDocument());
  expect(screen.getByTestId("model-test-result").textContent).toContain("openai/gpt-4o");
  expect(screen.getByTestId("model-test-result").textContent).toContain("42ms");
});

it("P2-10: Test Connection surfaces provider failures", async () => {
  installSettingsMocks({
    testStatus: 502,
    testBody: {
      detail: {
        error: "provider_error",
        message: "provider rejected the probe: invalid API key",
      },
    },
  });

  renderWithProviders(<SettingsPage />);
  await waitFor(() => expect(screen.getByTestId("model-section-toggle-chat")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("model-section-toggle-chat"));
  await waitFor(() => expect(screen.getByTestId("model-test-connection")).toBeInTheDocument());

  fireEvent.click(screen.getByTestId("model-test-connection"));

  await waitFor(() => expect(screen.getByTestId("model-test-error")).toBeInTheDocument());
  expect(screen.getByTestId("model-test-error").textContent).toContain("invalid API key");
});

it("sends connection_id when testing a saved provider connection", async () => {
  let sentPayload: Record<string, unknown> | null = null;
  installFetchMock((url, init) => {
    const method = init?.method ?? "GET";
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/channels/connections`)) return jsonResponse([]);
    if (url.endsWith("/tokens")) return jsonResponse([]);
    if (url.endsWith("/models/catalog")) return jsonResponse({ providers: [] });
    if (url.endsWith("/me/model-connections")) {
      return jsonResponse([
        {
          id: "saved-conn-1",
          owner_type: "user",
          owner_id: TEST_USER.id,
          name: "DTMaaS",
          provider: "openai_compatible",
          api_key_set: true,
          api_key_masked: "••••XFKY",
          base_url: "https://maas.example/v1",
          default_model: "deepseek-v4",
          default_variant: null,
          allowed_models: null,
          is_default: true,
          enabled: true,
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
        },
      ]);
    }
    if (url.endsWith("/model-config/test") && method === "POST") {
      sentPayload = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      return jsonResponse({
        ok: true,
        provider: "openai_compatible",
        model_name: "deepseek-v4",
        latency_ms: 21,
        reply_preview: "pong",
        error: null,
      });
    }
    return null;
  });

  renderWithProviders(<SettingsPage />);
  await waitFor(() => expect(screen.getByTestId("model-section-toggle-chat")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("model-section-toggle-chat"));
  await waitFor(() =>
    expect(screen.getByTestId("user-connection-test-saved-conn-1")).toBeInTheDocument(),
  );
  fireEvent.click(screen.getByTestId("user-connection-test-saved-conn-1"));

  await waitFor(() => expect(screen.getByTestId("model-test-result")).toBeInTheDocument());
  expect(sentPayload).toMatchObject({
    connection_id: "saved-conn-1",
    provider: "openai_compatible",
    model_name: "deepseek-v4",
  });
});

it("Account section submits Change Email and Change Password forms", async () => {
  let emailPayload: Record<string, unknown> | null = null;
  let pwPayload: Record<string, unknown> | null = null;

  installFetchMock((url, init) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/auth/oauth/providers")) {
      return jsonResponse({ providers: [], email_enabled: false });
    }
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.includes(`/teams/${TEAM_PERSONAL.id}/channels/connections`)) return jsonResponse([]);
    if (url.endsWith("/tokens")) return jsonResponse([]);
    if (url.endsWith("/models/catalog")) return jsonResponse({ providers: [] });
    if (url.endsWith("/me/model-connections")) return jsonResponse([]);
    if (url.endsWith("/auth/me/change-email") && method === "POST") {
      emailPayload = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      return jsonResponse({ ...TEST_USER, email: "updated@example.com" });
    }
    if (url.endsWith("/auth/me/change-password") && method === "POST") {
      pwPayload = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      return jsonResponse({
        access_token: "fresh-jwt-token",
        token_type: "bearer",
        user: { ...TEST_USER, email: "updated@example.com" },
      });
    }
    return null;
  });

  renderWithProviders(<SettingsPage />);
  await waitFor(() => expect(screen.getByTestId("account-toggle-email")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("account-toggle-email"));
  await waitFor(() => expect(screen.getByTestId("account-change-email")).toBeInTheDocument());

  fireEvent.change(screen.getByLabelText("New email"), {
    target: { value: "updated@example.com" },
  });
  fireEvent.change(screen.getByLabelText("Current password"), { target: { value: "old-pass-1" } });
  fireEvent.click(screen.getByRole("button", { name: "Update email" }));
  await waitFor(() =>
    expect(emailPayload).toEqual({
      new_email: "updated@example.com",
      current_password: "old-pass-1",
    }),
  );

  await waitFor(() => expect(screen.queryByTestId("account-change-email")).not.toBeInTheDocument());
  fireEvent.click(screen.getByTestId("account-toggle-password"));
  await waitFor(() => expect(screen.getByTestId("account-change-password")).toBeInTheDocument());
  fireEvent.change(screen.getByLabelText("Current password"), { target: { value: "old-pass-1" } });
  fireEvent.change(screen.getByLabelText("New password"), {
    target: { value: "new-pass-22" },
  });
  fireEvent.change(screen.getByLabelText("Confirm new password"), {
    target: { value: "new-pass-22" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Update password" }));
  await waitFor(() =>
    expect(pwPayload).toEqual({
      current_password: "old-pass-1",
      new_password: "new-pass-22",
    }),
  );
  expect(localStorage.getItem("ovo-token")).toBe("fresh-jwt-token");
});