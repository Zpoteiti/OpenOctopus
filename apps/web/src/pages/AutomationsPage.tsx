/**
 * Automations page (v2.1):
 *
 * - **Alarm-clock schedule builder** for cron jobs: task prompt +
 *   `<input type="time">` + Mon–Sun pill toggles generating a LIVE
 *   human-readable summary ("Every Mon–Fri at 09:00"), with a muted advanced
 *   cron input behind `<details>` (the `job-cron` testid is preserved).
 * - Existing jobs show a human-readable schedule summary alongside the raw
 *   cron badge.
 * - **External triggers (webhooks)**: a plain one-sentence intro + the
 *   primary CTA "Ask OvO to set this up in Chat" (navigates to
 *   /chat?prompt=…) plus a collapsible "Manual setup (for developers)"
 *   `<details>` containing the classic webhook create form & list.
 */

import { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";

import { ApprovalCard } from "../components/ApprovalCard";
import { IconCheck, IconCopy } from "../components/Icons";
import { ModelPicker } from "../components/ModelPicker";
import { parseWorkTrace, WorkTraceCard } from "../components/WorkTraceCard";
import { api, AUTOMATIONS_UNREAD_EVENT } from "../lib/api";
import { useI18n } from "../lib/i18n";
import { renderMarkdown } from "../lib/markdown";
import { buildModelPickerGroups } from "../lib/modelPicker";
import type {
  Approval,
  AutomationJob,
  AutomationRun,
  AvailableModelsResponse,
  ModelCatalogProvider,
  PermissionMode,
  Webhook,
} from "../lib/types";
import { useTeams } from "../state/teams";

const PERMISSION_MODES: PermissionMode[] = ["read_only", "request_review", "turbo"];

function runTimestamp(run: AutomationRun): string {
  return run.finished_at ?? run.started_at ?? run.queued_at ?? "";
}

function isUnreadRun(run: AutomationRun): boolean {
  const detail = run.detail;
  return Boolean(detail) && detail?.no_action !== true && !detail?.read_at;
}

function runStatusStyle(status: string): Record<string, string> {
  if (status === "succeeded") return { backgroundColor: "var(--ok-soft)", color: "var(--ok)" };
  if (status === "failed") return { backgroundColor: "var(--danger-soft)", color: "var(--danger)" };
  if (status === "dead_lettered") return { backgroundColor: "var(--warn-soft)", color: "var(--warn)" };
  return { color: "var(--ink-muted)" };
}

function RunHistoryItem({
  run,
  approving,
  t,
  onApprove,
}: {
  run: AutomationRun;
  approving: boolean;
  t: (key: string) => string;
  onApprove: (
    run: AutomationRun,
    decision: string,
    message?: string,
    secrets?: Record<string, string>,
  ) => Promise<void>;
}) {
  const detail = run.detail ?? null;
  const unread = isUnreadRun(run);
  const noAction = detail?.no_action === true;
  const finalText = typeof detail?.final_text === "string" ? detail.final_text : "";
  const workTrace = parseWorkTrace(detail?.work_trace);
  const pendingActions =
    Array.isArray(detail?.pending_actions) ? detail.pending_actions : [];
  const interrupted = detail?.interrupted === true && pendingActions.length > 0;
  const allowedDecisions =
    Array.isArray(detail?.allowed_decisions) && detail.allowed_decisions.length > 0
      ? detail.allowed_decisions.map((item) => String(item))
      : ["approve", "reject"];
  const approval: Approval | null = interrupted
    ? {
        session_id: typeof detail?.session_id === "string" ? detail.session_id : "",
        pending: true,
        actions: pendingActions,
        allowed_decisions: allowedDecisions,
      }
    : null;
  const timestamp = runTimestamp(run);
  return (
    <div
      data-testid={`run-${run.id}`}
      className="ovo-inset mb-1.5 p-2.5 text-xs"
      style={{ color: "var(--ink-secondary)" }}
    >
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-mono">#{run.attempt}</span>
        <span className="ovo-badge" style={runStatusStyle(run.status)}>
          {run.status}
        </span>
        {noAction && (
          <span className="ovo-badge" data-testid={`run-no-action-${run.id}`}>
            {t("automations.noAction")}
          </span>
        )}
        {unread && (
          <span
            data-testid={`run-unread-${run.id}`}
            className="h-2 w-2 rounded-full"
            style={{ backgroundColor: "var(--ok)" }}
            aria-label={t("automations.unreadCount")}
          />
        )}
        <span className="ml-auto" style={{ color: "var(--ink-muted)" }}>
          {timestamp ? new Date(timestamp).toLocaleString() : ""}
        </span>
      </div>
      {run.error && (
        <div className="mt-1" style={{ color: "var(--danger)" }}>
          {run.error}
        </div>
      )}
      {workTrace.length > 0 && (
        <div className="mt-2">
          <WorkTraceCard active={false} steps={workTrace} />
        </div>
      )}
      {finalText.trim() ? (
        <div
          data-testid={`run-final-text-${run.id}`}
          className="ovo-md mt-2"
          dangerouslySetInnerHTML={{ __html: renderMarkdown(finalText) }}
        />
      ) : (
        detail &&
        !noAction &&
        !interrupted && (
          <div className="mt-1" style={{ color: "var(--ink-muted)" }}>
            {t("automations.noOutput")}
          </div>
        )
      )}
      {approval && (
        <div className="mt-2">
          <ApprovalCard
            approval={approval}
            busy={approving}
            onDecision={(decision, message, secrets) =>
              onApprove(run, decision, message, secrets)
            }
          />
        </div>
      )}
    </div>
  );
}

function parseEncodedModel(encoded: string): {
  model_connection_id: string | null;
  model_name: string | null;
} {
  if (!encoded) return { model_connection_id: null, model_name: null };
  const idx = encoded.indexOf("::");
  if (idx <= 0) return { model_connection_id: null, model_name: null };
  return {
    model_connection_id: encoded.slice(0, idx),
    model_name: encoded.slice(idx + 2) || null,
  };
}

const DAY_ORDER = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"] as const;
const DAY_CRON: Record<(typeof DAY_ORDER)[number], string> = {
  mon: "1",
  tue: "2",
  wed: "3",
  thu: "4",
  fri: "5",
  sat: "6",
  sun: "0",
};
const CRON_TO_DAY: Record<string, (typeof DAY_ORDER)[number]> = {
  "0": "sun",
  "1": "mon",
  "2": "tue",
  "3": "wed",
  "4": "thu",
  "5": "fri",
  "6": "sat",
};

const DEFAULT_TIME = "09:00";
const DEFAULT_DREAM_TIME = "03:00";
const DEFAULT_DAYS: ReadonlySet<string> = new Set(["mon", "tue", "wed", "thu", "fri"]);
const ALL_DAYS: ReadonlySet<string> = new Set(DAY_ORDER);

const HEARTBEAT_FREQUENCIES: ReadonlyArray<{
  id: "off" | "30m" | "1h" | "2h" | "6h";
  labelKey: string;
  cron: string | null;
}> = [
  { id: "off", labelKey: "automations.heartbeatOff", cron: null },
  { id: "30m", labelKey: "automations.freqEvery30m", cron: "*/30 * * * *" },
  { id: "1h", labelKey: "automations.freqEvery1h", cron: "0 * * * *" },
  { id: "2h", labelKey: "automations.freqEvery2h", cron: "0 */2 * * *" },
  { id: "6h", labelKey: "automations.freqEvery6h", cron: "0 */6 * * *" },
];

function buildCron(time: string, days: ReadonlySet<string>): string {
  const [rawHour, rawMinute] = time.split(":");
  const parsedHour = Number.parseInt(rawHour ?? "9", 10);
  const parsedMinute = Number.parseInt(rawMinute ?? "0", 10);
  const hour = Number.isFinite(parsedHour) ? Math.max(0, Math.min(23, parsedHour)) : 9;
  const minute = Number.isFinite(parsedMinute) ? Math.max(0, Math.min(59, parsedMinute)) : 0;
  if (days.size === DAY_ORDER.length) {
    return `${minute} ${hour} * * *`;
  }
  const dows = DAY_ORDER.filter((day) => days.has(day))
    .map((day) => Number(DAY_CRON[day]))
    .sort((a, b) => a - b);
  return `${minute} ${hour} * * ${dows.join(",") || "1-5"}`;
}

function parseCronToAlarm(cron: string | null | undefined): {
  time: string;
  days: Set<string>;
} {
  const fallback = () => ({ time: DEFAULT_DREAM_TIME, days: new Set(ALL_DAYS) });
  if (!cron) return fallback();
  const parts = cron.trim().split(/\s+/);
  if (parts.length !== 5) return fallback();
  const [rawMin, rawHour, dom, mon, dow] = parts;
  if (dom !== "*" || mon !== "*") return fallback();
  if (!/^\d{1,2}$/.test(rawMin ?? "") || !/^\d{1,2}$/.test(rawHour ?? "")) return fallback();
  const hour = Number.parseInt(rawHour ?? "3", 10);
  const min = Number.parseInt(rawMin ?? "0", 10);
  if (hour < 0 || hour > 23 || min < 0 || min > 59) return fallback();
  const time = `${String(hour).padStart(2, "0")}:${String(min).padStart(2, "0")}`;
  if (dow === "*") return { time, days: new Set(ALL_DAYS) };
  if (!/^[0-7,\- ]+$/.test(dow ?? "")) return fallback();
  const days = new Set<string>();
  for (const token of (dow ?? "").split(",")) {
    const piece = token.trim();
    if (!piece) continue;
    if (piece.includes("-")) {
      const [from, to] = piece.split("-").map((value) => Number(value));
      if (!Number.isFinite(from) || !Number.isFinite(to)) return fallback();
      for (let value = from; value <= to; value += 1) {
        const normalized = value === 7 ? "0" : String(value);
        const day = CRON_TO_DAY[normalized];
        if (!day) return fallback();
        days.add(day);
      }
    } else {
      const normalized = piece === "7" ? "0" : piece;
      const day = CRON_TO_DAY[normalized];
      if (!day) return fallback();
      days.add(day);
    }
  }
  return days.size > 0 ? { time, days } : fallback();
}

/** "Mon–Fri" style summaries for the live builder. */
function summarizeDays(days: ReadonlySet<string>, t: (key: string) => string): string {
  if (days.size === DAY_ORDER.length) return t("automations.scheduleEveryDay").replace("{time}", "{time}");
  if (days.size === 5 && DAY_ORDER.slice(0, 5).every((day) => days.has(day))) {
    return t("automations.scheduleWeekdays").replace("{time}", "{time}");
  }
  const names = DAY_ORDER.filter((day) => days.has(day)).map((day) => t(`automations.day.${day}`));
  return t("automations.scheduleEveryDays").replace("{days}", names.join(", ")).replace("{time}", "{time}");
}

/** Human-readable summary of an existing 5-field cron expression (best effort). */
function humanSchedule(
  cron: string | null | undefined,
  t: (key: string) => string,
): string | null {
  if (!cron) return null;
  const parts = cron.trim().split(/\s+/);
  if (parts.length !== 5) return null;
  const [minute, hour, dom, mon, dow] = parts;
  if (mon === "*" && dow === "*") {
    const minStep = /^\*\/(\d{1,2})$/.exec(minute ?? "");
    if (minStep && hour === "*" && dom === "*") {
      return t("automations.scheduleEveryNMinutes").replace("{n}", minStep[1]);
    }
    if (minute === "0" && hour === "*" && dom === "*") {
      return t("automations.freqEvery1h");
    }
    const hourStep = /^\*\/(\d{1,2})$/.exec(hour ?? "");
    if (minute === "0" && hourStep && dom === "*") {
      return t("automations.scheduleEveryNHours").replace("{n}", hourStep[1]);
    }
    const dayStep = /^\*\/(\d{1,2})$/.exec(dom ?? "");
    if (dayStep && /^\d{1,2}$/.test(hour ?? "") && /^\d{1,2}$/.test(minute ?? "")) {
      const time = `${(hour ?? "0").padStart(2, "0")}:${(minute ?? "0").padStart(2, "0")}`;
      return t("automations.scheduleEveryNDays")
        .replace("{n}", dayStep[1])
        .replace("{time}", time);
    }
  }
  if (!/^\d{1,2}$/.test(hour ?? "") || !/^\d{1,2}$/.test(minute ?? "")) return null;
  const time = `${(hour ?? "0").padStart(2, "0")}:${(minute ?? "0").padStart(2, "0")}`;
  if (dom !== "*" || !/^[0-7*,\- ]+$/.test(dow ?? "")) return null;
  if (dow === "*") return t("automations.scheduleEveryDay").replace("{time}", time);
  const days = new Set<string>();
  for (const token of (dow ?? "").split(",")) {
    const piece = token.trim();
    if (!piece) continue;
    if (piece.includes("-")) {
      const [from, to] = piece.split("-").map((value) => Number(value));
      if (!Number.isFinite(from) || !Number.isFinite(to)) return null;
      for (let value = from; value <= to; value += 1) {
        const normalized = value === 7 ? "0" : String(value);
        const day = CRON_TO_DAY[normalized];
        if (!day) return null;
        days.add(day);
      }
    } else {
      const normalized = piece === "7" ? "0" : piece;
      const day = CRON_TO_DAY[normalized];
      if (!day) return null;
      days.add(day);
    }
  }
  return summarizeDays(days, t).replace("{time}", time);
}

export function AutomationsPage() {
  const { t } = useI18n();
  const { teams, activeTeam } = useTeams();
  // Automations are strictly personal-space only (never drift to an org team).
  const personalTeam = useMemo(
    () => teams.find((team) => team.is_personal) ?? activeTeam,
    [teams, activeTeam],
  );
  const navigate = useNavigate();
  const [jobs, setJobs] = useState<AutomationJob[]>([]);
  const [runsByJob, setRunsByJob] = useState<Record<string, AutomationRun[]>>({});
  const [expandedJobId, setExpandedJobId] = useState<string | null>(null);
  const [runsLoadingJobId, setRunsLoadingJobId] = useState<string | null>(null);
  const [approvingRunId, setApprovingRunId] = useState<string | null>(null);
  const [unreadCount, setUnreadCount] = useState(0);
  const [webhooks, setWebhooks] = useState<Webhook[]>([]);
  const [availableModels, setAvailableModels] = useState<AvailableModelsResponse | null>(null);
  const [catalogProviders, setCatalogProviders] = useState<ModelCatalogProvider[]>([]);
  const [newJob, setNewJob] = useState({
    name: "",
    prompt: "",
    model: "",
    variant: "",
    permission_mode: "",
  });
  // Alarm-clock builder state (pure Cron tasks).
  const [jobTime, setJobTime] = useState(DEFAULT_TIME);
  const [jobDays, setJobDays] = useState<ReadonlySet<string>>(DEFAULT_DAYS);
  const [advancedCron, setAdvancedCron] = useState("");
  // Built-in Daily Dream card draft schedule state.
  const [dreamTime, setDreamTime] = useState(DEFAULT_DREAM_TIME);
  const [dreamDays, setDreamDays] = useState<ReadonlySet<string>>(ALL_DAYS);
  const [dreamSavedFlash, setDreamSavedFlash] = useState(false);
  const [dreamSaving, setDreamSaving] = useState(false);
  // Built-in Heartbeat card draft prompt state.
  const [heartbeatPrompt, setHeartbeatPrompt] = useState("");
  const [heartbeatSavedFlash, setHeartbeatSavedFlash] = useState(false);
  const [heartbeatSaving, setHeartbeatSaving] = useState(false);
  const [newHook, setNewHook] = useState({ name: "", events: "" });
  const [editingHookId, setEditingHookId] = useState<string | null>(null);
  const [editHookDraft, setEditHookDraft] = useState({ name: "", events: "" });
  const [hookSecret, setHookSecret] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);

  const modelGroups = useMemo(
    () =>
      buildModelPickerGroups(availableModels, catalogProviders, {
        orgFallback: t("chat.orgConnections"),
        personalFallback: t("chat.myConnections"),
      }),
    [availableModels, catalogProviders, t],
  );

  const refreshAutomationsUnread = useCallback(async () => {
    if (!personalTeam) return;
    try {
      const result = await api.getAutomationUnreadCount(personalTeam.id);
      const next = Number(result?.count ?? 0);
      setUnreadCount(Number.isFinite(next) && next > 0 ? next : 0);
    } catch {
      // Non-fatal: unread badge stays at its last known state.
    }
  }, [personalTeam]);

  const refresh = useCallback(async () => {
    if (!personalTeam) return;
    try {
      const [jobList, hookList, unreadRes] = await Promise.all([
        api.listAutomations(personalTeam.id),
        api.listWebhooks(personalTeam.id),
        api.getAutomationUnreadCount(personalTeam.id).catch(() => ({ count: 0 })),
      ]);
      setJobs(Array.isArray(jobList) ? jobList : []);
      setWebhooks(Array.isArray(hookList) ? hookList : []);
      const nextUnread = Number(unreadRes?.count ?? 0);
      setUnreadCount(Number.isFinite(nextUnread) && nextUnread > 0 ? nextUnread : 0);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
    try {
      const [modelsRes, catalogRes] = await Promise.all([
        api.getAvailableModels(),
        api.getModelCatalog().catch(() => ({ providers: [] as ModelCatalogProvider[] })),
      ]);
      if (modelsRes && (Array.isArray(modelsRes.personal) || Array.isArray(modelsRes.org))) {
        setAvailableModels(modelsRes);
      }
      if (catalogRes && Array.isArray(catalogRes.providers)) {
        setCatalogProviders(catalogRes.providers);
      }
    } catch {
      // Model list is advisory; jobs default to user's default resolver.
    }
  }, [personalTeam]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  useEffect(() => {
    const handler = () => void refreshAutomationsUnread();
    window.addEventListener(AUTOMATIONS_UNREAD_EVENT, handler);
    return () => window.removeEventListener(AUTOMATIONS_UNREAD_EVENT, handler);
  }, [refreshAutomationsUnread]);

  const openRuns = async (jobId: string) => {
    if (expandedJobId === jobId) {
      setExpandedJobId(null);
      return;
    }
    setExpandedJobId(jobId);
    if (!personalTeam) return;
    setRunsLoadingJobId(jobId);
    try {
      const list = await api.listAutomationRuns(personalTeam.id, jobId);
      const sorted = [...(Array.isArray(list) ? list : [])].sort((a, b) => {
        const byTime = runTimestamp(b).localeCompare(runTimestamp(a));
        if (byTime !== 0) return byTime;
        return b.attempt - a.attempt;
      });
      setRunsByJob((current) => ({ ...current, [jobId]: sorted }));
      if (sorted.some((run) => isUnreadRun(run))) {
        const result = await api.markAutomationsRead(personalTeam.id, { job_id: jobId });
        const nowIso = new Date().toISOString();
        setRunsByJob((current) => ({
          ...current,
          [jobId]: (current[jobId] ?? sorted).map((run) =>
            isUnreadRun(run)
              ? { ...run, detail: { ...(run.detail ?? {}), read_at: nowIso } }
              : run,
          ),
        }));
        const remaining = Number(result?.count ?? 0);
        setUnreadCount(Number.isFinite(remaining) && remaining > 0 ? remaining : 0);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setRunsLoadingJobId((current) => (current === jobId ? null : current));
    }
  };

  const markAllRead = async () => {
    if (!personalTeam) return;
    try {
      const result = await api.markAutomationsRead(personalTeam.id, {});
      const remaining = Number(result?.count ?? 0);
      setUnreadCount(Number.isFinite(remaining) && remaining > 0 ? remaining : 0);
      const nowIso = new Date().toISOString();
      setRunsByJob((current) => {
        const next: Record<string, AutomationRun[]> = {};
        for (const [jobId, list] of Object.entries(current)) {
          next[jobId] = list.map((run) =>
            isUnreadRun(run)
              ? { ...run, detail: { ...(run.detail ?? {}), read_at: nowIso } }
              : run,
          );
        }
        return next;
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const approveRun = async (
    run: AutomationRun,
    decision: string,
    message?: string,
    secrets?: Record<string, string>,
  ) => {
    if (!personalTeam) return;
    setApprovingRunId(run.id);
    try {
      const updated = await api.approveAutomationRun(personalTeam.id, run.id, {
        decision,
        message: message ?? null,
        ...(secrets ? { secrets } : {}),
      });
      const jobKey = run.job_id ?? "";
      setRunsByJob((current) => ({
        ...current,
        [jobKey]: (current[jobKey] ?? []).map((item) =>
          item.id === run.id ? updated : item,
        ),
      }));
      const result = await api
        .getAutomationUnreadCount(personalTeam.id)
        .catch(() => null);
      if (result) {
        const remaining = Number(result?.count ?? 0);
        setUnreadCount(Number.isFinite(remaining) && remaining > 0 ? remaining : 0);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setApprovingRunId((current) => (current === run.id ? null : current));
    }
  };

  const copyText = async (text: string, key: string) => {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      const textarea = document.createElement("textarea");
      textarea.value = text;
      document.body.appendChild(textarea);
      textarea.select();
      document.execCommand("copy");
      document.body.removeChild(textarea);
    }
    setCopiedKey(key);
    window.setTimeout(() => setCopiedKey((current) => (current === key ? null : current)), 1500);
  };

  const dreamJob = useMemo(() => jobs.find((job) => job.kind === "dream") ?? null, [jobs]);
  const heartbeatJob = useMemo(
    () => jobs.find((job) => job.kind === "heartbeat") ?? null,
    [jobs],
  );
  const visibleJobs = useMemo(
    () =>
      jobs.filter((job) => job.id !== dreamJob?.id && job.id !== heartbeatJob?.id),
    [jobs, dreamJob, heartbeatJob],
  );

  useEffect(() => {
    if (!dreamJob) return;
    const parsed = parseCronToAlarm(dreamJob.cron_expression);
    setDreamTime(parsed.time);
    setDreamDays(parsed.days);
  }, [dreamJob?.id, dreamJob?.cron_expression]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (!heartbeatJob) return;
    setHeartbeatPrompt(heartbeatJob.prompt ?? "");
  }, [heartbeatJob?.id, heartbeatJob?.prompt]); // eslint-disable-line react-hooks/exhaustive-deps

  const heartbeatDirty = Boolean(
    heartbeatJob && heartbeatPrompt !== (heartbeatJob.prompt ?? ""),
  );
  const heartbeatSummary = heartbeatJob
    ? !heartbeatJob.enabled
      ? t("automations.heartbeatOff")
      : (humanSchedule(heartbeatJob.cron_expression, t) ?? heartbeatJob.cron_expression ?? "")
    : "";

  const saveHeartbeatPrompt = async () => {
    if (!personalTeam || !heartbeatJob || !heartbeatDirty) return;
    setHeartbeatSaving(true);
    try {
      await api.updateAutomation(personalTeam.id, heartbeatJob.id, {
        prompt: heartbeatPrompt,
      });
      await refresh();
      setHeartbeatSavedFlash(true);
      window.setTimeout(() => setHeartbeatSavedFlash(false), 1800);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setHeartbeatSaving(false);
    }
  };

  const toggleDay = (day: string) => {
    setJobDays((current) => {
      const next = new Set(current);
      if (next.has(day)) next.delete(day);
      else next.add(day);
      return next;
    });
  };

  const toggleDreamDay = (day: string) => {
    setDreamDays((current) => {
      const next = new Set(current);
      if (next.has(day)) {
        if (next.size <= 1) return current;
        next.delete(day);
      } else {
        next.add(day);
      }
      return next;
    });
  };

  const dreamDraftCron = buildCron(dreamTime, dreamDays);
  const dreamDirty = Boolean(dreamJob && dreamDraftCron !== dreamJob.cron_expression);
  const dreamSummary =
    summarizeDays(dreamDays, t).replace("{time}", dreamTime);

  const saveDreamSchedule = async () => {
    if (!personalTeam || !dreamJob || !dreamDirty) return;
    setDreamSaving(true);
    try {
      await api.updateAutomation(personalTeam.id, dreamJob.id, {
        cron_expression: dreamDraftCron,
      });
      await refresh();
      setDreamSavedFlash(true);
      window.setTimeout(() => setDreamSavedFlash(false), 1800);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setDreamSaving(false);
    }
  };

  const generatedCron = buildCron(jobTime, jobDays);
  const effectiveCron = advancedCron.trim() || generatedCron;
  const scheduleSummary = advancedCron.trim()
    ? t("automations.scheduleCustom")
    : summarizeDays(jobDays, t).replace("{time}", jobTime);

  // QA P2-2: every form action reports failures in the UI (no silent
  // unhandled promise rejections — e.g. invalid cron -> 422 invalid_cron).
  const createJob = async () => {
    if (!personalTeam || !newJob.name.trim()) return;
    const parsedModel = parseEncodedModel(newJob.model);
    const payload: Record<string, unknown> = {
      kind: "cron",
      name: newJob.name.trim(),
      cron_expression: effectiveCron,
      prompt: newJob.prompt,
      model_connection_id: parsedModel.model_connection_id,
      model_name: parsedModel.model_name,
      model_variant: newJob.variant || null,
      permission_mode: newJob.permission_mode || null,
    };
    try {
      await api.createAutomation(personalTeam.id, payload);
      setNewJob({
        name: "",
        prompt: "",
        model: "",
        variant: "",
        permission_mode: "",
      });
      setJobTime(DEFAULT_TIME);
      setJobDays(DEFAULT_DAYS);
      setAdvancedCron("");
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const createHook = async () => {
    if (!personalTeam || !newHook.name.trim()) return;
    try {
      const hook = await api.createWebhook(personalTeam.id, {
        name: newHook.name.trim(),
        events: newHook.events
          ? newHook.events.split(",").map((event) => event.trim())
          : [],
      });
      setHookSecret(hook.secret ?? null);
      setNewHook({ name: "", events: "" });
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const askOvoForWebhook = () => {
    navigate(
      "/chat?prompt=" +
        encodeURIComponent(
          "Help me set up an inbound webhook that wakes OvO when an external system posts an event.",
        ),
    );
  };

  return (
    <div className="h-full overflow-auto" data-testid="automations-page">
      <div className="mx-auto w-full max-w-5xl px-4 py-5">
        <div className="mb-1 flex flex-wrap items-center gap-2">
          <h2 className="text-base font-semibold" style={{ color: "var(--ink-primary)" }}>
            {t("automations.jobs")}
          </h2>
          {unreadCount > 0 && (
            <span
              className="ovo-badge"
              data-testid="automations-unread-count"
              style={{ backgroundColor: "var(--ok-soft)", color: "var(--ok)" }}
            >
              {t("automations.unreadCount")}: {unreadCount}
            </span>
          )}
          {unreadCount > 0 && (
            <button
              type="button"
              data-testid="automations-mark-all-read"
              onClick={() => void markAllRead()}
              className="ovo-btn ml-auto text-xs"
              style={{ padding: "0.15rem 0.55rem" }}
            >
              {t("automations.markAllRead")}
            </button>
          )}
        </div>
        <p className="mb-3 text-xs" style={{ color: "var(--ink-muted)" }}>
          {t("automations.personalOnlyHint")}
        </p>
        {error && (
          <div className="mb-2 text-sm" style={{ color: "var(--danger)" }}>
            {error}
          </div>
        )}

        {/* Built-in per-account Daily Dream card (no prompt / permission mode / raw cron) */}
        {dreamJob && (
          <section
            data-testid="dream-card"
            className="ovo-panel mb-4 space-y-2.5 p-3.5"
          >
            <div className="flex flex-wrap items-start gap-2">
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
                    {t("automations.dreamTitle")}
                  </span>
                  <span className="ovo-badge">dream</span>
                  <span
                    className="text-xs font-medium"
                    data-testid="dream-schedule-summary"
                    style={{ color: "var(--accent-ink)" }}
                  >
                    {dreamSummary}
                  </span>
                </div>
                <p className="mt-0.5 text-xs" style={{ color: "var(--ink-muted)" }}>
                  {t("automations.dreamHint")}
                </p>
              </div>
              <button
                type="button"
                data-testid="dream-toggle"
                onClick={async () => {
                  if (!personalTeam) return;
                  try {
                    await api.updateAutomation(personalTeam.id, dreamJob.id, {
                      enabled: !dreamJob.enabled,
                    });
                    await refresh();
                  } catch (err) {
                    setError(err instanceof Error ? err.message : String(err));
                  }
                }}
                className="ovo-btn text-xs"
                style={
                  dreamJob.enabled
                    ? {
                        padding: "0.2rem 0.65rem",
                        backgroundColor: "var(--accent-soft)",
                        borderColor: "var(--accent)",
                        color: "var(--accent-ink)",
                      }
                    : { padding: "0.2rem 0.65rem" }
                }
              >
                {dreamJob.enabled ? "⏸" : "▶"} {t("automations.enabled")}
              </button>
            </div>
            {dreamJob.last_error && (
              <div className="truncate text-xs" style={{ color: "var(--danger)" }}>
                {dreamJob.last_error}
              </div>
            )}
            <fieldset className="ovo-inset p-3">
              <legend className="px-1 text-xs font-semibold" style={{ color: "var(--ink-primary)" }}>
                {t("automations.alarmClock")}
              </legend>
              <div className="grid gap-2.5 sm:grid-cols-[auto_1fr_auto] sm:items-end">
                <div>
                  <label htmlFor="dream-time" className="ovo-label">
                    {t("automations.scheduleTime")}
                  </label>
                  <input
                    id="dream-time"
                    type="time"
                    data-testid="dream-time"
                    value={dreamTime}
                    onChange={(event) => setDreamTime(event.target.value || DEFAULT_DREAM_TIME)}
                    className="ovo-input"
                    style={{ width: "auto" }}
                  />
                </div>
                <div>
                  <span className="ovo-label" id="dream-days-label">
                    {t("automations.scheduleDays")}
                  </span>
                  <div
                    role="group"
                    aria-labelledby="dream-days-label"
                    className="flex flex-wrap gap-1"
                  >
                    {DAY_ORDER.map((day) => {
                      const active = dreamDays.has(day);
                      return (
                        <button
                          key={day}
                          type="button"
                          aria-pressed={active}
                          data-testid={`dream-day-${day}`}
                          onClick={() => toggleDreamDay(day)}
                          className="ovo-btn text-xs"
                          style={
                            active
                              ? {
                                  backgroundColor: "var(--accent-soft)",
                                  borderColor: "var(--accent)",
                                  color: "var(--accent-ink)",
                                  padding: "0.2rem 0.6rem",
                                }
                              : { padding: "0.2rem 0.6rem" }
                          }
                        >
                          {t(`automations.day.${day}`)}
                        </button>
                      );
                    })}
                  </div>
                </div>
                <button
                  type="button"
                  data-testid="dream-save-schedule"
                  disabled={!dreamDirty || dreamSaving}
                  onClick={() => void saveDreamSchedule()}
                  className="ovo-btn-primary text-xs"
                  style={{ width: "fit-content" }}
                >
                  {dreamSavedFlash ? t("automations.dreamSaved") : t("automations.dreamSaveSchedule")}
                </button>
              </div>
            </fieldset>
            <div className="flex flex-wrap items-center gap-2">
              <ModelPicker
                triggerTestId="dream-model"
                popoverTestId="dream-model-popover"
                ariaLabel={`${t("automations.dreamTitle")} ${t("automations.model")}`}
                allowEmpty
                compact
                emptyLabel={t("automations.defaultModel")}
                groups={modelGroups}
                value={
                  dreamJob.model_connection_id && dreamJob.model_name
                    ? `${dreamJob.model_connection_id}::${dreamJob.model_name}`
                    : ""
                }
                onChange={async (next) => {
                  if (!personalTeam) return;
                  const parsed = parseEncodedModel(next);
                  try {
                    await api.updateAutomation(personalTeam.id, dreamJob.id, {
                      ...parsed,
                      model_variant: parsed.model_connection_id
                        ? (dreamJob.model_variant ?? null)
                        : null,
                    });
                    await refresh();
                  } catch (err) {
                    setError(err instanceof Error ? err.message : String(err));
                  }
                }}
              />
              <select
                aria-label={`${t("automations.dreamTitle")} Effort`}
                data-testid="dream-variant"
                value={dreamJob.model_variant ?? ""}
                onChange={async (event) => {
                  if (!personalTeam) return;
                  try {
                    await api.updateAutomation(personalTeam.id, dreamJob.id, {
                      model_variant: event.target.value || null,
                    });
                    await refresh();
                  } catch (err) {
                    setError(err instanceof Error ? err.message : String(err));
                  }
                }}
                className="ovo-input ovo-input-sm"
                style={{ width: "auto", minWidth: "6.5rem" }}
              >
                <option value="">Default</option>
                <option value="low">low</option>
                <option value="medium">medium</option>
                <option value="high">high</option>
                <option value="xhigh">xhigh</option>
              </select>
              <button
                type="button"
                data-testid="dream-runs"
                onClick={() => void openRuns(dreamJob.id)}
                className="ovo-btn text-xs"
                style={{ padding: "0.15rem 0.55rem" }}
              >
                {t("automations.runs")}
              </button>
              <span className="ml-auto text-[11px]" style={{ color: "var(--ink-muted)" }}>
                {t("automations.attempts")}: {dreamJob.attempts} ·{" "}
                {t("automations.consecutiveFailures")}: {dreamJob.consecutive_failures}/{dreamJob.max_failures}
              </span>
            </div>
            {expandedJobId === dreamJob.id && (
              <div
                className="border-t pt-2.5"
                data-testid={`run-list-${dreamJob.id}`}
                style={{ borderColor: "var(--border)" }}
              >
                {runsLoadingJobId === dreamJob.id && (
                  <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
                    {t("common.loading")}
                  </div>
                )}
                {runsLoadingJobId !== dreamJob.id &&
                  (runsByJob[dreamJob.id]?.length ?? 0) === 0 && (
                    <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
                      {t("automations.noRuns")}
                    </div>
                  )}
                {(runsByJob[dreamJob.id] ?? []).map((run) => (
                  <RunHistoryItem
                    key={run.id}
                    run={run}
                    approving={approvingRunId === run.id}
                    t={t}
                    onApprove={approveRun}
                  />
                ))}
              </div>
            )}
          </section>
        )}

        {/* Built-in per-account Heartbeat card (frequency + large prompt; no name / delete / raw cron) */}
        {heartbeatJob && (
          <section
            data-testid="heartbeat-card"
            className="ovo-panel mb-4 space-y-2.5 p-3.5"
          >
            <div className="flex flex-wrap items-start gap-2">
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
                    {t("automations.heartbeatTitle")}
                  </span>
                  <span className="ovo-badge">heartbeat</span>
                  <span
                    className="text-xs font-medium"
                    data-testid="heartbeat-schedule-summary"
                    style={{
                      color: heartbeatJob.enabled ? "var(--accent-ink)" : "var(--ink-muted)",
                    }}
                  >
                    {heartbeatSummary}
                  </span>
                </div>
                <p className="mt-0.5 text-xs" style={{ color: "var(--ink-muted)" }}>
                  {t("automations.heartbeatHint")}
                </p>
              </div>
            </div>
            {heartbeatJob.last_error && (
              <div className="truncate text-xs" style={{ color: "var(--danger)" }}>
                {heartbeatJob.last_error}
              </div>
            )}
            <div
              role="group"
              aria-label={t("automations.frequency")}
              className="flex flex-wrap gap-1.5"
            >
              {HEARTBEAT_FREQUENCIES.map((opt) => {
                const active =
                  opt.id === "off"
                    ? !heartbeatJob.enabled
                    : heartbeatJob.enabled &&
                      (heartbeatJob.cron_expression ?? "").trim() === opt.cron;
                return (
                  <button
                    key={opt.id}
                    type="button"
                    aria-pressed={active}
                    data-testid={`heartbeat-freq-${opt.id}`}
                    onClick={async () => {
                      if (!personalTeam) return;
                      try {
                        await api.updateAutomation(
                          personalTeam.id,
                          heartbeatJob.id,
                          opt.cron === null
                            ? { enabled: false }
                            : { enabled: true, cron_expression: opt.cron },
                        );
                        await refresh();
                      } catch (err) {
                        setError(err instanceof Error ? err.message : String(err));
                      }
                    }}
                    className="ovo-btn text-xs"
                    style={
                      active
                        ? {
                            backgroundColor: "var(--accent-soft)",
                            borderColor: "var(--accent)",
                            color: "var(--accent-ink)",
                            padding: "0.2rem 0.65rem",
                          }
                        : { padding: "0.2rem 0.65rem" }
                    }
                  >
                    {t(opt.labelKey)}
                  </button>
                );
              })}
            </div>
            <div>
              <label htmlFor="heartbeat-prompt" className="ovo-label">
                {t("automations.heartbeatPromptLabel")}
              </label>
              <textarea
                id="heartbeat-prompt"
                data-testid="heartbeat-prompt"
                rows={5}
                value={heartbeatPrompt}
                onChange={(event) => setHeartbeatPrompt(event.target.value)}
                placeholder={t("automations.heartbeatPromptPlaceholder")}
                className="ovo-input resize-y"
              />
              <div className="mt-1.5 flex items-center gap-2">
                <button
                  type="button"
                  data-testid="heartbeat-save-prompt"
                  disabled={!heartbeatDirty || heartbeatSaving}
                  onClick={() => void saveHeartbeatPrompt()}
                  className="ovo-btn-primary text-xs"
                  style={{ width: "fit-content" }}
                >
                  {heartbeatSavedFlash
                    ? t("automations.dreamSaved")
                    : t("automations.heartbeatSavePrompt")}
                </button>
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <ModelPicker
                triggerTestId="heartbeat-model"
                popoverTestId="heartbeat-model-popover"
                ariaLabel={`${t("automations.heartbeatTitle")} ${t("automations.model")}`}
                allowEmpty
                compact
                emptyLabel={t("automations.defaultModel")}
                groups={modelGroups}
                value={
                  heartbeatJob.model_connection_id && heartbeatJob.model_name
                    ? `${heartbeatJob.model_connection_id}::${heartbeatJob.model_name}`
                    : ""
                }
                onChange={async (next) => {
                  if (!personalTeam) return;
                  const parsed = parseEncodedModel(next);
                  try {
                    await api.updateAutomation(personalTeam.id, heartbeatJob.id, {
                      ...parsed,
                      model_variant: parsed.model_connection_id
                        ? (heartbeatJob.model_variant ?? null)
                        : null,
                    });
                    await refresh();
                  } catch (err) {
                    setError(err instanceof Error ? err.message : String(err));
                  }
                }}
              />
              <select
                aria-label={`${t("automations.heartbeatTitle")} Effort`}
                data-testid="heartbeat-variant"
                value={heartbeatJob.model_variant ?? ""}
                onChange={async (event) => {
                  if (!personalTeam) return;
                  try {
                    await api.updateAutomation(personalTeam.id, heartbeatJob.id, {
                      model_variant: event.target.value || null,
                    });
                    await refresh();
                  } catch (err) {
                    setError(err instanceof Error ? err.message : String(err));
                  }
                }}
                className="ovo-input ovo-input-sm"
                style={{ width: "auto", minWidth: "6.5rem" }}
              >
                <option value="">Default</option>
                <option value="low">low</option>
                <option value="medium">medium</option>
                <option value="high">high</option>
                <option value="xhigh">xhigh</option>
              </select>
              <select
                aria-label={`${t("automations.heartbeatTitle")} ${t("automations.permissionMode")}`}
                data-testid="heartbeat-permission-mode"
                value={heartbeatJob.permission_mode ?? ""}
                onChange={async (event) => {
                  if (!personalTeam) return;
                  try {
                    await api.updateAutomation(personalTeam.id, heartbeatJob.id, {
                      permission_mode: event.target.value || null,
                    });
                    await refresh();
                  } catch (err) {
                    setError(err instanceof Error ? err.message : String(err));
                  }
                }}
                className="ovo-input ovo-input-sm"
                style={{ width: "auto" }}
              >
                <option value="">{t("automations.permissionDefault")}</option>
                {PERMISSION_MODES.map((mode) => (
                  <option key={mode} value={mode}>
                    {t(`automations.permission.${mode}`)}
                  </option>
                ))}
              </select>
              <button
                type="button"
                data-testid="heartbeat-runs"
                onClick={() => void openRuns(heartbeatJob.id)}
                className="ovo-btn text-xs"
                style={{ padding: "0.15rem 0.55rem" }}
              >
                {t("automations.runs")}
              </button>
              <span className="ml-auto text-[11px]" style={{ color: "var(--ink-muted)" }}>
                {t("automations.attempts")}: {heartbeatJob.attempts} ·{" "}
                {t("automations.consecutiveFailures")}: {heartbeatJob.consecutive_failures}/
                {heartbeatJob.max_failures}
              </span>
            </div>
            {heartbeatJob.permission_mode === "turbo" && (
              <p className="ovo-hint" style={{ color: "var(--warn)" }}>
                {t("automations.permissionTurboHint")}
              </p>
            )}
            {expandedJobId === heartbeatJob.id && (
              <div
                className="border-t pt-2.5"
                data-testid={`run-list-${heartbeatJob.id}`}
                style={{ borderColor: "var(--border)" }}
              >
                {runsLoadingJobId === heartbeatJob.id && (
                  <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
                    {t("common.loading")}
                  </div>
                )}
                {runsLoadingJobId !== heartbeatJob.id &&
                  (runsByJob[heartbeatJob.id]?.length ?? 0) === 0 && (
                    <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
                      {t("automations.noRuns")}
                    </div>
                  )}
                {(runsByJob[heartbeatJob.id] ?? []).map((run) => (
                  <RunHistoryItem
                    key={run.id}
                    run={run}
                    approving={approvingRunId === run.id}
                    t={t}
                    onApprove={approveRun}
                  />
                ))}
              </div>
            )}
          </section>
        )}

        {/* Scheduled tasks (Cron) — pure alarm-clock task creator */}
        <h3
          className="mb-2 mt-5 text-sm font-semibold"
          style={{ color: "var(--ink-primary)" }}
        >
          {t("automations.cronSectionTitle")}
        </h3>
        <div className="ovo-panel mb-4 space-y-2.5 p-3.5">
          <div>
            <label htmlFor="job-name" className="ovo-label">
              {t("automations.newCronTitle")}
            </label>
            <input
              id="job-name"
              data-testid="job-name"
              value={newJob.name}
              onChange={(event) => setNewJob({ ...newJob, name: event.target.value })}
              aria-describedby="job-name-hint"
              className="ovo-input"
            />
            <p id="job-name-hint" className="ovo-hint">
              {t("automations.nameHint")}
            </p>
          </div>

          <div>
            <label htmlFor="job-prompt" className="ovo-label">
              Prompt
            </label>
            <textarea
              id="job-prompt"
              data-testid="job-prompt"
              rows={3}
              value={newJob.prompt}
              onChange={(event) => setNewJob({ ...newJob, prompt: event.target.value })}
              aria-describedby="job-prompt-hint"
              className="ovo-input resize-y"
            />
            <p id="job-prompt-hint" className="ovo-hint">
              {t("automations.promptHint")}
            </p>
          </div>

          {/* Per-job model selection (personal or permitted org model) */}
          <div className="grid gap-2.5 sm:grid-cols-[1fr_auto]">
            <div>
              <span className="ovo-label" id="job-model-label">
                {t("automations.model")}
              </span>
              <ModelPicker
                triggerTestId="job-model"
                popoverTestId="job-model-popover"
                ariaLabel={t("automations.model")}
                allowEmpty
                emptyLabel={t("automations.defaultModel")}
                groups={modelGroups}
                value={newJob.model}
                onChange={(next) => setNewJob({ ...newJob, model: next })}
              />
            </div>
            <div>
              <label htmlFor="job-variant" className="ovo-label">
                Effort
              </label>
              <select
                id="job-variant"
                data-testid="job-variant"
                value={newJob.variant}
                onChange={(event) => setNewJob({ ...newJob, variant: event.target.value })}
                className="ovo-input"
                style={{ width: "auto", minWidth: "7rem" }}
              >
                <option value="">Default</option>
                <option value="low">low</option>
                <option value="medium">medium</option>
                <option value="high">high</option>
                <option value="xhigh">xhigh</option>
              </select>
            </div>
          </div>

          <div>
            <label htmlFor="job-permission-mode" className="ovo-label">
              {t("automations.permissionMode")}
            </label>
            <select
              id="job-permission-mode"
              data-testid="job-permission-mode"
              value={newJob.permission_mode}
              onChange={(event) =>
                setNewJob({ ...newJob, permission_mode: event.target.value })
              }
              aria-describedby="job-permission-mode-hint"
              className="ovo-input"
              style={{ maxWidth: "16rem" }}
            >
              <option value="">{t("automations.permissionDefault")}</option>
              {PERMISSION_MODES.map((mode) => (
                <option key={mode} value={mode}>
                  {t(`automations.permission.${mode}`)}
                </option>
              ))}
            </select>
            <p id="job-permission-mode-hint" className="ovo-hint">
              {t("automations.permissionHint")}
            </p>
            {newJob.permission_mode === "turbo" && (
              <p
                className="ovo-hint"
                data-testid="job-permission-turbo-hint"
                style={{ color: "var(--warn)" }}
              >
                {t("automations.permissionTurboHint")}
              </p>
            )}
          </div>

          <fieldset className="ovo-inset p-3">
            <legend className="px-1 text-xs font-semibold" style={{ color: "var(--ink-primary)" }}>
              {t("automations.alarmClock")}
            </legend>
            <div className="grid gap-2.5 sm:grid-cols-[auto_1fr]">
              <div>
                <label htmlFor="job-time" className="ovo-label">
                  {t("automations.scheduleTime")}
                </label>
                <input
                  id="job-time"
                  type="time"
                  data-testid="job-time"
                  value={jobTime}
                  onChange={(event) => setJobTime(event.target.value || DEFAULT_TIME)}
                  className="ovo-input"
                  style={{ width: "auto" }}
                />
              </div>
              <div>
                <span className="ovo-label" id="job-days-label">
                  {t("automations.scheduleDays")}
                </span>
                <div
                  role="group"
                  aria-labelledby="job-days-label"
                  className="flex flex-wrap gap-1"
                >
                  {DAY_ORDER.map((day) => {
                    const active = jobDays.has(day);
                    return (
                      <button
                        key={day}
                        type="button"
                        aria-pressed={active}
                        data-testid={`job-day-${day}`}
                        onClick={() => toggleDay(day)}
                        className="ovo-btn text-xs"
                        style={
                          active
                            ? {
                                backgroundColor: "var(--accent-soft)",
                                borderColor: "var(--accent)",
                                color: "var(--accent-ink)",
                                padding: "0.2rem 0.6rem",
                              }
                            : { padding: "0.2rem 0.6rem" }
                        }
                      >
                        {t(`automations.day.${day}`)}
                      </button>
                    );
                  })}
                </div>
              </div>
            </div>
            <p
              className="mt-2 text-xs font-medium"
              role="status"
              data-testid="job-schedule-summary"
              style={{ color: "var(--accent-ink)" }}
            >
              {scheduleSummary}
            </p>
            <details className="mt-2">
              <summary
                className="cursor-pointer text-[11px]"
                style={{ color: "var(--ink-muted)" }}
              >
                {t("automations.advancedCron")}
              </summary>
              <div className="mt-1.5">
                <label htmlFor="job-cron" className="ovo-label">
                  {t("automations.cron")}
                </label>
                <input
                  id="job-cron"
                  data-testid="job-cron"
                  value={advancedCron}
                  placeholder={generatedCron}
                  onChange={(event) => setAdvancedCron(event.target.value)}
                  aria-describedby="job-cron-hint"
                  className="ovo-input font-mono"
                  style={{ maxWidth: "16rem" }}
                />
                <p id="job-cron-hint" className="ovo-hint">
                  {t("automations.cronHint")}
                </p>
              </div>
            </details>
          </fieldset>

          <button
            type="button"
            data-testid="job-create"
            disabled={!newJob.name.trim()}
            onClick={() => void createJob()}
            className="ovo-btn-primary text-xs"
            style={{ width: "fit-content" }}
          >
            {t("common.save")}
          </button>
        </div>

        <div className="space-y-2">
          {visibleJobs.map((job) => {
            const summary = humanSchedule(job.cron_expression, t);
            return (
              <div
                key={job.id}
                data-testid={`job-${job.id}`}
                className="ovo-panel p-3.5"
              >
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-sm font-medium" style={{ color: "var(--ink-primary)" }}>
                    {job.name}
                  </span>
                  <span className="ovo-badge">{job.kind}</span>
                  {summary && (
                    <span
                      className="text-xs font-medium"
                      data-testid={`job-schedule-${job.id}`}
                      style={{ color: "var(--accent-ink)" }}
                    >
                      {summary}
                    </span>
                  )}
                  {job.cron_expression && (
                    <span
                      className="ovo-badge font-mono"
                      data-testid={`job-cron-badge-${job.id}`}
                    >
                      {job.cron_expression}
                    </span>
                  )}
                  <span className="ml-auto text-[11px]" style={{ color: "var(--ink-muted)" }}>
                    {t("automations.attempts")}: {job.attempts} ·{" "}
                    {t("automations.consecutiveFailures")}: {job.consecutive_failures}/{job.max_failures}
                  </span>
                </div>
                {job.last_error && (
                  <div className="mt-1 truncate text-xs" style={{ color: "var(--danger)" }}>
                    {job.last_error}
                  </div>
                )}
                <div className="mt-2 flex flex-wrap items-center gap-2">
                  <button
                    type="button"
                    data-testid={`job-toggle-${job.id}`}
                    onClick={async () => {
                      if (!personalTeam) return;
                      try {
                        await api.updateAutomation(personalTeam.id, job.id, { enabled: !job.enabled });
                        await refresh();
                      } catch (err) {
                        setError(err instanceof Error ? err.message : String(err));
                      }
                    }}
                    className="ovo-btn text-xs"
                    style={{ padding: "0.15rem 0.55rem" }}
                  >
                    {job.enabled ? "⏸" : "▶"} {t("automations.enabled")}
                  </button>
                  {job.kind !== "dream" && (
                    <select
                      aria-label={`${job.name} ${t("automations.permissionMode")}`}
                      data-testid={`job-permission-mode-${job.id}`}
                      value={job.permission_mode ?? ""}
                      onChange={async (event) => {
                        if (!personalTeam) return;
                        try {
                          await api.updateAutomation(personalTeam.id, job.id, {
                            permission_mode: event.target.value || null,
                          });
                          await refresh();
                        } catch (err) {
                          setError(err instanceof Error ? err.message : String(err));
                        }
                      }}
                      className="ovo-input ovo-input-sm"
                      style={{ width: "auto" }}
                    >
                      <option value="">{t("automations.permissionDefault")}</option>
                      {PERMISSION_MODES.map((mode) => (
                        <option key={mode} value={mode}>
                          {t(`automations.permission.${mode}`)}
                        </option>
                      ))}
                    </select>
                  )}
                  <button
                    type="button"
                    data-testid={`job-runs-${job.id}`}
                    onClick={() => void openRuns(job.id)}
                    className="ovo-btn text-xs"
                    style={{ padding: "0.15rem 0.55rem" }}
                  >
                    {t("automations.runs")}
                  </button>
                  <ModelPicker
                    triggerTestId={`job-model-${job.id}`}
                    popoverTestId={`job-model-${job.id}-popover`}
                    ariaLabel={`${job.name} ${t("automations.model")}`}
                    allowEmpty
                    compact
                    emptyLabel={t("automations.defaultModel")}
                    groups={modelGroups}
                    value={
                      job.model_connection_id && job.model_name
                        ? `${job.model_connection_id}::${job.model_name}`
                        : ""
                    }
                    onChange={async (next) => {
                      if (!personalTeam) return;
                      const parsed = parseEncodedModel(next);
                      try {
                        await api.updateAutomation(personalTeam.id, job.id, parsed);
                        await refresh();
                      } catch (err) {
                        setError(err instanceof Error ? err.message : String(err));
                      }
                    }}
                  />
                  <button
                    type="button"
                    onClick={async () => {
                      if (!personalTeam) return;
                      try {
                        await api.deleteAutomation(personalTeam.id, job.id);
                        await refresh();
                      } catch (err) {
                        setError(err instanceof Error ? err.message : String(err));
                      }
                    }}
                    className="ml-auto ovo-btn-ghost ovo-btn-danger text-xs"
                    style={{ padding: "0.15rem 0.55rem" }}
                  >
                    {t("common.delete")}
                  </button>
                </div>
                {expandedJobId === job.id && (
                  <div
                    className="mt-2.5 border-t pt-2.5"
                    data-testid={`run-list-${job.id}`}
                    style={{ borderColor: "var(--border)" }}
                  >
                    {runsLoadingJobId === job.id && (
                      <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
                        {t("common.loading")}
                      </div>
                    )}
                    {runsLoadingJobId !== job.id &&
                      (runsByJob[job.id]?.length ?? 0) === 0 && (
                        <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
                          {t("automations.noRuns")}
                        </div>
                      )}
                    {(runsByJob[job.id] ?? []).map((run) => (
                      <RunHistoryItem
                        key={run.id}
                        run={run}
                        approving={approvingRunId === run.id}
                        t={t}
                        onApprove={approveRun}
                      />
                    ))}
                  </div>
                )}
              </div>
            );
          })}
        </div>

        {/* External triggers (webhooks) — Ask OvO first, manual setup collapsed */}
        <h2
          className="mb-1 mt-6 text-base font-semibold"
          style={{ color: "var(--ink-primary)" }}
        >
          {t("automations.externalTriggers")}
        </h2>
        <p className="mb-2 text-xs" style={{ color: "var(--ink-muted)" }}>
          {t("automations.webhookIntro")}
        </p>
        <button
          type="button"
          data-testid="webhook-ask-ovo"
          onClick={askOvoForWebhook}
          className="ovo-btn-primary mb-3 text-xs"
        >
          {t("automations.askOvoCta")}
        </button>

        <details data-testid="webhook-manual-setup">
          <summary
            className="cursor-pointer text-xs font-semibold"
            style={{ color: "var(--ink-secondary)" }}
          >
            {t("automations.manualSetup")}
          </summary>

          {/* New webhook form — explicit labels + helper text */}
          <div className="ovo-panel mb-3 mt-2 grid gap-2.5 p-3.5 sm:grid-cols-3">
            <div>
              <label htmlFor="hook-name" className="ovo-label">
                {t("automations.hookName")}
              </label>
              <input
                id="hook-name"
                data-testid="hook-name"
                value={newHook.name}
                onChange={(event) => setNewHook({ ...newHook, name: event.target.value })}
                aria-describedby="hook-name-hint"
                className="ovo-input"
              />
              <p id="hook-name-hint" className="ovo-hint">
                {t("automations.hookNameHint")}
              </p>
            </div>
            <div>
              <label htmlFor="hook-events" className="ovo-label">
                events
              </label>
              <input
                id="hook-events"
                data-testid="hook-events"
                value={newHook.events}
                onChange={(event) => setNewHook({ ...newHook, events: event.target.value })}
                aria-describedby="hook-events-hint"
                className="ovo-input"
              />
              <p id="hook-events-hint" className="ovo-hint">
                {t("automations.eventsHint")}
              </p>
            </div>
            <div className="flex items-end">
              <button
                type="button"
                data-testid="hook-create"
                disabled={!newHook.name.trim()}
                onClick={() => void createHook()}
                className="ovo-btn-primary text-xs"
              >
                {t("common.save")}
              </button>
            </div>
          </div>

          {hookSecret && (
            <div
              className="ovo-panel mb-2 flex flex-wrap items-center gap-2 p-2.5 text-xs"
              style={{ borderLeft: "3px solid var(--warn)" }}
            >
              <span style={{ color: "var(--ink-secondary)" }}>{t("tokens.plaintextOnce")}</span>
              <code className="break-all" data-testid="hook-secret">
                {hookSecret}
              </code>
              <button
                type="button"
                data-testid="hook-secret-copy"
                onClick={() => void copyText(hookSecret, "hook-secret")}
                className="ovo-btn text-xs"
                style={{ padding: "0.15rem 0.5rem" }}
              >
                {copiedKey === "hook-secret" ? <IconCheck size={12} /> : <IconCopy size={12} />}
                {copiedKey === "hook-secret" ? t("tokens.copied") : t("tokens.copy")}
              </button>
            </div>
          )}

          <div className="space-y-2">
            {webhooks.map((hook) => {
              const ingressUrl = `${window.location.origin}/api/v2/webhooks/in/${hook.id}`;
              const isEditing = editingHookId === hook.id;
              return (
                <div
                  key={hook.id}
                  data-testid={`webhook-${hook.id}`}
                  className="ovo-panel space-y-1.5 p-3.5"
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-medium" style={{ color: "var(--ink-primary)" }}>
                      {hook.name}
                    </span>
                    <span className="ovo-badge">
                      {hook.enabled ? t("automations.enabled") : t("automations.disabled")}
                    </span>
                    <span className="text-xs" style={{ color: "var(--ink-muted)" }}>
                      {hook.events.join(", ")}
                    </span>
                    <span className="ml-auto text-[11px]" style={{ color: "var(--ink-muted)" }}>
                      {hook.secret_set ? hook.secret_masked : "no secret"}
                    </span>
                    <button
                      type="button"
                      data-testid={`webhook-toggle-${hook.id}`}
                      onClick={async () => {
                        if (!personalTeam) return;
                        try {
                          await api.updateWebhook(personalTeam.id, hook.id, {
                            enabled: !hook.enabled,
                          });
                          await refresh();
                        } catch (err) {
                          setError(err instanceof Error ? err.message : String(err));
                        }
                      }}
                      className="ovo-btn-ghost text-xs"
                      style={{ padding: "0.15rem 0.5rem" }}
                    >
                      {hook.enabled ? t("automations.disable") : t("automations.enable")}
                    </button>
                    <button
                      type="button"
                      data-testid={`webhook-edit-${hook.id}`}
                      onClick={() => {
                        if (isEditing) {
                          setEditingHookId(null);
                        } else {
                          setEditingHookId(hook.id);
                          setEditHookDraft({
                            name: hook.name,
                            events: hook.events.join(", "),
                          });
                        }
                      }}
                      className="ovo-btn-ghost text-xs"
                      style={{ padding: "0.15rem 0.5rem" }}
                    >
                      {isEditing ? t("common.cancel") : t("automations.edit")}
                    </button>
                    <button
                      type="button"
                      onClick={async () => {
                        if (!activeTeam) return;
                        try {
                          await api.deleteWebhook(activeTeam.id, hook.id);
                          await refresh();
                        } catch (err) {
                          setError(err instanceof Error ? err.message : String(err));
                        }
                      }}
                      className="ovo-btn-ghost ovo-btn-danger text-xs"
                      style={{ padding: "0.15rem 0.5rem" }}
                    >
                      {t("common.delete")}
                    </button>
                  </div>
                  {isEditing && (
                    <div className="ovo-inset grid gap-2 p-2.5 sm:grid-cols-3">
                      <input
                        data-testid={`webhook-edit-name-${hook.id}`}
                        value={editHookDraft.name}
                        onChange={(event) =>
                          setEditHookDraft((cur) => ({ ...cur, name: event.target.value }))
                        }
                        className="ovo-input text-xs"
                        aria-label={t("automations.hookName")}
                      />
                      <input
                        data-testid={`webhook-edit-events-${hook.id}`}
                        value={editHookDraft.events}
                        onChange={(event) =>
                          setEditHookDraft((cur) => ({ ...cur, events: event.target.value }))
                        }
                        className="ovo-input text-xs"
                        aria-label="events"
                      />
                      <div className="flex items-center gap-1.5">
                        <button
                          type="button"
                          data-testid={`webhook-edit-save-${hook.id}`}
                          disabled={!editHookDraft.name.trim()}
                          onClick={async () => {
                            if (!personalTeam) return;
                            try {
                              const events = editHookDraft.events
                                .split(",")
                                .map((part) => part.trim())
                                .filter(Boolean);
                              await api.updateWebhook(personalTeam.id, hook.id, {
                                name: editHookDraft.name.trim(),
                                events: events.length > 0 ? events : ["*"],
                              });
                              setEditingHookId(null);
                              await refresh();
                            } catch (err) {
                              setError(err instanceof Error ? err.message : String(err));
                            }
                          }}
                          className="ovo-btn-primary text-xs"
                          style={{ padding: "0.15rem 0.6rem" }}
                        >
                          {t("common.save")}
                        </button>
                      </div>
                    </div>
                  )}
                  <div className="flex flex-wrap items-center gap-2 text-xs" style={{ color: "var(--ink-secondary)" }}>
                    <code
                      className="break-all rounded-md px-1.5 py-0.5"
                      style={{ backgroundColor: "var(--bg-subtle)", border: "1px solid var(--border)" }}
                      data-testid={`webhook-url-${hook.id}`}
                    >
                      {ingressUrl}
                    </code>
                    <button
                      type="button"
                      data-testid={`webhook-copy-url-${hook.id}`}
                      onClick={() => void copyText(ingressUrl, `url-${hook.id}`)}
                      className="ovo-btn text-xs"
                      style={{ padding: "0.15rem 0.5rem" }}
                    >
                      {copiedKey === `url-${hook.id}` ? <IconCheck size={12} /> : <IconCopy size={12} />}
                      {copiedKey === `url-${hook.id}` ? t("tokens.copied") : t("automations.copyUrl")}
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        </details>
      </div>
    </div>
  );
}