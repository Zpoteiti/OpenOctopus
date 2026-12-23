/**
 * PR #156: post-signup setup wizard + chat empty state (no activity heatmap).
 *
 * Covers:
 * - ChatView empty state renders `chat-empty` without the usage heatmap or a
 *   `/usage/overview` request.
 * - SetupWizardPage Step 1 org join detects shared models -> `setup-org-ready`.
 * - SetupWizardPage Step 2 renders the chat-only ModelProviderPanel and shows
 *   `setup-finish` after saving a model.
 * - Skip clears `POST_SIGNUP_SETUP_KEY` and navigates to `/chat`.
 * - Registration sets `POST_SIGNUP_SETUP_KEY` before `user` updates and
 *   `LoginGate` routes to `/setup` (bind token still takes priority).
 */

import { useEffect, useRef, type ReactElement } from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import App from "../App";
import { ChatView } from "../components/ChatView";
import { I18nProvider } from "../lib/i18n";
import { POST_SIGNUP_SETUP_KEY } from "../lib/sessionKeys";
import { ThemeProvider } from "../lib/theme";
import type { ModelConnection } from "../lib/types";
import { SetupWizardPage } from "../pages/SetupWizardPage";
import { PENDING_BIND_TOKEN_KEY } from "../pages/ChannelBindPage";
import { AuthProvider, useAuth } from "../state/auth";
import { TeamsProvider } from "../state/teams";
import {
  installFetchMock,
  jsonResponse,
  renderWithProviders,
  TEAM_A,
  TEAM_PERSONAL,
  TEST_USER,
} from "./helpers";

const EMPTY_STREAM = { active: false, text: "" };

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  localStorage.setItem("ovo-locale", "en");
  window.history.replaceState({}, "", "/");
});

afterEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  window.history.replaceState({}, "", "/");
  vi.restoreAllMocks();
});

it("ChatView empty state renders chat-empty without the usage heatmap", async () => {
  const mock = installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/skills")) return jsonResponse([]);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.endsWith("/models/available")) return jsonResponse({ personal: [], org: [] });
    if (url.includes("/models/catalog")) return jsonResponse({ providers: [] });
    if (url.includes("/context-usage")) {
      return jsonResponse({ used_tokens: 0, max_tokens: 10000, percent: 0 });
    }
    return null;
  });

  renderWithProviders(
    <ChatView
      messages={[]}
      messagesLoading={false}
      streaming={EMPTY_STREAM}
      approval={null}
      onSend={vi.fn(async () => true)}
      onDecision={vi.fn()}
    />,
  );

  expect(screen.getByTestId("chat-empty")).toBeInTheDocument();
  expect(screen.queryByTestId("usage-heatmap")).toBeNull();
  expect(screen.queryByTestId("usage-overview-card")).toBeNull();
  expect(mock.callsTo("/usage/overview")).toHaveLength(0);
});

function renderWithRouter(ui: ReactElement, initialEntry = "/setup") {
  return render(
    <ThemeProvider>
      <I18nProvider>
        <AuthProvider>
          <TeamsProvider>
            <MemoryRouter initialEntries={[initialEntry]}>{ui}</MemoryRouter>
          </TeamsProvider>
        </AuthProvider>
      </I18nProvider>
    </ThemeProvider>,
  );
}

it("SetupWizardPage Step 1 joins an org with shared models and shows setup-org-ready", async () => {
  localStorage.setItem("ovo-token", "test-token");
  const mock = installFetchMock((url, init) => {
    const method = init?.method ?? "GET";
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams") && method === "GET") {
      return jsonResponse([TEAM_PERSONAL, TEAM_A]);
    }
    if (url.endsWith("/teams/join") && method === "POST") return jsonResponse(TEAM_A);
    if (url.includes(`/models/available?team_id=${TEAM_A.id}`)) {
      return jsonResponse({
        org: [{ id: "org-conn-1", name: "Org GPT", provider: "openai" }],
        personal: [],
      });
    }
    if (url.endsWith("/models/catalog")) return jsonResponse({ providers: [] });
    if (url.endsWith("/me/model-connections")) return jsonResponse([]);
    return null;
  });

  renderWithRouter(<SetupWizardPage />);

  await waitFor(() => expect(screen.getByTestId("setup-invite-code")).toBeInTheDocument());
  fireEvent.change(screen.getByTestId("setup-invite-code"), {
    target: { value: " INVITE-123 " },
  });
  fireEvent.click(screen.getByTestId("setup-join-org"));

  await waitFor(() => expect(screen.getByTestId("setup-org-ready")).toBeInTheDocument());
  expect(screen.getByTestId("setup-enter-chat")).toBeInTheDocument();
  expect(mock.callsTo("/teams/join").length).toBeGreaterThan(0);
});

