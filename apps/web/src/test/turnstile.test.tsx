/**
 * Turnstile widget integration on LoginPage (register only) and
 * ResetPasswordPage (/forgot-password only).
 */

import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { TurnstileWidget } from "../components/TurnstileWidget";
import { I18nProvider } from "../lib/i18n";
import { LoginPage } from "../pages/LoginPage";
import { ResetPasswordPage } from "../pages/ResetPasswordPage";
import { installFetchMock, jsonResponse, renderWithProviders, TEST_USER } from "./helpers";

const SITE_KEY = "test-site-key";

interface RenderCall {
  id: string;
  container: HTMLElement;
  options: {
    sitekey: string;
    action?: string;
    callback?: (token: string) => void;
    "expired-callback"?: () => void;
    "error-callback"?: () => void;
  };
}

let renderCalls: RenderCall[] = [];
let resetMock: ReturnType<typeof vi.fn>;
let removeMock: ReturnType<typeof vi.fn>;

function installTurnstileMock() {
  renderCalls = [];
  resetMock = vi.fn();
  removeMock = vi.fn();
  window.turnstile = {
    render: vi.fn((container: HTMLElement, options: RenderCall["options"]) => {
      const id = `widget-${renderCalls.length + 1}`;
      renderCalls.push({ id, container, options });
      return id;
    }),
    reset: resetMock,
    remove: removeMock,
  };
}

beforeEach(() => {
  localStorage.clear();
  localStorage.setItem("ovo-locale", "en");
  delete window.turnstile;
  document
    .querySelectorAll('script[data-ovo-turnstile="1"]')
    .forEach((node) => node.remove());
});

afterEach(() => {
  delete window.turnstile;
  document
    .querySelectorAll('script[data-ovo-turnstile="1"]')
    .forEach((node) => node.remove());
  vi.restoreAllMocks();
});

it("keeps LoginPage register unchanged when Turnstile is disabled", async () => {
  let sentCodeBody: Record<string, unknown> | null = null;
  installFetchMock((url, init) => {
    const method = init?.method ?? "GET";
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/auth/config")) {
      return jsonResponse({ invite_code_required: false, turnstile_site_key: "" });
    }
    if (url.endsWith("/auth/oauth/providers")) {
      return jsonResponse({ providers: [], email_enabled: true });
    }
    if (url.endsWith("/auth/register/send-code") && method === "POST") {
      sentCodeBody = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      return jsonResponse({ sent: true, cooldown_seconds: 60, expires_in_seconds: 600 });
    }
    return null;
  });

  renderWithProviders(<LoginPage />);
  await waitFor(() => expect(screen.getByTestId("login-mode-toggle")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId("login-mode-toggle"));
  await waitFor(() => expect(screen.getByTestId("login-verification-code")).toBeInTheDocument());

  expect(screen.queryByTestId("turnstile-widget")).toBeNull();
  expect(document.querySelector('script[data-ovo-turnstile="1"]')).toBeNull();

  fireEvent.change(screen.getByTestId("login-email"), { target: { value: "a@example.com" } });
  fireEvent.click(screen.getByTestId("login-send-code"));
  await waitFor(() => expect(screen.getByTestId("login-code-sent")).toBeInTheDocument());
  expect(sentCodeBody).toEqual({ email: "a@example.com" });
});

it("keeps /forgot-password unchanged when Turnstile is disabled", async () => {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/auth/config")) {
      return jsonResponse({ invite_code_required: false, turnstile_site_key: "" });
    }
    return null;
  });
  renderWithProviders(
    <MemoryRouter initialEntries={["/forgot-password"]}>
      <ResetPasswordPage />
    </MemoryRouter>,
  );
  await waitFor(() => expect(screen.getByTestId("forgot-email")).toBeInTheDocument());
  expect(screen.queryByTestId("turnstile-widget")).toBeNull();
  expect(document.querySelector('script[data-ovo-turnstile="1"]')).toBeNull();
});

