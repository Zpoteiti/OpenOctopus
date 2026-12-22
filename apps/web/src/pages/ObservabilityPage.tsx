/**
 * Usage — personal spend (self_funded / org_funded / trial) + org spend
 * overview, activity heatmap, summary cards, and recent usage ledger table.
 *
 * Backend `audit_logs` remains active for security/compliance queries, and
 * Langfuse stays backend-only as the operator tracing channel.
 */

import { useCallback, useEffect, useState } from "react";

import { ModalDialog } from "../components/ModalDialog";
import { UsageOverviewCard } from "../components/UsageOverviewCard";
import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import type {
  OrgMemberUsage,
  OrgUsageSummary,
  UsageBucket,
  UsageOverview,
  UserUsageSummary,
} from "../lib/types";
import { useTeams } from "../state/teams";

export function ObservabilityPage() {
  const { t } = useI18n();

  return (
    <div className="h-full overflow-auto" data-testid="observability-page">
      <div className="mx-auto w-full max-w-5xl px-4 py-5">
        <h2 className="mb-3 text-base font-semibold" style={{ color: "var(--ink-primary)" }}>
          {t("observability.title")}
        </h2>
        <UsageTab />
      </div>
    </div>
  );
}

function formatUsd(value: number): string {
  return `$${value.toFixed(value >= 1 ? 2 : 4)}`;
}

