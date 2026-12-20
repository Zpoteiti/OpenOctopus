/** Team Switcher: switching, creation and invite-code redemption. */

import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it } from "vitest";

import { TeamSwitcher } from "../components/TeamSwitcher";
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

it("switches the active team (personal space / teams) and persists the choice", async () => {
  installFetchMock(
    (url) => {
      if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
      if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL, TEAM_A, TEAM_B]);
      return null;
    },
  );

  renderWithProviders(
    <>
      <TeamSwitcher />
      <ActiveTeamProbe />
    </>,
  );

  // Personal space is the default active team.
  await waitFor(() => expect(screen.getByTestId("probe-active").textContent).toBe("team-personal"));
  expect(screen.getByTestId("probe-count").textContent).toBe("3");

  // Open the switcher and switch to Team Beta.
  fireEvent.click(screen.getByTestId("team-switcher-button"));
  await waitFor(() => expect(screen.getByTestId("team-switcher-menu")).toBeInTheDocument());
  fireEvent.click(screen.getByTestId(`team-option-${TEAM_B.name}`));

  await waitFor(() => expect(screen.getByTestId("probe-active").textContent).toBe("team-b"));
  expect(localStorage.getItem("ovo-active-team")).toBe("team-b");
  expect(screen.getByTestId("active-team-name").textContent).toBe(TEAM_B.name);
});

it("creates a team and makes it active", async () => {
  const created = { ...TEAM_B, id: "team-new", name: "New Team", slug: "new-team" };
  installFetchMock(
    (url, init) => {
      if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
      if (url.endsWith("/teams") && init?.method === "GET") {
        return jsonResponse([TEAM_PERSONAL, TEAM_A]);
      }
      if (url.endsWith("/teams") && init?.method === "POST") return jsonResponse(created, 201);
      return null;
    },
  );

  renderWithProviders(
    <>
      <TeamSwitcher />
      <ActiveTeamProbe />
    </>,
  );

  await waitFor(() => expect(screen.getByTestId("probe-active").textContent).toBe("team-personal"));

  fireEvent.click(screen.getByTestId("team-switcher-button"));
  fireEvent.click(screen.getByTestId("team-create-toggle"));
  fireEvent.change(screen.getByTestId("team-name-input"), { target: { value: "New Team" } });
  await act(async () => {
    fireEvent.click(screen.getByTestId("team-create-submit"));
  });

  await waitFor(() => expect(screen.getByTestId("probe-active").textContent).toBe("team-new"));
  expect(screen.getByTestId("active-team-name").textContent).toBe("New Team");
});

it("redeems an invite code and joins the team", async () => {
  installFetchMock(
    (url, init) => {
      if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
      if (url.endsWith("/teams") && init?.method === "GET") {
        return jsonResponse([TEAM_PERSONAL, TEAM_A, TEAM_B]);
      }
      if (url.endsWith("/teams/join")) return jsonResponse(TEAM_B);
      return null;
    },
  );

  renderWithProviders(
    <>
      <TeamSwitcher />
      <ActiveTeamProbe />
    </>,
  );

  await waitFor(() => expect(screen.getByTestId("probe-active").textContent).toBe("team-personal"));

  fireEvent.click(screen.getByTestId("team-switcher-button"));
  fireEvent.click(screen.getByTestId("team-join-toggle"));
  fireEvent.change(screen.getByTestId("invite-code-input"), { target: { value: "ABCD1234" } });
  await act(async () => {
    fireEvent.click(screen.getByTestId("team-join-submit"));
  });

  await waitFor(() => expect(screen.getByTestId("probe-active").textContent).toBe("team-b"));
  expect(localStorage.getItem("ovo-active-team")).toBe("team-b");
});