it("never renders Turnstile on the /reset-password view", async () => {
  installTurnstileMock();
  const { callsTo } = installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/auth/config")) {
      return jsonResponse({ invite_code_required: false, turnstile_site_key: SITE_KEY });
    }
    return null;
  });
  renderWithProviders(
    <MemoryRouter initialEntries={["/reset-password?token=abc"]}>
      <ResetPasswordPage />
    </MemoryRouter>,
  );
  await waitFor(() => expect(screen.getByTestId("reset-password")).toBeInTheDocument());
  expect(screen.queryByTestId("turnstile-widget")).toBeNull();
  expect(callsTo("/auth/config")).toHaveLength(0);
  expect(renderCalls).toHaveLength(0);
});

it("passes Turnstile tokens on send-code then register and resets after submit", async () => {
  installTurnstileMock();
  let sentCodeBody: Record<string, unknown> | null = null;
  let registerBody: Record<string, unknown> | null = null;
  installFetchMock((url, init) => {
    const method = init?.method ?? "GET";
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/auth/config")) {
      return jsonResponse({ invite_code_required: false, turnstile_site_key: SITE_KEY });
    }
    if (url.endsWith("/auth/oauth/providers")) {
      return jsonResponse({ providers: [], email_enabled: true });
    }
    if (url.endsWith("/auth/register/send-code") && method === "POST") {
      sentCodeBody = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      return jsonResponse({ sent: true, cooldown_seconds: 60, expires_in_seconds: 600 });
    }
    if (url.endsWith("/auth/register") && method === "POST") {
      registerBody = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      return jsonResponse(
        { access_token: "tok", user: { ...TEST_USER, email_verified: true } },
        201,
      );
    }
    return null;
  });

  renderWithProviders(<LoginPage />);
  await waitFor(() => expect(screen.getByTestId("login-mode-toggle")).toBeInTheDocument());
  // Login mode must not render Turnstile at all.
  expect(screen.queryByTestId("turnstile-widget")).toBeNull();
  fireEvent.click(screen.getByTestId("login-mode-toggle"));

  await waitFor(() => expect(renderCalls).toHaveLength(1));
  expect(renderCalls[0].options.sitekey).toBe(SITE_KEY);
  expect(renderCalls[0].options.action).toBe("send_register_code");

  fireEvent.change(screen.getByTestId("login-email"), { target: { value: "ts@example.com" } });
  expect(screen.getByTestId("login-send-code")).toBeDisabled();
  expect(screen.getByTestId("turnstile-required-hint")).toBeInTheDocument();

  await act(async () => {
    renderCalls[0].options.callback?.("tok-send");
  });
  await waitFor(() => expect(screen.getByTestId("login-send-code")).not.toBeDisabled());
  fireEvent.click(screen.getByTestId("login-send-code"));
  await waitFor(() => expect(screen.getByTestId("login-code-sent")).toBeInTheDocument());
  expect(sentCodeBody).toEqual({ email: "ts@example.com", turnstile_token: "tok-send" });

  // After the OTP was sent the widget switches to the register action.
  await waitFor(() => expect(renderCalls).toHaveLength(2));
  expect(renderCalls[1].options.action).toBe("register");
  expect(removeMock).toHaveBeenCalledWith("widget-1");

  fireEvent.change(screen.getByTestId("login-verification-code"), {
    target: { value: "123456" },
  });
  fireEvent.change(screen.getByTestId("login-password"), {
    target: { value: "ValidPass123!" },
  });
  fireEvent.change(screen.getByTestId("login-display-name"), { target: { value: "Alice" } });
  expect(screen.getByTestId("login-submit")).toBeDisabled();

  await act(async () => {
    renderCalls[1].options.callback?.("tok-register");
  });
  await waitFor(() => expect(screen.getByTestId("login-submit")).not.toBeDisabled());
  fireEvent.click(screen.getByTestId("login-submit"));

  await waitFor(() =>
    expect(registerBody).toEqual({
      email: "ts@example.com",
      password: "ValidPass123!",
      display_name: "Alice",
      verification_code: "123456",
      turnstile_token: "tok-register",
    }),
  );
  await waitFor(() => expect(resetMock).toHaveBeenCalledWith("widget-2"));
});