it("SetupWizardPage Step 1 treats a voice-only org connection as no chat models", async () => {
  localStorage.setItem("ovo-token", "test-token");
  installFetchMock((url, init) => {
    const method = init?.method ?? "GET";
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams") && method === "GET") {
      return jsonResponse([TEAM_PERSONAL, TEAM_A]);
    }
    if (url.endsWith("/teams/join") && method === "POST") return jsonResponse(TEAM_A);
    if (url.includes(`/models/available?team_id=${TEAM_A.id}`)) {
      return jsonResponse({
        org: [
          {
            id: "org-conn-voice",
            name: "Org Voice",
            provider: "google_genai",
            model_capabilities: ["voice_realtime"],
          },
        ],
        personal: [],
      });
    }
    if (url.endsWith("/models/catalog")) return jsonResponse({ providers: [] });
    if (url.endsWith("/me/model-connections")) return jsonResponse([]);
    return null;
  });

  renderWithRouter(<SetupWizardPage />);

  await waitFor(() => expect(screen.getByTestId("setup-invite-code")).toBeInTheDocument());
  fireEvent.change(screen.getByTestId("setup-invite-code"), {
    target: { value: " INVITE-456 " },
  });
  fireEvent.click(screen.getByTestId("setup-join-org"));

  await waitFor(() => expect(screen.getByTestId("setup-org-no-models")).toBeInTheDocument());
  expect(screen.queryByTestId("setup-org-ready")).toBeNull();
});

it("SetupWizardPage Step 2 renders the chat-only model panel and enables finish after save", async () => {
  localStorage.setItem("ovo-token", "test-token");
  let connections: ModelConnection[] = [];
  installFetchMock((url, init) => {
    const method = init?.method ?? "GET";
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.endsWith("/me/model-connections") && method === "GET") {
      return jsonResponse(connections);
    }
    if (url.endsWith("/me/model-connections") && method === "POST") {
      connections = [
        {
          id: "conn-1",
          owner_type: "user",
          owner_id: TEST_USER.id,
          name: "OpenAI",
          provider: "openai",
          api_key_set: true,
          api_key_masked: "sk-****",
          base_url: null,
          default_model: "gpt-4o-mini",
          default_variant: null,
          allowed_models: null,
          is_default: true,
          enabled: true,
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
          model_capabilities: ["chat"],
        },
      ];
      return jsonResponse(connections[0]);
    }
    if (url.endsWith("/models/catalog")) return jsonResponse({ providers: [] });
    return null;
  });

  renderWithRouter(<SetupWizardPage />);

  await waitFor(() => expect(screen.getByTestId("setup-no-org")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("setup-no-org"));

  await waitFor(() =>
    expect(screen.getByTestId("setup-personal-section-chat")).toBeInTheDocument(),
  );
  expect(screen.queryByTestId("setup-personal-section-voice_realtime")).toBeNull();
  expect(screen.queryByTestId("setup-personal-section-stt")).toBeNull();
  expect(screen.queryByTestId("setup-personal-section-tts")).toBeNull();
  expect(screen.queryByTestId("setup-personal-section-fast_decision")).toBeNull();
  expect(screen.queryByTestId("setup-finish")).toBeNull();

  fireEvent.change(screen.getByTestId("setup-personal-api-key"), {
    target: { value: "sk-test-key" },
  });
  fireEvent.click(screen.getByTestId("setup-model-save"));

  await waitFor(() => expect(screen.getByTestId("setup-finish")).toBeInTheDocument());
});

