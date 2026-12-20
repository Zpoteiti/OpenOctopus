/**
 * Top-left Team Switcher: Personal Space / team switching, team creation and
 * invite-code redemption (join), all in one dropdown.
 */

import { useState } from "react";

import { useI18n } from "../lib/i18n";
import { useTeams } from "../state/teams";

export function TeamSwitcher() {
  const { t } = useI18n();
  const { teams, activeTeam, selectTeam, createTeam, joinTeam } = useTeams();
  const [open, setOpen] = useState(false);
  const [mode, setMode] = useState<"teams" | "create" | "join">("teams");
  const [teamName, setTeamName] = useState("");
  const [inviteCode, setInviteCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const personal = teams.filter((team) => team.is_personal);
  const groups = teams.filter((team) => !team.is_personal);

  const submitCreate = async () => {
    if (!teamName.trim()) return;
    setBusy(true);
    setError(null);
    try {
      await createTeam(teamName.trim());
      setTeamName("");
      setMode("teams");
      setOpen(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const submitJoin = async () => {
    if (!inviteCode.trim()) return;
    setBusy(true);
    setError(null);
    try {
      await joinTeam(inviteCode.trim());
      setInviteCode("");
      setMode("teams");
      setOpen(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="relative" data-testid="team-switcher">
      <button
        type="button"
        data-testid="team-switcher-button"
        onClick={() => setOpen((current) => !current)}
        className="flex items-center gap-2 rounded-lg bg-white px-3 py-1.5 text-sm font-medium text-slate-700 shadow-sm dark:bg-slate-800 dark:text-slate-200"
      >
        <span
          data-testid="active-team-name"
          className="max-w-[120px] truncate sm:max-w-[220px]"
        >
          {activeTeam?.name ?? t("teams.switch")}
        </span>
        <span className="text-xs text-slate-400">▾</span>
      </button>

      {open && (
        <div
          data-testid="team-switcher-menu"
          className="absolute left-0 top-full z-20 mt-1 w-72 rounded-xl border border-slate-200 bg-white p-2 shadow-lg dark:border-slate-700 dark:bg-slate-900"
        >
          {mode === "teams" && (
            <>
              <div className="px-2 py-1 text-xs font-semibold uppercase text-slate-400">
                {t("teams.switch")}
              </div>
              <div className="max-h-48 overflow-auto">
                {personal.map((team) => (
                  <TeamOption
                    key={team.id}
                    name={`${team.name} (${t("teams.personalSpace")})`}
                    active={activeTeam?.id === team.id}
                    onClick={() => {
                      selectTeam(team.id);
                      setOpen(false);
                    }}
                  />
                ))}
                {groups.map((team) => (
                  <TeamOption
                    key={team.id}
                    name={team.name}
                    active={activeTeam?.id === team.id}
                    onClick={() => {
                      selectTeam(team.id);
                      setOpen(false);
                    }}
                  />
                ))}
              </div>
              <div className="mt-1 flex gap-1 border-t border-slate-200 pt-2 dark:border-slate-700">
                <button
                  type="button"
                  data-testid="team-create-toggle"
                  onClick={() => setMode("create")}
                  className="flex-1 rounded bg-brand-600 px-2 py-1 text-xs text-white hover:bg-brand-700"
                >
                  {t("teams.create")}
                </button>
                <button
                  type="button"
                  data-testid="team-join-toggle"
                  onClick={() => setMode("join")}
                  className="flex-1 rounded bg-slate-100 px-2 py-1 text-xs text-slate-700 hover:bg-slate-200 dark:bg-slate-800 dark:text-slate-200"
                >
                  {t("teams.join")}
                </button>
              </div>
            </>
          )}

          {mode === "create" && (
            <div className="space-y-2 p-2">
              <input
                data-testid="team-name-input"
                value={teamName}
                onChange={(event) => setTeamName(event.target.value)}
                placeholder={t("teams.name")}
                className="w-full rounded border border-slate-300 p-1.5 text-sm dark:border-slate-600 dark:bg-slate-800"
              />
              {error && <div className="text-xs text-rose-600">{error}</div>}
              <div className="flex gap-1">
                <button
                  type="button"
                  data-testid="team-create-submit"
                  disabled={busy}
                  onClick={() => void submitCreate()}
                  className="flex-1 rounded bg-brand-600 px-2 py-1 text-xs text-white disabled:opacity-50"
                >
                  {t("common.save")}
                </button>
                <button
                  type="button"
                  onClick={() => setMode("teams")}
                  className="rounded px-2 py-1 text-xs text-slate-500"
                >
                  {t("common.cancel")}
                </button>
              </div>
            </div>
          )}

          {mode === "join" && (
            <div className="space-y-2 p-2">
              <p className="text-xs text-slate-500">{t("teams.redeemInvite")}</p>
              <input
                data-testid="invite-code-input"
                value={inviteCode}
                onChange={(event) => setInviteCode(event.target.value)}
                placeholder={t("teams.inviteCode")}
                className="w-full rounded border border-slate-300 p-1.5 text-sm dark:border-slate-600 dark:bg-slate-800"
              />
              {error && <div className="text-xs text-rose-600">{error}</div>}
              <div className="flex gap-1">
                <button
                  type="button"
                  data-testid="team-join-submit"
                  disabled={busy}
                  onClick={() => void submitJoin()}
                  className="flex-1 rounded bg-brand-600 px-2 py-1 text-xs text-white disabled:opacity-50"
                >
                  {t("teams.join")}
                </button>
                <button
                  type="button"
                  onClick={() => setMode("teams")}
                  className="rounded px-2 py-1 text-xs text-slate-500"
                >
                  {t("common.cancel")}
                </button>
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function TeamOption({
  name,
  active,
  onClick,
}: {
  name: string;
  active: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      data-testid={`team-option-${name}`}
      className={
        active
          ? "flex w-full items-center gap-2 rounded bg-brand-50 px-2 py-1.5 text-left text-sm font-medium text-brand-800 dark:bg-brand-900 dark:text-brand-100"
          : "flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-sm text-slate-700 hover:bg-slate-100 dark:text-slate-200 dark:hover:bg-slate-800"
      }
    >
      <span
        className={
          active ? "h-2 w-2 rounded-full bg-brand-600" : "h-2 w-2 rounded-full bg-slate-300"
        }
      />
      {name}
    </button>
  );
}