function UsageTab() {
  const { t } = useI18n();
  const { teams, activeTeam } = useTeams();
  const orgs = teams.filter((team) => !team.is_personal);
  const [scopeKey, setScopeKey] = useState<string>("me");
  const [mine, setMine] = useState<UserUsageSummary | null>(null);
  const [org, setOrg] = useState<OrgUsageSummary | null>(null);
  const [orgMembers, setOrgMembers] = useState<OrgMemberUsage[]>([]);
  const [drillMember, setDrillMember] = useState<OrgMemberUsage | null>(null);
  const [error, setError] = useState<string | null>(null);

  const selectedOrg =
    scopeKey === "me"
      ? null
      : orgs.find((team) => team.id === scopeKey) ??
        (activeTeam && !activeTeam.is_personal ? activeTeam : null);

  const load = useCallback(async () => {
    setError(null);
    try {
      setMine(await api.getMyUsage(30));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
    const targetOrg = selectedOrg ?? (activeTeam && !activeTeam.is_personal ? activeTeam : null);
    if (!targetOrg) {
      setOrg(null);
      setOrgMembers([]);
      return;
    }
    try {
      setOrg(await api.getOrgUsage(targetOrg.id, 30));
    } catch {
      setOrg(null);
    }
  }, [activeTeam, selectedOrg]);

  useEffect(() => {
    void load();
  }, [load]);

  const handleOrgOverviewData = useCallback((overview: UsageOverview) => {
    setOrgMembers(Array.isArray(overview.members) ? overview.members : []);
  }, []);

  const card = (label: string, bucket: UsageBucket | null, testid: string) => (
    <div className="ovo-panel px-4 py-3" data-testid={testid}>
      <div className="text-[11px] font-semibold" style={{ color: "var(--ink-muted)" }}>
        {label}
      </div>
      <div className="mt-1 text-lg font-semibold" style={{ color: "var(--ink-primary)" }}>
        {bucket ? formatUsd(bucket.estimated_cost_usd) : "—"}
      </div>
      <div className="mt-0.5 text-[11px]" style={{ color: "var(--ink-secondary)" }}>
        {bucket
          ? `${t("usage.calls")}: ${bucket.calls} · ${t("usage.tokens")}: ${bucket.total_tokens}`
          : t("usage.empty")}
      </div>
    </div>
  );

  return (
    <div data-testid="usage-tab-body">
      {error && (
        <div className="mb-3 text-xs" style={{ color: "var(--danger)" }}>
          {error}
        </div>
      )}

      {/* Scope pills: Personal | joined orgs */}
      {orgs.length > 0 && (
        <div className="mb-3 flex flex-wrap gap-1" role="group" aria-label={t("observability.usage")}>
          <button
            type="button"
            data-testid="usage-scope-me"
            aria-pressed={scopeKey === "me"}
            onClick={() => {
              setScopeKey("me");
              setOrgMembers([]);
            }}
            className="ovo-btn text-xs"
            style={
              scopeKey === "me"
                ? { backgroundColor: "var(--accent-soft)", borderColor: "var(--accent)", color: "var(--accent-ink)" }
                : undefined
            }
          >
            {t("usage.scope.personal")}
          </button>
          {orgs.map((team) => (
            <button
              key={team.id}
              type="button"
              data-testid={`usage-scope-org-${team.id}`}
              aria-pressed={scopeKey === team.id}
              onClick={() => setScopeKey(team.id)}
              className="ovo-btn text-xs"
              style={
                scopeKey === team.id
                  ? { backgroundColor: "var(--accent-soft)", borderColor: "var(--accent)", color: "var(--accent-ink)" }
                  : undefined
              }
            >
              {team.name}
            </button>
          ))}
        </div>
      )}

      {/* Overview / Models + 26-week activity heatmap */}
      <div className="mb-4">
        <UsageOverviewCard
          scope={selectedOrg ? "org" : "me"}
          teamId={selectedOrg?.id ?? null}
          onData={selectedOrg ? handleOrgOverviewData : undefined}
        />
      </div>

      {selectedOrg ? (
        <>
          <div className="mb-2 text-[11px]" style={{ color: "var(--ink-muted)" }}>
            {t("usage.orgBilledOnly")}
          </div>
          {org && card(t("usage.orgTotal"), org.total, "usage-org-total")}
          <div className="mt-4">
            <div className="mb-1.5 text-xs font-semibold" style={{ color: "var(--ink-secondary)" }}>
              {t("usage.members")}
            </div>
            <div className="ovo-panel divide-y" style={{ borderColor: "var(--border)" }}>
              {orgMembers.map((member) => (
                <button
                  key={member.user_id}
                  type="button"
                  data-testid={`org-usage-member-${member.user_id}`}
                  onClick={() => setDrillMember(member)}
                  className="flex w-full items-center justify-between gap-2 px-3.5 py-2.5 text-left text-xs transition-colors hover:bg-black/5"
                  style={{ borderColor: "var(--border)" }}
                >
                  <span className="flex min-w-0 items-center gap-2">
                    <span className="truncate font-medium" style={{ color: "var(--ink-primary)" }}>
                      {member.display_name}
                    </span>
                    <span className="ovo-badge">{member.role}</span>
                  </span>
                  <span className="shrink-0" style={{ color: "var(--ink-secondary)" }}>
                    {member.calls} · {member.total_tokens} tok · {formatUsd(member.estimated_cost_usd)}
                  </span>
                </button>
              ))}
              {orgMembers.length === 0 && (
                <div className="px-3.5 py-4 text-center text-xs" style={{ color: "var(--ink-muted)" }}>
                  {t("usage.empty")}
                </div>
              )}
            </div>
          </div>
        </>
      ) : (
        <>
          <div className="grid gap-2.5 sm:grid-cols-3">
            {card(t("usage.selfFunded"), mine?.self_funded ?? null, "usage-self-funded")}
            {card(t("usage.orgFunded"), mine?.org_funded ?? null, "usage-org-funded")}
            {card(t("usage.trial"), mine?.trial ?? null, "usage-trial")}
          </div>
          {org && activeTeam && !activeTeam.is_personal && (
            <div className="mt-2.5">{card(t("usage.orgTotal"), org.total, "usage-org-total")}</div>
          )}

          <div className="mt-4">
            <div className="mb-1.5 text-xs font-semibold" style={{ color: "var(--ink-secondary)" }}>
              {t("usage.recent")}
            </div>
            <div className="ovo-panel overflow-x-auto">
              <table className="w-full text-xs" style={{ borderCollapse: "collapse" }}>
                <thead>
                  <tr style={{ color: "var(--ink-muted)", borderBottom: "1px solid var(--border)" }}>
                    <th className="px-3 py-2 text-left font-medium">{t("usage.providerModel")}</th>
                    <th className="px-3 py-2 text-right font-medium">{t("usage.tokens")}</th>
                    <th className="px-3 py-2 text-right font-medium">{t("usage.cost")}</th>
                    <th className="px-3 py-2 text-right font-medium">{t("usage.time")}</th>
                  </tr>
                </thead>
                <tbody>
                  {(mine?.recent ?? []).map((row) => (
                    <tr
                      key={row.id}
                      data-testid={`usage-row-${row.id}`}
                      style={{ borderBottom: "1px solid var(--border)", color: "var(--ink-secondary)" }}
                    >
                      <td className="px-3 py-1.5 font-mono">
                        {row.provider}/{row.model_name}
                        {row.variant ? ` (${row.variant})` : ""}
                      </td>
                      <td className="px-3 py-1.5 text-right">{row.total_tokens}</td>
                      <td className="px-3 py-1.5 text-right">{formatUsd(row.estimated_cost_usd)}</td>
                      <td className="px-3 py-1.5 text-right">
                        {new Date(row.created_at).toLocaleString()}
                      </td>
                    </tr>
                  ))}
                  {(mine?.recent ?? []).length === 0 && (
                    <tr>
                      <td colSpan={4} className="px-3 py-3 text-center" style={{ color: "var(--ink-muted)" }}>
                        {t("usage.empty")}
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          </div>
        </>
      )}

      <ModalDialog
        open={Boolean(drillMember && selectedOrg)}
        wide
        testId="org-member-usage-dialog"
        title={drillMember ? `${drillMember.display_name} (${drillMember.role})` : ""}
        onClose={() => setDrillMember(null)}
      >
        {drillMember && selectedOrg && (
          <div className="space-y-3">
            <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
              {t("usage.orgBilledOnly")}
            </div>
            <UsageOverviewCard
              scope="org"
              teamId={selectedOrg.id}
              targetUserId={drillMember.user_id}
            />
          </div>
        )}
      </ModalDialog>
    </div>
  );
}