it("shows a retry path when Turnstile errors and recovers", async () => {
  installTurnstileMock();
  renderWithProviders(
    <TurnstileWidget siteKey={SITE_KEY} action="register" onToken={() => undefined} />,
  );
  await waitFor(() => expect(renderCalls).toHaveLength(1));

  await act(async () => {
    renderCalls[0].options["error-callback"]?.();
  });
  expect(screen.getByTestId("turnstile-widget-error")).toBeInTheDocument();
  expect(screen.getByText("Human verification failed. Please click retry.")).toBeInTheDocument();

  fireEvent.click(screen.getByTestId("turnstile-widget-retry"));
  await waitFor(() => expect(renderCalls).toHaveLength(2));
  expect(screen.queryByTestId("turnstile-widget-error")).toBeNull();
  expect(removeMock).toHaveBeenCalledWith("widget-1");
});

it("passes Turnstile token on forgot-password and resets after a failed attempt", async () => {
  installTurnstileMock();
  const forgotBodies: Record<string, unknown>[] = [];
  let attempts = 0;
  installFetchMock((url, init) => {
    const method = init?.method ?? "GET";
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/auth/config")) {
      return jsonResponse({ invite_code_required: false, turnstile_site_key: SITE_KEY });
    }
    if (url.endsWith("/auth/forgot-password") && method === "POST") {
      forgotBodies.push(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>);
      attempts += 1;
      if (attempts === 1) {
        return jsonResponse({ detail: { error: "turnstile_failed" } }, 403);
      }
      return jsonResponse({ ok: true, message: "sent" }, 202);
    }
    return null;
  });

  renderWithProviders(
    <MemoryRouter initialEntries={["/forgot-password"]}>
      <ResetPasswordPage />
    </MemoryRouter>,
  );
  await waitFor(() => expect(renderCalls).toHaveLength(1));
  expect(renderCalls[0].options.action).toBe("forgot_password");

  fireEvent.change(screen.getByTestId("forgot-email"), {
    target: { value: "forgot@example.com" },
  });
  expect(screen.getByTestId("forgot-submit")).toBeDisabled();
  await act(async () => {
    renderCalls[0].options.callback?.("tok-forgot-1");
  });
  await waitFor(() => expect(screen.getByTestId("forgot-submit")).not.toBeDisabled());
  fireEvent.click(screen.getByTestId("forgot-submit"));

  await waitFor(() => expect(screen.getByRole("alert")).toBeInTheDocument());
  expect(forgotBodies[0]).toEqual({
    email: "forgot@example.com",
    turnstile_token: "tok-forgot-1",
  });
  await waitFor(() => expect(resetMock).toHaveBeenCalledWith("widget-1"));

  await act(async () => {
    renderCalls[0].options.callback?.("tok-forgot-2");
  });
  await waitFor(() => expect(screen.getByTestId("forgot-submit")).not.toBeDisabled());
  fireEvent.click(screen.getByTestId("forgot-submit"));
  await waitFor(() => expect(screen.getByTestId("forgot-success")).toBeInTheDocument());
  expect(forgotBodies[1]).toEqual({
    email: "forgot@example.com",
    turnstile_token: "tok-forgot-2",
  });
});

it("renders nothing when no site key is configured", () => {
  const { container } = render(
    <I18nProvider>
      <TurnstileWidget siteKey="" action="register" />
    </I18nProvider>,
  );
  expect(container).toBeEmptyDOMElement();
});
