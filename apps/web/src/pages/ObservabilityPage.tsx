/**
 * Usage, Audit & Observability — three tabs:
 *
 * - **Usage**: personal spend (self_funded / org_funded / trial) + org spend
 *   summary cards and the recent usage ledger table.
 * - **Audit log**: self-service timeline (`listMyAudit` / `listTeamAudit`)
 *   with an action-prefix filter and a My/Org scope toggle.
 * - **Langfuse v4**: the single observability channel (copy updated to v4).
 */

import { useCallback, useEffect, useState } from "react";

import { IconUsage } from "../components/Icons";
import { ModalDialog } from "../components/ModalDialog";
import { UsageOverviewCard } from "../components/UsageOverviewCard";
import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import type {
  AuditLogEntry,
  OrgMemberUsage,
  OrgUsageSummary,
  UsageBucket,
  UsageOverview,
  UserUsageSummary,
} from "../lib/types";
import { useTeams } from "../state/teams";

/** Langfuse UI port (deploy/docker-compose.yml publishes 127.0.0.1:3005). */
export const LANGFUSE_ORIGIN = "http://127.0.0.1:3005";

type Tab = "usage" | "audit" | "langfuse";

export function ObservabilityPage() {
  const { t } = useI18n();
  const [tab, setTab] = useState<Tab>("usage");

  const tabButton = (value: Tab, label: string, testid: string) => (
    <button
      type="button"
      role="tab"
      aria-selected={tab === value}
      data-testid={testid}
      onClick={() => setTab(value)}
      className="ovo-btn text-xs"
      style={
        tab === value
          ? { backgroundColor: "var(--accent-soft)", borderColor: "var(--accent)", color: "var(--accent-ink)" }
          : undefined
      }
    >
      {label}
    </button>
  );

  return (
    <div className="h-full overflow-auto" data-testid="observability-page">
      <div className="mx-auto w-full max-w-5xl px-4 py-5">
        <h2 className="mb-3 text-base font-semibold" style={{ color: "var(--ink-primary)" }}>
          {t("observability.title")}
        </h2>
        <div className="mb-4 flex gap-1" role="tablist" aria-label={t("observability.title")}>
          {tabButton("usage", t("observability.usage"), "observability-tab-usage")}
          {tabButton("audit", t("observability.audit"), "observability-tab-audit")}
          {tabButton("langfuse", t("observability.langfuse"), "observability-tab-langfuse")}
        </div>

        {tab === "usage" && <UsageTab />}
        {tab === "audit" && <AuditTab />}
        {tab === "langfuse" && <LangfuseTab />}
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

function AuditTab() {
  const { t } = useI18n();
  const { activeTeam } = useTeams();
  const [scope, setScope] = useState<"mine" | "org">("mine");
  const [prefix, setPrefix] = useState("");
  const [appliedPrefix, setAppliedPrefix] = useState("");
  const [entries, setEntries] = useState<AuditLogEntry[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setError(null);
    try {
      if (scope === "mine") {
        const list = await api.listMyAudit(100, appliedPrefix || undefined);
        setEntries(Array.isArray(list) ? list : []);
      } else {
        if (!activeTeam) {
          setEntries([]);
          return;
        }
        const list = await api.listTeamAudit(activeTeam.id, 100, appliedPrefix || undefined);
        setEntries(Array.isArray(list) ? list : []);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setEntries([]);
    }
  }, [scope, activeTeam, appliedPrefix]);

  useEffect(() => {
    void load();
  }, [load]);

  return (
    <div data-testid="audit-tab-body">
      <div className="mb-3 flex flex-wrap items-end gap-2">
        <div className="flex gap-1" role="group" aria-label={t("observability.audit")}>
          <button
            type="button"
            data-testid="audit-scope-mine"
            aria-pressed={scope === "mine"}
            onClick={() => setScope("mine")}
            className="ovo-btn text-xs"
            style={
              scope === "mine"
                ? { backgroundColor: "var(--accent-soft)", borderColor: "var(--accent)", color: "var(--accent-ink)" }
                : undefined
            }
          >
            {t("audit.mine")}
          </button>
          <button
            type="button"
            data-testid="audit-scope-org"
            aria-pressed={scope === "org"}
            onClick={() => setScope("org")}
            className="ovo-btn text-xs"
            style={
              scope === "org"
                ? { backgroundColor: "var(--accent-soft)", borderColor: "var(--accent)", color: "var(--accent-ink)" }
                : undefined
            }
          >
            {t("audit.org")}
          </button>
        </div>
        <div className="min-w-0 flex-1">
          <label htmlFor="audit-prefix" className="ovo-label">
            {t("audit.prefix")}
          </label>
          <input
            id="audit-prefix"
            data-testid="audit-prefix"
            value={prefix}
            onChange={(event) => setPrefix(event.target.value)}
            className="ovo-input"
          />
        </div>
        <button
          type="button"
          data-testid="audit-apply"
          onClick={() => setAppliedPrefix(prefix.trim())}
          className="ovo-btn text-xs"
        >
          {t("audit.apply")}
        </button>
      </div>

      {error && (
        <div className="mb-2 text-xs" style={{ color: "var(--danger)" }}>
          {error}
        </div>
      )}

      {entries === null ? (
        <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
          {t("common.loading")}
        </div>
      ) : entries.length === 0 ? (
        <div className="ovo-panel px-4 py-6 text-center text-xs" style={{ color: "var(--ink-muted)" }}>
          {t("audit.empty")}
        </div>
      ) : (
        <ol className="space-y-1.5" data-testid="audit-list">
          {entries.map((entry) => (
            <li key={entry.id} data-testid={`audit-entry-${entry.id}`} className="ovo-panel px-3.5 py-2.5">
              <div className="flex flex-wrap items-center gap-2 text-xs">
                <span className="font-mono font-semibold" style={{ color: "var(--accent-ink)" }}>
                  {entry.action}
                </span>
                <span style={{ color: "var(--ink-secondary)" }}>{entry.resource}</span>
                <span className="ml-auto" style={{ color: "var(--ink-muted)" }}>
                  {new Date(entry.created_at).toLocaleString()}
                </span>
              </div>
              {entry.detail && Object.keys(entry.detail).length > 0 && (
                <details className="mt-1">
                  <summary
                    className="cursor-pointer select-none text-[11px]"
                    style={{ color: "var(--ink-muted)" }}
                  >
                    detail
                  </summary>
                  <pre
                    className="mt-1 overflow-x-auto text-[11px]"
                    style={{ color: "var(--code-ink)" }}
                  >
                    {JSON.stringify(entry.detail, null, 2)}
                  </pre>
                </details>
              )}
            </li>
          ))}
        </ol>
      )}
    </div>
  );
}

function LangfuseTab() {
  const { t } = useI18n();
  return (
    <div data-testid="langfuse-tab-body">
      <div className="ovo-panel flex flex-wrap items-center gap-3 px-4 py-4">
        <IconUsage size={20} style={{ color: "var(--accent-ink)" }} />
        <div className="min-w-0 flex-1">
          <div className="text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
            {t("observability.langfuse")} — Langfuse v4
          </div>
          <p className="mt-0.5 text-xs" style={{ color: "var(--ink-secondary)" }}>
            {t("observability.langfuseHint")}
          </p>
        </div>
        <a
          href={LANGFUSE_ORIGIN}
          target="_blank"
          rel="noreferrer"
          data-testid="langfuse-link"
          className="ovo-btn-primary text-xs no-underline"
        >
          {t("observability.open")} ↗
        </a>
      </div>
      <div className="ovo-panel mt-2.5 px-4 py-3 text-xs" style={{ color: "var(--ink-muted)" }}>
        <div className="font-mono">{LANGFUSE_ORIGIN}</div>
        <div className="mt-1">
          Traces, token cost and deepagents-evals all flow through Langfuse v4 —
          no second tracing backend, ever.
        </div>
      </div>
    </div>
  );
}