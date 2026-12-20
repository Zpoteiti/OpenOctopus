/**
 * QA regressions on the Settings page:
 * - P1-1: a brand-new team (model-resolve 404) renders ALL settings blocks.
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
  TEAM_A,
  TEAM_PERSONAL,
  TEST_USER,
} from "./helpers";

const TRIAL = {
  enabled: false,
  max_rounds_per_user_per_day: 5,
  max_cost_usd_per_user_per_day: 1.0,
  provider: "openai",
  model_name: "gpt-4o-mini",
  api_key_set: false,
  api_key_masked: "",
  base_url: null,
};

const MEMBER = {
  user_id: "user-1",
  email: "test@ovo.dev",
  display_name: "Test User",
  role: "owner",
};

/** Standard mock set for a team WITHOUT any model configuration (P1-1 case). */
function installFreshTeamMocks(overrides?: {
  testStatus?: number;
  testBody?: Record<string, unknown>;
}) {
  installFetchMock((url, init) => {
    const method = init?.method ?? "GET";
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL, TEAM_A]);
    if (url.endsWith(`/teams/${TEAM_A.id}`)) return jsonResponse(TEAM_A);
    if (url.endsWith("/me/model-config")) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_A.id}/model-config`)) return jsonResponse([]);
    // THE P1-1 TRIGGER: resolve 404s on a team without any model.
    if (url.endsWith(`/teams/${TEAM_A.id}/model-resolve`)) {
      return jsonResponse({ detail: "no model configured" }, 404);
    }
    if (url.endsWith("/instance/trial-policy")) return jsonResponse(TRIAL);
    if (url.endsWith(`/teams/${TEAM_A.id}/members`)) return jsonResponse([MEMBER]);
    if (url.endsWith(`/teams/${TEAM_A.id}/invites`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_A.id}/channels/connections`)) return jsonResponse([]);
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
  localStorage.setItem("ovo-active-team", TEAM_A.id);
  // jsdom has no Clipboard API; attach one to the REAL navigator instance
  // (replacing the whole object breaks jsdom's Navigator brand checks).
  Object.defineProperty(globalThis.navigator, "clipboard", {
    value: { writeText: vi.fn(async () => undefined) },
    configurable: true,
    writable: true,
  });
});

it("P1-1: renders every settings block on a team with no model (resolve 404)", async () => {
  installFreshTeamMocks();

  renderWithProviders(<SettingsPage />);

  // The whole page renders — model form, team settings, members, invites,
  // PATs and channels (the old code left the body blank on this 404).
  await waitFor(() => expect(screen.getByTestId("model-provider")).toBeInTheDocument());
  expect(screen.getByTestId("team-permission-mode")).toBeInTheDocument();
  expect(screen.getByTestId("invite-create")).toBeInTheDocument();
  expect(screen.getByTestId("token-create")).toBeInTheDocument();
  expect(screen.getByTestId("model-save-personal")).toBeInTheDocument();
  expect(screen.getByTestId("model-save-team")).toBeInTheDocument();
  // Members section shows the owner.
  expect(screen.getByText("Test User")).toBeInTheDocument();
  // Channels section renders its empty state.
  expect(screen.getByText(/IM channels/i)).toBeInTheDocument();
  // The raw 404 text must NOT dominate the page as an error line.
  expect(screen.queryByText("no model configured")).toBeNull();
});

it("P1-5: a created PAT shows its plaintext exactly once with a copy button", async () => {
  installFreshTeamMocks();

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
  installFreshTeamMocks();

  renderWithProviders(<SettingsPage />);
  await waitFor(() => expect(screen.getByTestId("model-test-connection")).toBeInTheDocument());

  fireEvent.click(screen.getByTestId("model-test-connection"));

  await waitFor(() => expect(screen.getByTestId("model-test-result")).toBeInTheDocument());
  expect(screen.getByTestId("model-test-result").textContent).toContain("openai/gpt-4o");
  expect(screen.getByTestId("model-test-result").textContent).toContain("42ms");
});

it("P2-10: Test Connection surfaces provider failures", async () => {
  installFreshTeamMocks({
    testStatus: 502,
    testBody: {
      detail: {
        error: "provider_error",
        message: "provider rejected the probe: invalid API key",
      },
    },
  });

  renderWithProviders(<SettingsPage />);
  await waitFor(() => expect(screen.getByTestId("model-test-connection")).toBeInTheDocument());

  fireEvent.click(screen.getByTestId("model-test-connection"));

  await waitFor(() => expect(screen.getByTestId("model-test-error")).toBeInTheDocument());
  expect(screen.getByTestId("model-test-error").textContent).toContain("invalid API key");
});