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
      className="flex items-center gap-1.5 rounded-lg px-1.5 py-1"
      style={{
        backgroundColor: "var(--bg-subtle)",
        border: "1px solid var(--border)",
      }}
    >
      <button
        type="button"
        data-testid="cobrowser-toggle"
        onClick={() => void api.cobrowserSetVisible(!state.visible)}
        className="ovo-btn-ghost text-xs"
        style={{ padding: "0.15rem 0.45rem" }}
        title={state.visible ? t("cobrowser.hide") : t("cobrowser.show")}
      >
        {t("cobrowser.title")}
      </button>

      {state.visible && (
        <input
          type="range"
          min={15}
          max={80}
          value={state.widthPercent}
          data-testid="cobrowser-width"
          onChange={(event) => void api.cobrowserSetWidth(Number(event.target.value))}
          className="w-24"
          style={{ accentColor: "var(--accent)" }}
          title={t("cobrowser.width")}
        />
      )}

      <button
        type="button"
        data-testid="cobrowser-takeover"
        onClick={() => void (humanActive ? api.cobrowserHandBack() : api.cobrowserTakeover())}
        className="ovo-btn text-xs"
        style={
          humanActive
            ? {
                backgroundColor: "var(--accent-soft)",
                borderColor: "var(--accent)",
                color: "var(--accent-ink)",
                padding: "0.15rem 0.5rem",
              }
            : { padding: "0.15rem 0.5rem" }
        }
        title={humanActive ? t("cobrowser.handBack") : t("cobrowser.takeover")}
      >
        {humanActive ? t("cobrowser.handBack") : t("cobrowser.takeover")}
      </button>

      {humanActive && (
        <span
          data-testid="cobrowser-human-active"
          className="rounded-full px-2 py-0.5 text-[10px] font-semibold"
          style={{ backgroundColor: "var(--warn-soft)", color: "var(--warn)" }}
        >
          human_takeover_active
        </span>
      )}
    </div>
  );
}