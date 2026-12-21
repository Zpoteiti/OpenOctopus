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
    if (!api) return;
    void refresh();
  }, [api, refresh]);

  if (!available || !api) return null;

  const environment = status?.environment ?? null;

  const chip = (label: string, present: boolean) => (
    <span
      key={label}
      className="ovo-badge"
      style={
        present
          ? { backgroundColor: "var(--ok-soft)", color: "var(--ok)" }
          : undefined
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
      className="ovo-panel p-4"
    >
      <div className="mb-2 flex flex-wrap items-center gap-2">
        <span className="text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
          {t("freefall.title")}
        </span>
        <span
          data-testid="freefall-mounted-badge"
          className="ovo-badge ml-auto"
          style={
            status?.mounted
              ? { backgroundColor: "var(--ok-soft)", color: "var(--ok)" }
              : undefined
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
          <span className="text-xs" style={{ color: "var(--ink-muted)" }}>
            {t("common.loading")}
          </span>
        )}
      </div>

      {environment && !status?.mounted && (
        <p className="mb-3 text-xs" style={{ color: "var(--ink-secondary)" }} data-testid="freefall-guidance">
          {environment.guidance}
        </p>
      )}

      {error && (
        <div className="mb-2 text-xs" style={{ color: "var(--danger)" }}>
          {error}
        </div>
      )}

      <div className="flex flex-wrap items-center gap-2">
        {!status?.mounted ? (
          <button
            type="button"
            data-testid="freefall-mount-button"
            disabled={busy}
            onClick={() => void mount()}
            className="ovo-btn-primary text-xs"
          >
            {t("freefall.mount")}
          </button>
        ) : (
          <button
            type="button"
            data-testid="freefall-unmount-button"
            disabled={busy}
            onClick={() => void unmount()}
            className="ovo-btn text-xs"
          >
            {t("freefall.unmount")}
          </button>
        )}
        {status?.mounted && (
          <span className="text-xs" style={{ color: "var(--ink-muted)" }}>
            {t("freefall.command")}: {status?.command ?? "-"}
          </span>
        )}
      </div>
    </div>
  );
}