/** Automations page: JetStream cron/dream/heartbeat jobs + inbound webhooks. */

import { useCallback, useEffect, useState } from "react";

import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import type { AutomationJob, AutomationRun, Webhook } from "../lib/types";
import { useTeams } from "../state/teams";

export function AutomationsPage() {
  const { t } = useI18n();
  const { activeTeam } = useTeams();
  const [jobs, setJobs] = useState<AutomationJob[]>([]);
  const [runs, setRuns] = useState<AutomationRun[]>([]);
  const [webhooks, setWebhooks] = useState<Webhook[]>([]);
  const [newJob, setNewJob] = useState({ kind: "cron", name: "", cron: "* * * * *", prompt: "" });
  const [newHook, setNewHook] = useState({ name: "", events: "" });
  const [hookSecret, setHookSecret] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    if (!activeTeam) return;
    try {
      setJobs(await api.listAutomations(activeTeam.id));
      setWebhooks(await api.listWebhooks(activeTeam.id));
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [activeTeam]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const openRuns = async (jobId: string) => {
    if (!activeTeam) return;
    try {
      setRuns(await api.listAutomationRuns(activeTeam.id, jobId));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  // QA P2-2: every form action reports failures in the UI (no silent
  // unhandled promise rejections — e.g. invalid cron -> 422 invalid_cron).
  const createJob = async () => {
    if (!activeTeam || !newJob.name.trim()) return;
    // cron_expression is required for every kind (validated 5-field cron);
    // the `prompt` is mandatory for `cron` jobs.
    const payload: Record<string, unknown> = {
      kind: newJob.kind,
      name: newJob.name.trim(),
      cron_expression: newJob.cron || "* * * * *",
    };
    if (newJob.kind === "cron") payload.prompt = newJob.prompt;
    try {
      await api.createAutomation(activeTeam.id, payload);
      setNewJob({ kind: "cron", name: "", cron: "* * * * *", prompt: "" });
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const createHook = async () => {
    if (!activeTeam || !newHook.name.trim()) return;
    try {
      const hook = await api.createWebhook(activeTeam.id, {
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

  return (
    <div className="h-full overflow-auto p-4" data-testid="automations-page">
      <h2 className="mb-3 text-lg font-semibold text-slate-800 dark:text-slate-100">
        {t("automations.jobs")}
      </h2>
      {error && <div className="mb-2 text-sm text-rose-600">{error}</div>}

      <div className="mb-4 space-y-2 rounded-xl bg-white p-3 shadow-sm dark:bg-slate-900">
        <div className="flex flex-wrap gap-2">
          <input
            data-testid="job-name"
            value={newJob.name}
            onChange={(event) => setNewJob({ ...newJob, name: event.target.value })}
            placeholder={t("automations.newJob")}
            className="flex-1 rounded border border-slate-300 p-2 text-sm dark:border-slate-600 dark:bg-slate-800"
          />
          <select
            data-testid="job-kind"
            value={newJob.kind}
            onChange={(event) => setNewJob({ ...newJob, kind: event.target.value })}
            className="rounded border border-slate-300 p-2 text-sm dark:border-slate-600 dark:bg-slate-800"
          >
            <option value="cron">cron</option>
            <option value="dream">dream</option>
            <option value="heartbeat">heartbeat</option>
          </select>
          {newJob.kind === "cron" && (
            <>
              <input
                data-testid="job-cron"
                value={newJob.cron}
                onChange={(event) => setNewJob({ ...newJob, cron: event.target.value })}
                className="w-32 rounded border border-slate-300 p-2 text-sm dark:border-slate-600 dark:bg-slate-800"
              />
              <input
                data-testid="job-prompt"
                value={newJob.prompt}
                onChange={(event) => setNewJob({ ...newJob, prompt: event.target.value })}
                placeholder="prompt"
                className="flex-1 rounded border border-slate-300 p-2 text-sm dark:border-slate-600 dark:bg-slate-800"
              />
            </>
          )}
          <button
            type="button"
            data-testid="job-create"
            onClick={() => void createJob()}
            className="rounded bg-brand-600 px-3 py-2 text-sm text-white"
          >
            {t("common.save")}
          </button>
        </div>
      </div>

      <div className="space-y-2">
        {jobs.map((job) => (
          <div
            key={job.id}
            data-testid={`job-${job.id}`}
            className="rounded-xl bg-white p-3 shadow-sm dark:bg-slate-900"
          >
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-medium text-slate-800 dark:text-slate-100">{job.name}</span>
              <span className="rounded bg-slate-100 px-1.5 text-xs text-slate-500 dark:bg-slate-800">
                {job.kind}
              </span>
              {job.cron_expression && (
                <span className="font-mono text-xs text-slate-400">{job.cron_expression}</span>
              )}
              <span className="ml-auto text-xs text-slate-400">
                {t("automations.attempts")}: {job.attempts} ·{" "}
                {t("automations.consecutiveFailures")}: {job.consecutive_failures}/{job.max_failures}
              </span>
            </div>
            {job.last_error && (
              <div className="mt-1 truncate text-xs text-rose-600">{job.last_error}</div>
            )}
            <div className="mt-2 flex flex-wrap gap-2">
              <button
                type="button"
                data-testid={`job-toggle-${job.id}`}
                onClick={async () => {
                  if (!activeTeam) return;
                  try {
                    await api.updateAutomation(activeTeam.id, job.id, { enabled: !job.enabled });
                    await refresh();
                  } catch (err) {
                    setError(err instanceof Error ? err.message : String(err));
                  }
                }}
                className="rounded bg-slate-100 px-2 py-1 text-xs dark:bg-slate-800 dark:text-slate-200"
              >
                {job.enabled ? "⏸" : "▶"} {t("automations.enabled")}
              </button>
              <button
                type="button"
                data-testid={`job-runs-${job.id}`}
                onClick={() => void openRuns(job.id)}
                className="rounded bg-slate-100 px-2 py-1 text-xs dark:bg-slate-800 dark:text-slate-200"
              >
                {t("automations.runs")}
              </button>
              <button
                type="button"
                onClick={async () => {
                  if (!activeTeam) return;
                  try {
                    await api.deleteAutomation(activeTeam.id, job.id);
                    await refresh();
                  } catch (err) {
                    setError(err instanceof Error ? err.message : String(err));
                  }
                }}
                className="ml-auto text-xs text-rose-600 hover:underline"
              >
                {t("common.delete")}
              </button>
            </div>
          </div>
        ))}
      </div>

      {runs.length > 0 && (
        <div className="mt-4" data-testid="run-list">
          <div className="mb-2 text-sm font-semibold text-slate-700 dark:text-slate-200">
            {t("automations.runs")}
          </div>
          {runs.map((run) => (
            <div key={run.id} className="mb-1 rounded bg-white p-2 text-xs dark:bg-slate-900">
              <span className="font-mono">#{run.attempt}</span>{" "}
              <span
                className={
                  run.status === "succeeded"
                    ? "text-emerald-600"
                    : run.status === "failed"
                      ? "text-rose-600"
                      : run.status === "dead_lettered"
                        ? "text-amber-600"
                        : "text-slate-500"
                }
              >
                {run.status}
              </span>
              {run.error && <span className="ml-2 text-slate-400">{run.error}</span>}
            </div>
          ))}
        </div>
      )}

      <h2 className="mb-2 mt-6 text-lg font-semibold text-slate-800 dark:text-slate-100">
        {t("automations.webhooks")}
      </h2>
      <div className="mb-3 flex flex-wrap gap-2">
        <input
          data-testid="hook-name"
          value={newHook.name}
          onChange={(event) => setNewHook({ ...newHook, name: event.target.value })}
          placeholder="hook name"
          className="flex-1 rounded border border-slate-300 p-2 text-sm dark:border-slate-600 dark:bg-slate-800"
        />
        <input
          data-testid="hook-events"
          value={newHook.events}
          onChange={(event) => setNewHook({ ...newHook, events: event.target.value })}
          placeholder="events (comma separated)"
          className="flex-1 rounded border border-slate-300 p-2 text-sm dark:border-slate-600 dark:bg-slate-800"
        />
        <button
          type="button"
          data-testid="hook-create"
          onClick={() => void createHook()}
          className="rounded bg-brand-600 px-3 py-2 text-sm text-white"
        >
          {t("common.save")}
        </button>
      </div>
      {hookSecret && (
        <div className="mb-2 flex flex-wrap items-center gap-2 rounded border border-amber-300 bg-amber-50 p-2 text-xs dark:border-amber-700 dark:bg-amber-950">
          <span>{t("tokens.plaintextOnce")}</span>
          <code className="break-all" data-testid="hook-secret">{hookSecret}</code>
          <button
            type="button"
            data-testid="hook-secret-copy"
            onClick={() => void navigator.clipboard?.writeText(hookSecret)}
            className="rounded border border-amber-400 px-2 py-0.5 text-xs hover:bg-amber-100 dark:border-amber-600 dark:hover:bg-amber-900"
          >
            Copy
          </button>
        </div>
      )}
      <div className="space-y-2">
        {webhooks.map((hook) => {
          const ingressUrl = `${window.location.origin}/api/v2/webhooks/in/${hook.id}`;
          return (
          <div
            key={hook.id}
            data-testid={`webhook-${hook.id}`}
            className="space-y-1.5 rounded-xl bg-white p-3 shadow-sm dark:bg-slate-900"
          >
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-medium text-slate-800 dark:text-slate-100">{hook.name}</span>
              <span className="text-xs text-slate-400">{hook.events.join(", ")}</span>
              <span className="ml-auto text-xs text-slate-400">
                {hook.secret_set ? hook.secret_masked : "no secret"}
              </span>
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
                className="text-xs text-rose-600 hover:underline"
              >
                {t("common.delete")}
              </button>
            </div>
            <div className="flex flex-wrap items-center gap-2 text-xs text-slate-500 dark:text-slate-400">
              <code
                className="break-all rounded bg-slate-100 px-1.5 py-0.5 dark:bg-slate-800"
                data-testid={`webhook-url-${hook.id}`}
              >
                {ingressUrl}
              </code>
              <button
                type="button"
                onClick={() => void navigator.clipboard?.writeText(ingressUrl)}
                className="rounded border border-slate-300 px-2 py-0.5 hover:bg-slate-100 dark:border-slate-600 dark:hover:bg-slate-800"
              >
                Copy URL
              </button>
            </div>
          </div>
          );
        })}
      </div>
    </div>
  );
}