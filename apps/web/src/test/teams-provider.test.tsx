/**
 * QA P1-3 regression: a full page reload must NOT reset the active team.
 *
 * The old bug: during the auth-loading window `user === null` took the
 * "logged out" branch, wiping the persisted selection; the subsequent refresh
 * then fell back to Personal Space and overwrote localStorage. The fix
 * distinguishes auth `loading` from a confirmed logout.
 */

import { screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it } from "vitest";

import { useTeams } from "../state/teams";
import {
  installFetchMock,
  jsonResponse,
  renderWithProviders,
  TEAM_A,
  TEAM_B,
  TEAM_PERSONAL,
  TEST_USER,
} from "./helpers";

function ActiveTeamProbe() {
  const { activeTeam, teams } = useTeams();
  return (
    <div>
      <span data-testid="probe-active">{activeTeam?.id ?? "none"}</span>
      <span data-testid="probe-count">{teams.length}</span>
    </div>
  );
}

beforeEach(() => {
  localStorage.clear();
});

it("keeps the persisted active team across the auth-loading window (QA P1-3)", async () => {
  // Simulate a reload: a token AND a persisted team selection exist.
  localStorage.setItem("ovo-token", "test-token");
  localStorage.setItem("ovo-active-team", TEAM_B.id);

  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL, TEAM_A, TEAM_B]);
    return null;
  });

  renderWithProviders(<ActiveTeamProbe />);

  // The active team stays TEAM_B — never reset to Personal Space.
  await waitFor(() => expect(screen.getByTestId("probe-active").textContent).toBe(TEAM_B.id));
  expect(screen.getByTestId("probe-count").textContent).toBe("3");
  expect(localStorage.getItem("ovo-active-team")).toBe(TEAM_B.id);
});

it("falls back to Personal Space only when nothing is persisted", async () => {
  localStorage.setItem("ovo-token", "test-token");
  localStorage.removeItem("ovo-active-team");

  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL, TEAM_A]);
    return null;
  });

  renderWithProviders(<ActiveTeamProbe />);

  await waitFor(() => expect(screen.getByTestId("probe-active").textContent).toBe(TEAM_PERSONAL.id));
  expect(localStorage.getItem("ovo-active-team")).toBe(TEAM_PERSONAL.id);
});

it("a persisted team that no longer exists falls back gracefully", async () => {
  localStorage.setItem("ovo-token", "test-token");
  localStorage.setItem("ovo-active-team", "team-deleted");

  installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL, TEAM_A]);
    return null;
  });

  renderWithProviders(<ActiveTeamProbe />);

  await waitFor(() => expect(screen.getByTestId("probe-active").textContent).toBe(TEAM_PERSONAL.id));
  expect(localStorage.getItem("ovo-active-team")).toBe(TEAM_PERSONAL.id);
});