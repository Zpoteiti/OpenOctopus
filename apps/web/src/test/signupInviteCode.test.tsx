/**
 * Invite-only signup gate on the register view:
 * - GET /auth/config => invite_code_required=true shows the invite input.
 * - Invite code is sent on both send-code and register requests.
 * - Config fetch failures fall back to open signup (input hidden).
 */

import { fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it } from "vitest";

import { LoginPage } from "../pages/LoginPage";
import { installFetchMock, jsonResponse, renderWithProviders, TEST_USER } from "./helpers";

beforeEach(() => {
  localStorage.clear();
  localStorage.setItem("ovo-locale", "en");
});

it("shows the invite code field and sends it on send-code and register", async () => {
  let sentCodeBody: Record<string, unknown> | null = null;
  let registerBody: Record<string, unknown> | null = null;

  installFetchMock((url, init) => {
    const method = init?.method ?? "GET";
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/auth/config")) return jsonResponse({ invite_code_required: true });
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

  fireEvent.click(screen.getByTestId("login-mode-toggle"));
  await waitFor(() => expect(screen.getByTestId("login-invite-code")).toBeInTheDocument());
  await waitFor(() =>
    expect(screen.getByTestId("login-verification-code")).toBeInTheDocument(),
  );

  fireEvent.change(screen.getByTestId("login-invite-code"), {
    target: { value: "  INVITE-123  " },
  });
  fireEvent.change(screen.getByTestId("login-email"), {
    target: { value: "invitee@example.com" },
  });
  fireEvent.click(screen.getByTestId("login-send-code"));
  await waitFor(() => expect(screen.getByTestId("login-code-sent")).toBeInTheDocument());
  expect(sentCodeBody).toEqual({
    email: "invitee@example.com",
    invite_code: "INVITE-123",
  });

  fireEvent.change(screen.getByTestId("login-verification-code"), {
    target: { value: "123456" },
  });
  fireEvent.change(screen.getByTestId("login-password"), {
    target: { value: "ValidPass123!" },
  });
  fireEvent.change(screen.getByTestId("login-display-name"), { target: { value: "Alice" } });
  fireEvent.click(screen.getByTestId("login-submit"));

  await waitFor(() =>
    expect(registerBody).toEqual({
      email: "invitee@example.com",
      password: "ValidPass123!",
      display_name: "Alice",
      verification_code: "123456",
      invite_code: "INVITE-123",
    }),
  );
});

it("hides the invite code field when the auth config request fails", async () => {
  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/auth/config")) return jsonResponse({ detail: "boom" }, 500);
    if (url.endsWith("/auth/oauth/providers")) {
      return jsonResponse({ providers: [], email_enabled: false });
    }
    return null;
  });

  renderWithProviders(<LoginPage />);
  await waitFor(() => expect(screen.getByTestId("login-mode-toggle")).toBeInTheDocument());

  fireEvent.click(screen.getByTestId("login-mode-toggle"));
  await waitFor(() => expect(screen.getByTestId("login-display-name")).toBeInTheDocument());
  expect(screen.queryByTestId("login-invite-code")).toBeNull();
});
