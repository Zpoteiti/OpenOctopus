/** Observability page: the SINGLE tracing channel — self-hosted Langfuse v3. */

import { useI18n } from "../lib/i18n";

/** Langfuse UI port (deploy/docker-compose.yml publishes 127.0.0.1:3005). */
export const LANGFUSE_ORIGIN = "http://127.0.0.1:3005";

export function ObservabilityPage() {
  const { t } = useI18n();
  return (
    <div className="h-full overflow-auto p-4" data-testid="observability-page">
      <h2 className="mb-2 text-lg font-semibold text-slate-800 dark:text-slate-100">
        {t("observability.langfuse")}
      </h2>
      <p className="mb-4 max-w-xl text-sm text-slate-500">{t("observability.langfuseHint")}</p>
      <a
        href={LANGFUSE_ORIGIN}
        target="_blank"
        rel="noreferrer"
        data-testid="langfuse-link"
        className="inline-flex items-center gap-2 rounded-lg bg-brand-600 px-4 py-2 text-sm font-medium text-white hover:bg-brand-700"
      >
        {t("observability.open")} ↗
      </a>
      <div className="mt-4 rounded-xl bg-white p-4 text-xs text-slate-500 shadow-sm dark:bg-slate-900">
        <div className="font-mono">{LANGFUSE_ORIGIN}</div>
        <div className="mt-1">
          Traces, token cost and deepagents-evals all flow through Langfuse —
          no second tracing backend, ever.
        </div>
      </div>
    </div>
  );
}