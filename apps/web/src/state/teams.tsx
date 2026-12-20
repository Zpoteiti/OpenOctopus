/**
 * Teams state + the左上角 Team Switcher model: every team the caller belongs
 * to (including the auto-created Personal Space), the ACTIVE team, create /
 * join-by-invite, and persistence of the active choice.
 */

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";

import { api } from "../lib/api";
import type { Team } from "../lib/types";
import { useAuth } from "./auth";

const ACTIVE_TEAM_KEY = "ovo-active-team";

interface TeamsContextValue {
  teams: Team[];
  activeTeam: Team | null;
  loading: boolean;
  error: string | null;
  selectTeam: (teamId: string) => void;
  createTeam: (name: string, slug?: string) => Promise<Team>;
  joinTeam: (code: string) => Promise<Team>;
  refresh: () => Promise<void>;
}

const TeamsContext = createContext<TeamsContextValue | null>(null);

export function TeamsProvider({ children }: { children: ReactNode }) {
  const { user, loading: authLoading } = useAuth();
  const [teams, setTeams] = useState<Team[]>([]);
  const [activeTeamId, setActiveTeamId] = useState<string | null>(
    localStorage.getItem(ACTIVE_TEAM_KEY),
  );
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    if (!user) return;
    setLoading(true);
    setError(null);
    try {
      // The personal space is auto-created at registration; listing teams
      // includes it (is_personal=true). Defensive: a malformed payload must
      // never crash the provider.
      const list = await api.listTeams();
      const safeList = Array.isArray(list) ? list : [];
      setTeams(safeList);
      setActiveTeamId((current) => {
        if (current && safeList.some((team) => team.id === current)) return current;
        const personal = safeList.find((team) => team.is_personal);
        const fallback = personal?.id ?? safeList[0]?.id ?? null;
        if (fallback) localStorage.setItem(ACTIVE_TEAM_KEY, fallback);
        return fallback;
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, [user]);

  // QA P1-3: distinguish "auth still loading" (user === null transiently) from
  // "logged out". Only a CONFIRMED logout clears the persisted team choice —
  // during the loading window the localStorage-backed activeTeamId survives,
  // so a full page reload never resets the team back to Personal Space.
  useEffect(() => {
    if (user) {
      void refresh();
    } else if (!authLoading) {
      setTeams([]);
      setActiveTeamId(null);
    }
  }, [user, authLoading, refresh]);

  const selectTeam = useCallback((teamId: string) => {
    setActiveTeamId(teamId);
    localStorage.setItem(ACTIVE_TEAM_KEY, teamId);
  }, []);

  const createTeam = useCallback(
    async (name: string, slug?: string): Promise<Team> => {
      const team = await api.createTeam(slug ? { name, slug } : { name });
      setTeams((current) => [...current, team]);
      selectTeam(team.id);
      return team;
    },
    [selectTeam],
  );

  const joinTeam = useCallback(
    async (code: string): Promise<Team> => {
      const team = await api.joinTeam(code);
      await refresh();
      selectTeam(team.id);
      return team;
    },
    [refresh, selectTeam],
  );

  const activeTeam = useMemo(
    () => teams.find((team) => team.id === activeTeamId) ?? null,
    [teams, activeTeamId],
  );

  const value = useMemo(
    () => ({ teams, activeTeam, loading, error, selectTeam, createTeam, joinTeam, refresh }),
    [teams, activeTeam, loading, error, selectTeam, createTeam, joinTeam, refresh],
  );
  return <TeamsContext.Provider value={value}>{children}</TeamsContext.Provider>;
}

export function useTeams(): TeamsContextValue {
  const context = useContext(TeamsContext);
  if (!context) throw new Error("useTeams must be used inside <TeamsProvider>");
  return context;
}