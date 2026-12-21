/**
 * Automations page: JetStream cron/dream/heartbeat jobs + inbound webhooks.
 *
 * Step 6: centered max-w-5xl layout, explicit labels + helper text on every
 * input, and copyable webhook callback URLs & secrets.
 */

import { useCallback, useEffect, useState } from "react";

import { IconCheck, IconCopy } from "../components/Icons";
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
  const [copiedKey, setCopiedKey] = useState<string | null>(null);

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
    <div className="h-full overflow-auto" data-testid="automations-page">
      <div className="mx-auto w-full max-w-5xl px-4 py-5">
        <h2 className="mb-3 text-base font-semibold" style={{ color: "var(--ink-primary)" }}>
          {t("automations.jobs")}
        </h2>
        {error && (
          <div className="mb-2 text-sm" style={{ color: "var(--danger)" }}>
            {error}
          </div>
        )}

        {/* New job form — explicit labels + helper text */}
        <div className="ovo-panel mb-4 space-y-2.5 p-3.5">
          <div className="grid gap-2.5 sm:grid-cols-2">
            <div>
              <label htmlFor="job-name" className="ovo-label">
                {t("automations.newJob")}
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
              <label htmlFor="job-kind" className="ovo-label">
                {t("automations.kind")}
              </label>
              <select
                id="job-kind"
                data-testid="job-kind"
                value={newJob.kind}
                onChange={(event) => setNewJob({ ...newJob, kind: event.target.value })}
                aria-describedby="job-kind-hint"
                className="ovo-input"
              >
                <option value="cron">cron</option>
                <option value="dream">dream</option>
                <option value="heartbeat">heartbeat</option>
              </select>
              <p id="job-kind-hint" className="ovo-hint">
                {t("automations.kindHint")}
              </p>
            </div>
          </div>
          {newJob.kind === "cron" && (
            <div className="grid gap-2.5 sm:grid-cols-2">
              <div>
                <label htmlFor="job-cron" className="ovo-label">
                  {t("automations.cron")}
                </label>
                <input
                  id="job-cron"
                  data-testid="job-cron"
                  value={newJob.cron}
                  onChange={(event) => setNewJob({ ...newJob, cron: event.target.value })}
                  aria-describedby="job-cron-hint"
                  className="ovo-input font-mono"
                />
                <p id="job-cron-hint" className="ovo-hint">
                  {t("automations.cronHint")}
                </p>
              </div>
              <div>
                <label htmlFor="job-prompt" className="ovo-label">
                  prompt
                </label>
                <input
                  id="job-prompt"
                  data-testid="job-prompt"
                  value={newJob.prompt}
                  onChange={(event) => setNewJob({ ...newJob, prompt: event.target.value })}
                  aria-describedby="job-prompt-hint"
                  className="ovo-input"
                />
                <p id="job-prompt-hint" className="ovo-hint">
                  {t("automations.promptHint")}
                </p>
              </div>
            </div>
          )}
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
          {jobs.map((job) => (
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
                {job.cron_expression && (
                  <span className="font-mono text-xs" style={{ color: "var(--ink-muted)" }}>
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
                  className="ovo-btn text-xs"
                  style={{ padding: "0.15rem 0.55rem" }}
                >
                  {job.enabled ? "⏸" : "▶"} {t("automations.enabled")}
                </button>
                <button
                  type="button"
                  data-testid={`job-runs-${job.id}`}
                  onClick={() => void openRuns(job.id)}
                  className="ovo-btn text-xs"
                  style={{ padding: "0.15rem 0.55rem" }}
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
                  className="ml-auto ovo-btn-ghost ovo-btn-danger text-xs"
                  style={{ padding: "0.15rem 0.55rem" }}
                >
                  {t("common.delete")}
                </button>
              </div>
            </div>
          ))}
        </div>

        {runs.length > 0 && (
          <div className="mt-4" data-testid="run-list">
            <div className="mb-2 text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
              {t("automations.runs")}
            </div>
            {runs.map((run) => (
              <div
                key={run.id}
                className="ovo-panel mb-1 p-2 text-xs"
                style={{ color: "var(--ink-secondary)" }}
              >
                <span className="font-mono">#{run.attempt}</span>{" "}
                <span
                  style={{
                    color:
                      run.status === "succeeded"
                        ? "var(--ok)"
                        : run.status === "failed"
                          ? "var(--danger)"
                          : run.status === "dead_lettered"
                            ? "var(--warn)"
                            : "var(--ink-muted)",
                  }}
                >
                  {run.status}
                </span>
                {run.error && (
                  <span className="ml-2" style={{ color: "var(--ink-muted)" }}>
                    {run.error}
                  </span>
                )}
              </div>
            ))}
          </div>
        )}

        <h2
          className="mb-1 mt-6 text-base font-semibold"
          style={{ color: "var(--ink-primary)" }}
        >
          {t("automations.webhooks")}
        </h2>
        <p className="mb-3 text-xs" style={{ color: "var(--ink-muted)" }}>
          {t("automations.webhookHint")}
        </p>

        {/* New webhook form — explicit labels + helper text */}
        <div className="ovo-panel mb-3 grid gap-2.5 p-3.5 sm:grid-cols-3">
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
                  <span className="text-xs" style={{ color: "var(--ink-muted)" }}>
                    {hook.events.join(", ")}
                  </span>
                  <span className="ml-auto text-[11px]" style={{ color: "var(--ink-muted)" }}>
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
                    className="ovo-btn-ghost ovo-btn-danger text-xs"
                    style={{ padding: "0.15rem 0.5rem" }}
                  >
                    {t("common.delete")}
                  </button>
                </div>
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
      </div>
    </div>
  );
}