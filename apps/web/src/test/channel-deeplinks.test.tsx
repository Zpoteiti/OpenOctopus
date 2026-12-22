/**
 * Channel HITL secret fields + dynamic deep links:
 * - ApprovalCard renders the right password fields for ovo_configure_channel.
 * - OrganizationsPage honors ?org=, ?tab=, ?kind= deep links.
 * - SettingsPage honors ?section= (and legacy alias ?tab=) and scrolls the
 *   requested section into view.
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { ApprovalCard } from "../components/ApprovalCard";
import type { Approval } from "../lib/types";
import { I18nProvider } from "../lib/i18n";
import { OrganizationsPage } from "../pages/OrganizationsPage";
import { SettingsPage } from "../pages/SettingsPage";
import {
  installFetchMock,
  jsonResponse,
  renderWithProviders,
  TEAM_A,
  TEAM_B,
  TEAM_PERSONAL,
  TEST_USER,
} from "./helpers";

function secretIds(): string[] {
  const container = screen.getByTestId("approval-secrets");
  return Array.from(container.querySelectorAll("input[type=password]")).map(
    (input) => input.getAttribute("data-testid") ?? "",
  );
}

function renderApproval(kind: string, onDecision?: (...args: unknown[]) => void) {
  const approval: Approval = {
    session_id: "session-1",
    pending: true,
    actions: [
      {
        name: "ovo_configure_channel",
        args: { kind, name: "Test channel", scope: "org" },
      },
    ],
    allowed_decisions: ["approve", "reject"],
  };
  render(
    <I18nProvider>
      <ApprovalCard approval={approval} onDecision={onDecision ?? (() => undefined)} />
    </I18nProvider>,
  );
}

beforeEach(() => {
  localStorage.clear();
  window.history.replaceState({}, "", "/");
});

afterEach(() => {
  window.history.replaceState({}, "", "/");
  vi.restoreAllMocks();
});

it("renders channel secret fields per platform and submits secrets in memory", () => {
  const onDecision = vi.fn();
  renderApproval("discord", onDecision);
  expect(secretIds()).toEqual([
    "approval-secret-bot_token",
    "approval-secret-public_key",
  ]);

  fireEvent.change(screen.getByTestId("approval-secret-bot_token"), {
    target: { value: "dc-token" },
  });
  fireEvent.click(screen.getByTestId("decision-approve"));
  expect(onDecision).toHaveBeenCalledWith("approve", undefined, {
    bot_token: "dc-token",
  });
});

it.each([
  ["telegram", ["approval-secret-bot_token", "approval-secret-secret_token"]],
  [
    "slack",
    ["approval-secret-bot_token", "approval-secret-signing_secret"],
  ],
  [
    "wecom",
    [
      "approval-secret-corp_id",
      "approval-secret-agent_id",
      "approval-secret-secret",
      "approval-secret-token",
      "approval-secret-encoding_aes_key",
    ],
  ],
])("renders the expected secret fields for %s", (kind, expected) => {
  renderApproval(kind);
  expect(secretIds()).toEqual(expected);
});

it("renders no secret form for personal WeChat (QR pairing)", () => {
  renderApproval("wechat");
  expect(screen.queryByTestId("approval-secrets")).not.toBeInTheDocument();
});

function installOrgMocks() {
  return installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL, TEAM_A, TEAM_B]);
    if (url.endsWith(`/teams/${TEAM_A.id}`)) return jsonResponse(TEAM_A);
    if (url.endsWith(`/teams/${TEAM_B.id}`)) return jsonResponse(TEAM_B);
    if (url.endsWith(`/teams/${TEAM_A.id}/members`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_B.id}/members`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_A.id}/invites`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_B.id}/invites`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_A.id}/groups`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_B.id}/groups`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_A.id}/model-connections`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_B.id}/model-connections`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_A.id}/channels/connections`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_B.id}/channels/connections`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_A.id}/devices`)) return jsonResponse([]);
    if (url.endsWith(`/teams/${TEAM_B.id}/devices`)) return jsonResponse([]);
    if (url.endsWith("/workspaces")) return jsonResponse([]);
    if (url.endsWith("/models/catalog")) return jsonResponse({ providers: [] });
    return null;
  });
}

it("OrganizationsPage deep link selects ?org=, ?tab= and ?kind=", async () => {
  window.history.replaceState(
    {},
    "",
    "/#/organizations?org=team-b&tab=channels&kind=telegram",
  );
  const mock = installOrgMocks();

  renderWithProviders(<OrganizationsPage />);

  await waitFor(() =>
    expect(screen.getByTestId("channels-kind-select")).toBeInTheDocument(),
  );
  expect(screen.getByTestId("channels-kind-select")).toHaveValue("telegram");
  expect(screen.getByTestId("channels-telegram-bot-token")).toBeInTheDocument();
  await waitFor(() =>
    expect(
      mock.callsTo(`/teams/${TEAM_B.id}/channels/connections`).length,
    ).toBeGreaterThan(0),
  );
});

it("OrganizationsPage deep link resolves ?org= by slug and ?tab=models", async () => {
  window.history.replaceState({}, "", "/#/organizations?org=beta&tab=models");
  const mock = installOrgMocks();

  renderWithProviders(<OrganizationsPage />);

  await waitFor(() =>
    expect(screen.getByTestId("orgs-models-tab")).toBeInTheDocument(),
  );
  expect(screen.queryByTestId("orgs-members-section")).toBeNull();
  await waitFor(() =>
    expect(
      mock.callsTo(`/teams/${TEAM_B.id}/model-connections`).length,
    ).toBeGreaterThan(0),
  );
});

function installSettingsMocks() {
  installFetchMock((url, init) => {
    const method = init?.method ?? "GET";
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
    if (url.endsWith(`/teams/${TEAM_PERSONAL.id}/channels/connections`)) {
      return jsonResponse([]);
    }
    if (url.endsWith("/me/model-connections")) return jsonResponse([]);
    if (url.endsWith("/models/catalog")) return jsonResponse({ providers: [] });
    if (url.endsWith("/tokens") && method === "POST") return jsonResponse({}, 201);
    if (url.endsWith("/tokens")) return jsonResponse([]);
    return null;
  });
}

it("SettingsPage ?section=channels scrolls the channels section into view", async () => {
  const scrollSpy = vi.fn();
  HTMLElement.prototype.scrollIntoView = scrollSpy;
  window.history.replaceState({}, "", "/#/settings?section=channels");
  installSettingsMocks();

  renderWithProviders(<SettingsPage />);

  await waitFor(() =>
    expect(screen.getByTestId("settings-section-channels")).toBeInTheDocument(),
  );
  await waitFor(() => expect(scrollSpy).toHaveBeenCalled());
  expect(scrollSpy.mock.contexts).toContain(
    screen.getByTestId("settings-section-channels"),
  );
  expect(screen.getByTestId("settings-page")).toHaveAttribute(
    "data-active-section",
    "channels",
  );
});

it("SettingsPage honors legacy ?tab=models as a section alias", async () => {
  const scrollSpy = vi.fn();
  HTMLElement.prototype.scrollIntoView = scrollSpy;
  window.history.replaceState({}, "", "/#/settings?tab=models");
  installSettingsMocks();

  renderWithProviders(<SettingsPage />);

  await waitFor(() =>
    expect(screen.getByTestId("settings-section-models")).toBeInTheDocument(),
  );
  await waitFor(() => expect(scrollSpy).toHaveBeenCalled());
  expect(scrollSpy.mock.contexts).toContain(
    screen.getByTestId("settings-section-models"),
  );
});
