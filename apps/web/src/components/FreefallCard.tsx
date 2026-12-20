/**
 * "使用 Freefall 增强 Computer Use" one-click guidance card (desktop only).
 *
 * RED LINE honoured: Freefall source is NEVER bundled — the card detects the
 * local `freefall` / `uv` / `python` environment and mounts `freefall mcp`
 * onto the Device MCP manager with one click; the cloud Agent then reaches
 * Freefall desktop control through `target_device` routing.
 */

import { useCallback, useEffect, useState } from "react";

import { useI18n } from "../lib/i18n";
import { useDesktop, type FreefallStatusOut } from "../lib/desktop";

export function FreefallCard() {
  const { t } = useI18n();
  const { available, api } = useDesktop();
  const [status, setStatus] = useState<FreefallStatusOut | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    if (!api) return;
    try {
      setStatus(await api.freefallStatus());
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [api]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  if (!available || !api) return null;

  const environment = status?.environment ?? null;

  const chip = (label: string, present: boolean) => (
    <span
      key={label}
      className={
        present
          ? "rounded-full bg-emerald-100 px-2 py-0.5 text-xs text-emerald-700 dark:bg-emerald-900 dark:text-emerald-200"
          : "rounded-full bg-slate-100 px-2 py-0.5 text-xs text-slate-500 dark:bg-slate-800 dark:text-slate-400"
      }
    >
      {label}: {present ? t("common.yes") : t("common.no")}
    </span>
  );

  const mount = async () => {
    setBusy(true);
    setError(null);
    try {
      const result = await api.freefallMount();
      setStatus(result);
      if (!result.ok && result.error) setError(result.error);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const unmount = async () => {
    setBusy(true);
    try {
      await api.freefallUnmount();
      await refresh();
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      data-testid="freefall-card"
      className="rounded-xl border border-violet-200 bg-white p-4 shadow-sm dark:border-violet-800 dark:bg-slate-900"
    >
      <div className="mb-2 flex items-center gap-2">
        <span className="text-lg">🪂</span>
        <span className="text-sm font-semibold text-slate-800 dark:text-slate-100">
          {t("freefall.title")}
        </span>
        <span
          data-testid="freefall-mounted-badge"
          className={
            status?.mounted
              ? "ml-auto rounded-full bg-emerald-100 px-2 py-0.5 text-xs text-emerald-700 dark:bg-emerald-900 dark:text-emerald-200"
              : "ml-auto rounded-full bg-slate-100 px-2 py-0.5 text-xs text-slate-500 dark:bg-slate-800 dark:text-slate-400"
          }
        >
          {status?.mounted ? t("freefall.mounted") : t("freefall.notMounted")}
        </span>
      </div>

      <div className="mb-3 flex flex-wrap gap-2" data-testid="freefall-environment">
        {environment ? (
          <>
            {chip("freefall", environment.freefall)}
            {chip("uv", environment.uv)}
            {chip("python", environment.python)}
          </>
        ) : (
          <span className="text-xs text-slate-400">{t("common.loading")}</span>
        )}
      </div>

      {environment && !status?.mounted && (
        <p className="mb-3 text-xs text-slate-500" data-testid="freefall-guidance">
          {environment.guidance}
        </p>
      )}

      {error && <div className="mb-2 text-xs text-rose-600">{error}</div>}

      <div className="flex gap-2">
        {!status?.mounted ? (
          <button
            type="button"
            data-testid="freefall-mount-button"
            disabled={busy}
            onClick={() => void mount()}
            className="rounded-lg bg-violet-600 px-3 py-1.5 text-sm text-white hover:bg-violet-700 disabled:opacity-50"
          >
            {t("freefall.mount")}
          </button>
        ) : (
          <>
            <button
              type="button"
              data-testid="freefall-unmount-button"
              disabled={busy}
              onClick={() => void unmount()}
              className="rounded-lg bg-slate-100 px-3 py-1.5 text-sm text-slate-700 hover:bg-slate-200 disabled:opacity-50 dark:bg-slate-800 dark:text-slate-200"
            >
              {t("freefall.unmount")}
            </button>
            <span className="self-center text-xs text-slate-400">
              {t("freefall.command")}: {status?.command ?? "-"}
            </span>
          </>
        )}
      </div>
    </div>
  );
}