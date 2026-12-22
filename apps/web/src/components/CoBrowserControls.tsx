/**
 * Co-Browser control (desktop only): a single browser-icon toggle that
 * shows/hides the split panel, plus a compact `human_takeover_active` pill
 * that ONLY appears while the panel is open and a human holds the lock —
 * one tap hands the browser back to OvO.
 *
 * While a human holds the lock (login / CAPTCHA in the SAME window), Agent
 * browser commands pause; handing back resumes instantly with the latest
 * login state (persistent cookie partition).
 */

import { useCallback, useEffect, useState } from "react";

import { useI18n } from "../lib/i18n";
import { useDesktop, type CoBrowserStateOut } from "../lib/desktop";

/** Crisp browser-window glyph (stroke inherits `currentColor`). */
function BrowserIcon() {
  return (
    <svg
      viewBox="0 0 16 16"
      width={16}
      height={16}
      fill="none"
      stroke="currentColor"
      strokeWidth={1.5}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className="shrink-0"
    >
      <rect x="1.75" y="2.75" width="12.5" height="10.5" rx="2" />
      <path d="M1.75 5.75h12.5" />
      <path d="M4.25 4.25h.01M6.25 4.25h.01" />
    </svg>
  );
}

export function CoBrowserControls() {
  const { t } = useI18n();
  const { available, api } = useDesktop();
  const [state, setState] = useState<CoBrowserStateOut | null>(null);

  const refresh = useCallback(async () => {
    if (!api) return;
    try {
      setState(await api.cobrowserState());
    } catch {
      // non-fatal: the control simply stays hidden until the next event
    }
  }, [api]);

  useEffect(() => {
    if (!api) return undefined;
    void refresh();
    const unsubscribe = api.onCoBrowserStatus(() => {
      void refresh();
    });
    return unsubscribe;
  }, [api, refresh]);

  if (!available || !api || !state) return null;

  const humanActive = state.takeover === "human_takeover";
  const showTakeover = state.visible && humanActive;

  return (
    <div
      data-testid="cobrowser-controls"
      className="flex items-center gap-1.5"
    >
      <button
        type="button"
        data-testid="cobrowser-toggle"
        aria-pressed={state.visible}
        aria-label={state.visible ? t("cobrowser.hide") : t("cobrowser.show")}
        onClick={() => void api.cobrowserSetVisible(!state.visible)}
        className="ovo-btn-ghost"
        style={{
          height: "1.75rem",
          width: "1.75rem",
          padding: 0,
          borderRadius: "0.5rem",
          ...(state.visible
            ? {
                backgroundColor: "var(--accent-soft)",
                border: "1px solid var(--accent)",
                color: "var(--accent-ink)",
              }
            : { border: "1px solid transparent" }),
        }}
        title={state.visible ? t("cobrowser.hide") : t("cobrowser.show")}
      >
        <BrowserIcon />
      </button>

      {showTakeover && (
        <button
          type="button"
          data-testid="cobrowser-takeover"
          onClick={() => void api.cobrowserHandBack()}
          className="ovo-btn-ghost shrink-0 text-xs"
          style={{
            padding: "0.1rem 0.5rem 0.1rem 0.25rem",
            gap: "0.4rem",
            backgroundColor: "var(--warn-soft)",
            border: "1px solid var(--warn)",
            color: "var(--ink-primary)",
          }}
          title={t("cobrowser.handBack")}
        >
          <span
            data-testid="cobrowser-human-active"
            className="rounded-full px-1.5 py-0.5 font-mono text-[10px] font-semibold"
            style={{ backgroundColor: "var(--warn)", color: "#1a1305" }}
          >
            human_takeover_active
          </span>
          <span>{t("cobrowser.handBack")}</span>
        </button>
      )}
    </div>
  );
}
