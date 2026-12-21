/**
 * Top-left Team Switcher: Personal Space / team switching, team creation and
 * invite-code redemption (join), all in one dropdown.
 */

import { useState } from "react";

import { useI18n } from "../lib/i18n";
import { useTeams } from "../state/teams";
import { IconChevronDown } from "./Icons";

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
        className="flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-[13px] font-medium"
        style={{
          backgroundColor: "var(--bg-subtle)",
          border: "1px solid var(--border)",
          color: "var(--ink-primary)",
        }}
      >
        <span
          data-testid="active-team-name"
          className="max-w-[120px] truncate sm:max-w-[220px]"
        >
          {activeTeam?.name ?? t("teams.switch")}
        </span>
        <IconChevronDown size={13} style={{ color: "var(--ink-muted)" }} />
      </button>

      {open && (
        <div
          data-testid="team-switcher-menu"
          className="absolute left-0 top-full z-20 mt-1.5 w-72 rounded-xl p-2 shadow-xl"
          style={{
            backgroundColor: "var(--bg-surface)",
            border: "1px solid var(--border-strong)",
          }}
        >
          {mode === "teams" && (
            <>
              <div
                className="px-2 py-1 text-[11px] font-semibold"
                style={{ color: "var(--ink-muted)" }}
              >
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
              <div
                className="mt-1.5 flex gap-1.5 pt-2"
                style={{ borderTop: "1px solid var(--border)" }}
              >
                <button
                  type="button"
                  data-testid="team-create-toggle"
                  onClick={() => setMode("create")}
                  className="ovo-btn flex-1 text-xs"
                >
                  {t("teams.create")}
                </button>
                <button
                  type="button"
                  data-testid="team-join-toggle"
                  onClick={() => setMode("join")}
                  className="ovo-btn flex-1 text-xs"
                >
                  {t("teams.join")}
                </button>
              </div>
            </>
          )}

          {mode === "create" && (
            <div className="space-y-2 p-2">
              <label htmlFor="team-name-input" className="ovo-label">
                {t("teams.name")}
              </label>
              <input
                id="team-name-input"
                data-testid="team-name-input"
                value={teamName}
                onChange={(event) => setTeamName(event.target.value)}
                autoComplete="organization"
                className="ovo-input"
              />
              {error && (
                <div className="text-xs" style={{ color: "var(--danger)" }}>
                  {error}
                </div>
              )}
              <div className="flex gap-1.5">
                <button
                  type="button"
                  data-testid="team-create-submit"
                  disabled={busy}
                  onClick={() => void submitCreate()}
                  className="ovo-btn-primary flex-1 text-xs"
                >
                  {t("common.save")}
                </button>
                <button
                  type="button"
                  onClick={() => setMode("teams")}
                  className="ovo-btn-ghost text-xs"
                >
                  {t("common.cancel")}
                </button>
              </div>
            </div>
          )}

          {mode === "join" && (
            <div className="space-y-2 p-2">
              <p className="text-xs" style={{ color: "var(--ink-secondary)" }}>
                {t("teams.redeemInvite")}
              </p>
              <label htmlFor="invite-code-input" className="ovo-label">
                {t("teams.inviteCode")}
              </label>
              <input
                id="invite-code-input"
                data-testid="invite-code-input"
                value={inviteCode}
                onChange={(event) => setInviteCode(event.target.value)}
                autoComplete="off"
                className="ovo-input font-mono"
              />
              {error && (
                <div className="text-xs" style={{ color: "var(--danger)" }}>
                  {error}
                </div>
              )}
              <div className="flex gap-1.5">
                <button
                  type="button"
                  data-testid="team-join-submit"
                  disabled={busy}
                  onClick={() => void submitJoin()}
                  className="ovo-btn-primary flex-1 text-xs"
                >
                  {t("teams.join")}
                </button>
                <button
                  type="button"
                  onClick={() => setMode("teams")}
                  className="ovo-btn-ghost text-xs"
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
      className="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left text-[13px]"
      style={
        active
          ? {
              backgroundColor: "var(--accent-soft)",
              color: "var(--accent-ink)",
              fontWeight: 600,
            }
          : { color: "var(--ink-secondary)" }
      }
    >
      <span
        className="h-1.5 w-1.5 rounded-full"
        style={{ backgroundColor: active ? "var(--accent)" : "var(--ink-muted)" }}
      />
      <span className="truncate">{name}</span>
    </button>
  );
}