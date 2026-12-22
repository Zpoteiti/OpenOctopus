/**
 * Desktop-only local safety card for native GUI control (Electron shell).
 *
 * Renders only inside the desktop app. The Electron main process owns the
 * authoritative state; this card mirrors it and sends config patches back:
 * - Game / Anti-Cheat Guard (default ON — protects Vanguard/EAC/BattlEye and
 *   fullscreen games from synthetic input).
 * - Local Confirmation (`confirmExecLocally`, default OFF; locked by policy).
 * - Platform caveat note, pause indicator and Emergency Stop.
 */

import { useCallback, useEffect, useState } from "react";

import { useDesktop, type DesktopControlState } from "../lib/desktop";
import { useI18n } from "../lib/i18n";

const DEFAULT_STATE: DesktopControlState = {
  allowScreen: false,
  allowInput: false,
  gameGuardEnabled: true,
  confirmExecLocally: false,
  confirmExecPolicyLocked: false,
  active: false,
  pausedByHuman: false,
  pausedReason: null,
  lastAction: null,
  platformNote: "",
};

export function DesktopControlCard() {
  const { t } = useI18n();
  const { available, api } = useDesktop();
  const [state, setState] = useState<DesktopControlState>(DEFAULT_STATE);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const mergeState = useCallback(
    (next: DesktopControlState | null | undefined): DesktopControlState => ({
      ...DEFAULT_STATE,
      ...(next ?? {}),
    }),
    [],
  );

  useEffect(() => {
    if (!available || !api || typeof api.desktopControlGetState !== "function") return undefined;
    let cancelled = false;
    void api
      .desktopControlGetState()
      .then((next) => {
        if (!cancelled) setState(mergeState(next));
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : String(err));
      });
    const unsubscribe =
      typeof api.onDesktopControlStateChanged === "function"
        ? api.onDesktopControlStateChanged((next) => {
            if (!cancelled) setState(mergeState(next));
          })
        : undefined;
    return () => {
      cancelled = true;
      unsubscribe?.();
    };
  }, [available, api, mergeState]);

  if (!available || !api || typeof api.desktopControlGetState !== "function") return null;

  const applyPatch = async (
    patch: Partial<
      Pick<
        DesktopControlState,
        "allowScreen" | "allowInput" | "gameGuardEnabled" | "confirmExecLocally"
      >
    >,
  ) => {
    setBusy(true);
    setError(null);
    try {
      const next = await api.desktopControlSetConfig(patch);
      setState(mergeState(next));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const emergencyStop = async () => {
    setBusy(true);
    setError(null);
    try {
      const next = await api.desktopControlStop();
      setState(mergeState(next));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <section
      data-testid="desktop-control-card"
      className="ovo-panel mt-4 p-3.5"
      style={{ borderLeft: "3px solid var(--warn)" }}
    >
      <div className="mb-2 flex flex-wrap items-center gap-2">
        <span className="text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
          {t("desktop.title")}
        </span>
        <span
          data-testid="desktop-control-status-badge"
          className="ovo-badge"
          style={
            state.active
              ? { backgroundColor: "var(--warn-soft)", color: "var(--warn)" }
              : state.pausedByHuman
                ? { backgroundColor: "var(--info-soft)", color: "var(--info)" }
                : undefined
          }
        >
          {state.active
            ? t("desktop.statusActive")
            : state.pausedByHuman
              ? t("desktop.statusPaused")
              : t("desktop.statusIdle")}
        </span>
      </div>

      <div className="grid gap-2.5 sm:grid-cols-2">
        <div className="ovo-inset p-2.5">
          <div className="flex items-center gap-2">
            <label
              className="flex items-center gap-1.5 text-xs font-medium"
              style={{ color: "var(--ink-secondary)" }}
            >
              <input
                type="checkbox"
                data-testid="desktop-game-guard-toggle"
                checked={state.gameGuardEnabled}
                disabled={busy}
                onChange={() =>
                  void applyPatch({ gameGuardEnabled: !state.gameGuardEnabled })
                }
              />
              {t("desktop.gameGuard")}
            </label>
            <span
              data-testid="desktop-game-guard-badge"
              className="ovo-badge ml-auto"
              style={
                state.gameGuardEnabled
                  ? { backgroundColor: "var(--ok-soft)", color: "var(--ok)" }
                  : { backgroundColor: "var(--danger-soft)", color: "var(--danger)" }
              }
            >
              {state.gameGuardEnabled ? t("desktop.on") : t("desktop.off")}
            </span>
          </div>
          <p className="ovo-hint">{t("desktop.gameGuardHint")}</p>
        </div>

        <div className="ovo-inset p-2.5">
          <div className="flex items-center gap-2">
            <label
              className="flex items-center gap-1.5 text-xs font-medium"
              style={{ color: "var(--ink-secondary)" }}
              title={
                state.confirmExecPolicyLocked ? t("desktop.confirmLockedNote") : undefined
              }
            >
              <input
                type="checkbox"
                data-testid="desktop-confirm-exec-toggle"
                checked={state.confirmExecLocally}
                disabled={busy || state.confirmExecPolicyLocked}
                title={
                  state.confirmExecPolicyLocked ? t("desktop.confirmLockedNote") : undefined
                }
                onChange={() =>
                  void applyPatch({ confirmExecLocally: !state.confirmExecLocally })
                }
              />
              {t("desktop.confirmExec")}
            </label>
            <span
              className="ovo-badge ml-auto"
              style={
                state.confirmExecLocally
                  ? { backgroundColor: "var(--accent-soft)", color: "var(--accent-ink)" }
                  : undefined
              }
            >
              {state.confirmExecLocally ? t("desktop.on") : t("desktop.off")}
            </span>
          </div>
          <p className="ovo-hint" data-testid="desktop-confirm-hint">
            {state.confirmExecPolicyLocked
              ? t("desktop.confirmLockedNote")
              : t("desktop.confirmExecHint")}
          </p>
        </div>
      </div>

      {state.platformNote && (
        <p
          data-testid="desktop-platform-note"
          className="ovo-hint"
          style={{ color: "var(--ink-secondary)" }}
        >
          {state.platformNote}
        </p>
      )}

      {state.pausedByHuman && (
        <div
          data-testid="desktop-paused-indicator"
          className="ovo-inset mt-2.5 px-3 py-2 text-xs"
          style={{ borderLeft: "3px solid var(--info)", color: "var(--ink-secondary)" }}
        >
          {t("desktop.pausedNote")}
          {state.pausedReason ? ` — ${state.pausedReason}` : ""}
        </div>
      )}

      {state.lastAction && (
        <div className="mt-2 text-[11px]" style={{ color: "var(--ink-muted)" }}>
          {t("desktop.lastAction")}: {state.lastAction}
        </div>
      )}

      {error && (
        <div className="mt-2 text-xs" style={{ color: "var(--danger)" }}>
          {error}
        </div>
      )}

      {state.active && (
        <button
          type="button"
          data-testid="desktop-emergency-stop"
          disabled={busy}
          onClick={() => void emergencyStop()}
          className="ovo-btn-primary mt-3 text-xs"
          style={{ backgroundColor: "var(--danger)", borderColor: "var(--danger)" }}
        >
          {t("desktop.emergencyStop")}
        </button>
      )}
    </section>
  );
}