it("SetupWizardPage skip clears the setup marker and navigates to /chat", async () => {
  localStorage.setItem("ovo-token", "test-token");
  sessionStorage.setItem(POST_SIGNUP_SETUP_KEY, "1");
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    return null;
  });

  renderWithRouter(
    <Routes>
      <Route path="/setup" element={<SetupWizardPage />} />
      <Route path="/chat" element={<div data-testid="chat-route-probe">chat</div>} />
    </Routes>,
  );

  await waitFor(() => expect(screen.getByTestId("setup-skip")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("setup-skip"));

  await waitFor(() =>
    expect(screen.getByTestId("chat-route-probe")).toBeInTheDocument(),
  );
  expect(sessionStorage.getItem(POST_SIGNUP_SETUP_KEY)).toBeNull();
});

it("register sets the setup marker before the user updates", async () => {
  installFetchMock((url, init) => {
    const method = init?.method ?? "GET";
    if (url.endsWith("/auth/register") && method === "POST") {
      return jsonResponse(
        { access_token: "tok-register", user: TEST_USER, is_new_user: true },
        201,
      );
    }
    return null;
  });

  let markerWhenUserRendered: string | null = null;
  function RegisterProbe() {
    const { user, register } = useAuth();
    const triggered = useRef(false);
    if (user && markerWhenUserRendered === null) {
      markerWhenUserRendered = sessionStorage.getItem(POST_SIGNUP_SETUP_KEY);
    }
    useEffect(() => {
      if (triggered.current) return;
      triggered.current = true;
      void register("new@example.com", "ValidPass123!", "New User");
    }, [register]);
    return <span data-testid="probe-user">{user?.email ?? "none"}</span>;
  }

  render(
    <I18nProvider>
      <AuthProvider>
        <RegisterProbe />
      </AuthProvider>
    </I18nProvider>,
  );

  await waitFor(() =>
    expect(screen.getByTestId("probe-user").textContent).toBe(TEST_USER.email),
  );
  expect(markerWhenUserRendered).toBe("1");
  expect(sessionStorage.getItem(POST_SIGNUP_SETUP_KEY)).toBe("1");
});

function installAuthFlowMocks() {
  return installFetchMock((url, init) => {
    const method = init?.method ?? "GET";
    if (url.endsWith("/auth/oauth/providers")) {
      return jsonResponse({ providers: [], email_enabled: false });
    }
    if (url.endsWith("/auth/register") && method === "POST") {
      return jsonResponse(
        { access_token: "tok-register", user: TEST_USER, is_new_user: true },
        201,
      );
    }
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.endsWith("/models/catalog")) return jsonResponse({ providers: [] });
    if (url.endsWith("/me/model-connections")) return jsonResponse([]);
    if (url.endsWith("/channels/bind-token/redeem") && method === "POST") {
      return jsonResponse({
        id: "identity-1",
        external_id: "tg-1",
        display_name: "Bound User",
        is_group: false,
        ovo_user_id: TEST_USER.id,
      });
    }
    return null;
  });
}

async function completeRegistrationForm() {
  await waitFor(() => expect(screen.getByTestId("login-mode-toggle")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("login-mode-toggle"));
  await waitFor(() => expect(screen.getByTestId("login-display-name")).toBeInTheDocument());
  fireEvent.change(screen.getByTestId("login-email"), {
    target: { value: "new@example.com" },
  });
  fireEvent.change(screen.getByTestId("login-password"), {
    target: { value: "ValidPass123!" },
  });
  fireEvent.change(screen.getByTestId("login-display-name"), {
    target: { value: "New User" },
  });
  fireEvent.click(screen.getByTestId("login-submit"));
}

it("LoginGate routes newly registered users to /setup", async () => {
  window.history.replaceState({}, "", "/#/login");
  installAuthFlowMocks();

  render(<App />);
  await completeRegistrationForm();

  await waitFor(() => expect(screen.getByTestId("setup-wizard")).toBeInTheDocument());
  expect(sessionStorage.getItem(POST_SIGNUP_SETUP_KEY)).toBe("1");
}, 15000);

it("LoginGate keeps PENDING_BIND_TOKEN_KEY priority over /setup", async () => {
  window.history.replaceState({}, "", "/#/login");
  sessionStorage.setItem(PENDING_BIND_TOKEN_KEY, "pending-xyz");
  installAuthFlowMocks();

  render(<App />);
  await completeRegistrationForm();

  await waitFor(() =>
    expect(window.location.hash).toContain("/channels/bind?token=pending-xyz"),
  );
  expect(sessionStorage.getItem(POST_SIGNUP_SETUP_KEY)).toBeNull();
}, 15000);
