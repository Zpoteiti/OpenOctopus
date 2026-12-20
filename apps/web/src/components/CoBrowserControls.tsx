/**
 * Co-Browser control strip (desktop only): show/hide the split panel, drag
 * its width, and the one-click "接管操作 ↔ 交回 OvO" takeover lock.
 *
 * While a human holds the lock (login / CAPTCHA in the SAME window), the
 * badge shows `human_takeover_active` and Agent browser commands pause;
 * handing back resumes instantly with the latest login state (persistent
 * cookie partition).
 */

import { useCallback, useEffect, useState } from "react";

import { useI18n } from "../lib/i18n";
import { useDesktop, type CoBrowserStateOut } from "../lib/desktop";

export function CoBrowserControls() {
  const { t } = useI18n();
  const { available, api } = useDesktop();
  const [state, setState] = useState<CoBrowserStateOut | null>(null);

  const refresh = useCallback(async () => {
    if (!api) return;
    try {
      setState(await api.cobrowserState());
    } catch {
      // non-fatal: the strip simply stays hidden until the next event
    }
  }, [api]);

  useEffect(() => {
    if (!api) return;
    void refresh();
    const unsubscribe = api.onCoBrowserStatus(() => {
      void refresh();
    });
    return unsubscribe;
  }, [api, refresh]);

  if (!available || !api || !state) return null;

  const humanActive = state.takeover === "human_takeover";

  return (
    <div
      data-testid="cobrowser-controls"
      className="flex items-center gap-2 rounded-lg bg-white/70 px-2 py-1 dark:bg-slate-800/70"
    >
      <button
        type="button"
        data-testid="cobrowser-toggle"
        onClick={() => void api.cobrowserSetVisible(!state.visible)}
        className="rounded px-2 py-0.5 text-xs text-slate-600 hover:bg-slate-100 dark:text-slate-300 dark:hover:bg-slate-700"
        title={state.visible ? t("cobrowser.hide") : t("cobrowser.show")}
      >
        {state.visible ? "🧩⏻" : "🧩"} {t("cobrowser.title")}
      </button>

      {state.visible && (
        <input
          type="range"
          min={15}
          max={80}
          value={state.widthPercent}
          data-testid="cobrowser-width"
          onChange={(event) => void api.cobrowserSetWidth(Number(event.target.value))}
          className="w-24 accent-brand-600"
          title={t("cobrowser.width")}
        />
      )}

      <button
        type="button"
        data-testid="cobrowser-takeover"
        onClick={() => void (humanActive ? api.cobrowserHandBack() : api.cobrowserTakeover())}
        className={
          humanActive
            ? "rounded bg-violet-600 px-2 py-0.5 text-xs text-white"
            : "rounded bg-slate-100 px-2 py-0.5 text-xs text-slate-600 hover:bg-slate-200 dark:bg-slate-700 dark:text-slate-200"
        }
        title={humanActive ? t("cobrowser.handBack") : t("cobrowser.takeover")}
      >
        {humanActive ? t("cobrowser.handBack") : t("cobrowser.takeover")}
      </button>

      {humanActive && (
        <span
          data-testid="cobrowser-human-active"
          className="rounded-full bg-violet-100 px-2 py-0.5 text-[10px] font-semibold text-violet-700 dark:bg-violet-900 dark:text-violet-200"
        >
          human_takeover_active
        </span>
      )}
    </div>
  );
}