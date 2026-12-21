/**
 * Step 6/7 redesign regressions:
 * - apiErrorMessage formats FastAPI 422 validation arrays cleanly.
 * - LoginPage clears stale errors when switching Login/Register and shows
 *   the Forgot Password link (+ dynamic OAuth provider buttons).
 * - ThemeProvider defaults to "dark"; I18nProvider auto-detects the browser
 *   language and syncs <html lang>.
 * - ChatView preserves the draft on send failure and skips submit while the
 *   IME is composing; the pending queue bar offers Edit & Interrupt.
 * - OrganizationsPage hides Delete on the sole owner and renders the IM
 *   Channel visual configuration form (org settings moved out of Settings).
 * - ObservabilityPage renders Usage / Audit / Langfuse v4 tabs.
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { apiErrorMessage } from "../lib/api";
import { I18nProvider, useI18n } from "../lib/i18n";
import { ThemeProvider, useTheme } from "../lib/theme";
import { ChatView } from "../components/ChatView";
import { LoginPage } from "../pages/LoginPage";
import { ObservabilityPage } from "../pages/ObservabilityPage";
import { OrganizationsPage } from "../pages/OrganizationsPage";
import type { PendingMessage } from "../lib/types";
import {
  installFetchMock,
  jsonResponse,
  renderWithProviders,
  TEAM_A,
  TEST_USER,
} from "./helpers";

beforeEach(() => {
  localStorage.clear();
});

// ---------------------------------------------------------------------------
// 1. apiErrorMessage — FastAPI 422 validation arrays
// ---------------------------------------------------------------------------

it("apiErrorMessage formats a FastAPI 422 validation array cleanly", () => {
  expect(
    apiErrorMessage(422, [
      { loc: ["body", "password"], msg: "String should have at least 8 characters" },
    ]),
  ).toBe("password: String should have at least 8 characters");

  // Multiple problems join with "; ", nested loc paths keep their dots.
  expect(
    apiErrorMessage(422, [
      { loc: ["body", "email"], msg: "value is not a valid email address" },
      { loc: ["query", "days"], msg: "input should be finite" },
    ]),
  ).toBe("email: value is not a valid email address; days: input should be finite");

  // Legacy shapes still work: plain string, {message}, {error, reason}.
  expect(apiErrorMessage(422, "no model configured for this team")).toBe(
    "no model configured for this team",
  );
  expect(apiErrorMessage(502, { error: "provider_error", message: "provider rejected the probe" })).toBe(
    "provider rejected the probe",
  );
  expect(apiErrorMessage(429, { error: "trial exhausted", reason: "daily cost cap" })).toBe(
    "trial exhausted: daily cost cap",
  );
  expect(apiErrorMessage(500, null)).toBe("request failed (500)");
});

// ---------------------------------------------------------------------------
// 2. LoginPage — stale error clearing + Forgot Password link + OAuth buttons
// ---------------------------------------------------------------------------

function installLoginMocks(providers: unknown[]) {
  installFetchMock((url, init) => {
    const method = init?.method ?? "GET";
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/auth/oauth/providers")) return jsonResponse(providers);
    if (url.endsWith("/auth/login") && method === "POST") {
      return jsonResponse({ detail: "invalid credentials" }, 401);
    }
    return null;
  });
}

it("LoginPage clears the stale error when switching Login/Register and shows Forgot Password", async () => {
  installLoginMocks([]);

  renderWithProviders(<LoginPage />);
  await waitFor(() => expect(screen.getByTestId("login-submit")).toBeInTheDocument());

  // Fail a login attempt -> the error banner appears.
  fireEvent.change(screen.getByTestId("login-email"), { target: { value: "a@b.c" } });
  fireEvent.change(screen.getByTestId("login-password"), { target: { value: "wrongpass" } });
  fireEvent.click(screen.getByTestId("login-submit"));
  await waitFor(() => expect(screen.getByText("invalid credentials")).toBeInTheDocument());

  // Switch to Register: the STALE error must be gone.
  fireEvent.click(screen.getByTestId("login-mode-toggle"));
  await waitFor(() => expect(screen.getByTestId("login-display-name")).toBeInTheDocument());
  expect(screen.queryByText("invalid credentials")).toBeNull();

  // Back to Login: the Forgot Password link is present and hash-routed.
  fireEvent.click(screen.getByTestId("login-mode-toggle"));
  const forgot = screen.getByTestId("login-forgot-link");
  expect(forgot).toBeInTheDocument();
  expect(forgot.textContent).toBe("Forgot password?");
  expect(forgot.getAttribute("href")).toBe("#/forgot-password");
});

it("LoginPage shows dynamic OAuth provider buttons when the server exposes them", async () => {
  installLoginMocks([
    { id: "google", name: "Google" },
    { id: "discord", name: "Discord" },
  ]);

  renderWithProviders(<LoginPage />);
  await waitFor(() => expect(screen.getByTestId("oauth-provider-google")).toBeInTheDocument());
  expect(screen.getByTestId("oauth-provider-discord")).toBeInTheDocument();
});

it("LoginPage requires 6-digit email OTP in register mode when email_enabled is true", async () => {
  let sentCodeBody: Record<string, unknown> | null = null;
  let registerBody: Record<string, unknown> | null = null;

  installFetchMock((url, init) => {
    const method = init?.method ?? "GET";
    if (url.endsWith("/auth/oauth/providers")) {
      return jsonResponse({ providers: [], email_enabled: true });
    }
    if (url.endsWith("/auth/register/send-code") && method === "POST") {
      sentCodeBody = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      return jsonResponse({ sent: true, cooldown_seconds: 60, expires_in_seconds: 600 });
    }
    if (url.endsWith("/auth/register") && method === "POST") {
      registerBody = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      return jsonResponse({ access_token: "tok", user: { ...TEST_USER, email_verified: true } }, 201);
    }
    return null;
  });

  renderWithProviders(<LoginPage />);
  await waitFor(() => expect(screen.getByTestId("login-mode-toggle")).toBeInTheDocument());

  fireEvent.click(screen.getByTestId("login-mode-toggle"));
  await waitFor(() =>
    expect(screen.getByTestId("login-verification-code")).toBeInTheDocument(),
  );

  fireEvent.change(screen.getByTestId("login-email"), { target: { value: "otp@example.com" } });
  fireEvent.click(screen.getByTestId("login-send-code"));
  await waitFor(() => expect(screen.getByTestId("login-code-sent")).toBeInTheDocument());
  expect(sentCodeBody).toEqual({ email: "otp@example.com" });

  fireEvent.change(screen.getByTestId("login-verification-code"), {
    target: { value: "12a34567" },
  });
  expect((screen.getByTestId("login-verification-code") as HTMLInputElement).value).toBe("123456");

  fireEvent.change(screen.getByTestId("login-password"), { target: { value: "ValidPass123!" } });
  fireEvent.change(screen.getByTestId("login-display-name"), { target: { value: "Alice" } });
  fireEvent.click(screen.getByTestId("login-submit"));

  await waitFor(() =>
    expect(registerBody).toEqual({
      email: "otp@example.com",
      password: "ValidPass123!",
      display_name: "Alice",
      verification_code: "123456",
    }),
  );
});

// ---------------------------------------------------------------------------
// 3. ThemeProvider defaults to dark; I18nProvider detects the browser language
// ---------------------------------------------------------------------------

function ThemeProbe() {
  const { theme } = useTheme();
  return <span data-testid="probe-theme">{theme}</span>;
}

function I18nProbe() {
  const { locale } = useI18n();
  return <span data-testid="probe-locale">{locale}</span>;
}

function stubLanguage(language: string) {
  Object.defineProperty(globalThis.navigator, "language", {
    value: language,
    configurable: true,
    writable: true,
  });
}

it("ThemeProvider defaults to dark when nothing is persisted", () => {
  render(
    <ThemeProvider>
      <ThemeProbe />
    </ThemeProvider>,
  );
  expect(screen.getByTestId("probe-theme").textContent).toBe("dark");
  expect(document.documentElement.classList.contains("dark")).toBe(true);
  expect(localStorage.getItem("ovo-theme")).toBe("dark");
});

it("I18nProvider auto-detects navigator.language (zh -> zh, else en) and syncs <html lang>", async () => {
  stubLanguage("zh-CN");
  const zhView = render(
    <I18nProvider>
      <I18nProbe />
    </I18nProvider>,
  );
  await waitFor(() => expect(screen.getByTestId("probe-locale").textContent).toBe("zh"));
  expect(document.documentElement.lang).toBe("zh-CN");
  zhView.unmount();

  // Fresh "first visit": drop the persisted choice, then detect en.
  localStorage.removeItem("ovo-locale");
  stubLanguage("en-US");
  render(
    <I18nProvider>
      <I18nProbe />
    </I18nProvider>,
  );
  await waitFor(() => expect(screen.getByTestId("probe-locale").textContent).toBe("en"));
  expect(document.documentElement.lang).toBe("en");
});

// ---------------------------------------------------------------------------
// 4. ChatView — draft preservation on failure + IME-safe Enter
// ---------------------------------------------------------------------------

const EMPTY_STREAM = { active: false, text: "" };

function renderBareChatView(onSend: (content: string) => Promise<boolean>) {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    return null;
  });
  return renderWithProviders(
    <ChatView
      messages={[]}
      streaming={EMPTY_STREAM}
      approval={null}
      onSend={onSend}
      onDecision={() => undefined}
    />,
  );
}

it("ChatView preserves the draft text when send fails (e.g. 422)", async () => {
  const onSend = vi.fn(async (_content: string) => false);
  renderBareChatView(onSend);

  const composer = screen.getByTestId("chat-composer");
  fireEvent.change(composer, { target: { value: "keep me" } });
  fireEvent.click(screen.getByTestId("chat-send"));

  await waitFor(() => expect(screen.getByTestId("chat-composer")).toHaveValue("keep me"));
  expect(onSend).toHaveBeenCalledTimes(1);
  expect(onSend.mock.calls[0][0]).toBe("keep me");
});

it("ChatView skips submit while the IME is composing, submits otherwise", async () => {
  const onSend = vi.fn(async (_content: string) => true);
  renderBareChatView(onSend);

  const composer = screen.getByTestId("chat-composer");
  fireEvent.change(composer, { target: { value: "IME text" } });

  // Composing keystroke: must NOT submit.
  fireEvent.keyDown(composer, { key: "Enter", isComposing: true });
  expect(onSend).not.toHaveBeenCalled();
  expect(screen.getByTestId("chat-composer")).toHaveValue("IME text");

  // Real Enter: submits.
  fireEvent.keyDown(composer, { key: "Enter", isComposing: false });
  await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
  expect(onSend.mock.calls[0][0]).toBe("IME text");
});

// ---------------------------------------------------------------------------
// 5. ChatView — pending queue bar with Edit & Interrupt
// ---------------------------------------------------------------------------

const PENDING: PendingMessage[] = [
  {
    id: "pm-1",
    session_id: "s-1",
    user_id: "u-1",
    message_id: null,
    content: "queued follow-up",
    attachments: [],
    status: "queued",
    priority: 0,
    created_at: "2026-01-01T00:00:00Z",
  },
];

it("ChatView renders the pending bar with Edit (restore draft) and Interrupt actions", async () => {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    return null;
  });
  const onInterrupt = vi.fn(async () => undefined);
  const onWithdraw = vi.fn(async () => "queued follow-up");

  renderWithProviders(
    <ChatView
      messages={[]}
      streaming={EMPTY_STREAM}
      approval={null}
      onSend={async () => true}
      onDecision={() => undefined}
      pendingMessages={PENDING}
      onInterruptPending={onInterrupt}
      onWithdrawPending={onWithdraw}
    />,
  );

  expect(screen.getByTestId("chat-pending-bar")).toBeInTheDocument();
  expect(screen.getByTestId("pending-row-pm-1")).toBeInTheDocument();

  // Interrupt wires through.
  fireEvent.click(screen.getByTestId("pending-interrupt-pm-1"));
  expect(onInterrupt).toHaveBeenCalledWith("pm-1");

  // Edit withdraws the message and restores its text into the composer.
  fireEvent.click(screen.getByTestId("pending-edit-pm-1"));
  await waitFor(() =>
    expect(screen.getByTestId("chat-composer")).toHaveValue("queued follow-up"),
  );
  expect(onWithdraw).toHaveBeenCalledWith("pm-1");
});

// ---------------------------------------------------------------------------
// 6. OrganizationsPage — sole-owner Delete hidden + IM Channel visual form
//    (org settings moved out of SettingsPage in v2.1)
// ---------------------------------------------------------------------------

const MEMBER = {
  user_id: "user-1",
  email: "test@ovo.dev",
  display_name: "Test User",
  role: "owner",
};

function installOrgMocks() {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_A]);
    if (url.endsWith(`/teams/${TEAM_A.id}`)) return jsonResponse(TEAM_A);
    if (url.endsWith(`/teams/${TEAM_A.id}/members`)) return jsonResponse([MEMBER]);
    if (url.endsWith(`/teams/${TEAM_A.id}/invites`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_A.id}/groups`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_A.id}/model-connections`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_A.id}/channels/connections`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_A.id}/devices`)) return jsonResponse([]);
    if (url.endsWith("/workspaces")) return jsonResponse([]);
    if (url.endsWith("/models/catalog")) return jsonResponse({ providers: [] });
    return null;
  });
}

it("OrganizationsPage hides the member Delete button on the sole owner", async () => {
  installOrgMocks();

  renderWithProviders(<OrganizationsPage />);
  await waitFor(() => expect(screen.getByTestId("member-user-1")).toBeInTheDocument());

  // The sole owner keeps their row but loses the Delete button.
  expect(screen.getByTestId("member-user-1")).toBeInTheDocument();
  expect(screen.queryByTestId("member-remove-user-1")).toBeNull();
  expect(screen.getByTestId("sole-owner-hint")).toBeInTheDocument();
});

it("OrganizationsPage renders the visual IM channel configuration form", async () => {
  installOrgMocks();

  renderWithProviders(<OrganizationsPage />);
  await waitFor(() => expect(screen.getByTestId("orgs-tab-channels")).toBeInTheDocument());

  // Open the Group Channels tab.
  fireEvent.click(screen.getByTestId("orgs-tab-channels"));
  await waitFor(() => expect(screen.getByTestId("channels-kind-select")).toBeInTheDocument());

  // Discord is the default kind: its visual credential fields are present.
  expect(screen.getByTestId("channels-discord-bot-token")).toBeInTheDocument();
  expect(screen.getByTestId("channels-discord-app-id")).toBeInTheDocument();
  expect(screen.getByTestId("channels-discord-public-key")).toBeInTheDocument();
  expect(screen.getByTestId("channels-name")).toBeInTheDocument();
  expect(screen.getByTestId("channels-group-policy")).toBeInTheDocument();
  expect(screen.getByTestId("channels-webhook-url")).toBeInTheDocument();

  // Switching kind swaps the credential field set.
  fireEvent.change(screen.getByTestId("channels-kind-select"), {
    target: { value: "telegram" },
  });
  await waitFor(() =>
    expect(screen.getByTestId("channels-telegram-bot-token")).toBeInTheDocument(),
  );
  expect(screen.queryByTestId("channels-discord-bot-token")).toBeNull();
});

// ---------------------------------------------------------------------------
// 7. ObservabilityPage — Usage / Audit / Langfuse v4 tabs
// ---------------------------------------------------------------------------

const EMPTY_BUCKET = {
  calls: 0,
  input_tokens: 0,
  output_tokens: 0,
  cached_input_tokens: 0,
  reasoning_tokens: 0,
  total_tokens: 0,
  estimated_cost_usd: 0,
};

function installObservabilityMocks() {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_A]);
    if (url.includes(`/teams/${TEAM_A.id}/usage`)) {
      return jsonResponse({ org_id: TEAM_A.id, days: 30, total: EMPTY_BUCKET, recent: [] });
    }
    if (url.includes("/me/usage")) {
      return jsonResponse({
        days: 30,
        self_funded: { ...EMPTY_BUCKET, calls: 2, total_tokens: 30, estimated_cost_usd: 0.01 },
        org_funded: EMPTY_BUCKET,
        trial: EMPTY_BUCKET,
        recent: [],
      });
    }
    if (url.includes("/me/audit")) return jsonResponse([]);
    if (url.includes(`/teams/${TEAM_A.id}/audit`)) return jsonResponse([]);
    return null;
  });
}

it("ObservabilityPage renders Usage / Audit / Langfuse v4 tabs", async () => {
  installObservabilityMocks();

  renderWithProviders(<ObservabilityPage />);

  // All three tabs exist.
  await waitFor(() => expect(screen.getByTestId("observability-tab-usage")).toBeInTheDocument());
  expect(screen.getByTestId("observability-tab-audit")).toBeInTheDocument();
  expect(screen.getByTestId("observability-tab-langfuse")).toBeInTheDocument();

  // Usage renders the personal spend buckets.
  expect(screen.getByTestId("usage-self-funded")).toBeInTheDocument();
  expect(screen.getByTestId("usage-org-funded")).toBeInTheDocument();
  expect(screen.getByTestId("usage-trial")).toBeInTheDocument();

  // Audit tab: scope toggle + prefix filter.
  fireEvent.click(screen.getByTestId("observability-tab-audit"));
  await waitFor(() => expect(screen.getByTestId("audit-scope-mine")).toBeInTheDocument());
  expect(screen.getByTestId("audit-scope-org")).toBeInTheDocument();
  expect(screen.getByTestId("audit-prefix")).toBeInTheDocument();

  // Langfuse tab: v4 copy + the preserved link testid.
  fireEvent.click(screen.getByTestId("observability-tab-langfuse"));
  await waitFor(() => expect(screen.getByTestId("langfuse-link")).toBeInTheDocument());
  expect(screen.getByTestId("langfuse-tab-body").textContent).toContain("Langfuse v4");
});