/**
 * Connected Devices pill (top bar) with a floating popover card (v2.1).
 *
 * - The pill shows "N devices online" / "0 devices online" and OPENS a
 *   popover — it never navigates away on click.
 * - The popover lists the caller's personal + org devices (`api.listMyDevices`,
 *   falling back to the live chat device feed), each with an online dot, the
 *   device name and its role badge, plus footer actions to /devices and
 *   /devices?add=1.
 * - Dismisses on outside click or Escape.
 */

import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";

import { api } from "../lib/api";
import { useDesktop } from "../lib/desktop";
import { useI18n } from "../lib/i18n";
import type { Device } from "../lib/types";
import { IconDevices } from "./Icons";

export const DeviceStatus = memo(function DeviceStatus({ devices }: { devices: Device[] }) {
  const { t } = useI18n();
  const desktop = useDesktop();
  const [open, setOpen] = useState(false);
  const [fetched, setFetched] = useState<Device[] | null>(null);
  const [lastError, setLastError] = useState<string | null>(null);
  const wrapperRef = useRef<HTMLDivElement | null>(null);

  const loadDevices = useCallback(async () => {
    try {
      const list = await api.listMyDevices();
      setFetched(Array.isArray(list) ? list : []);
    } catch {
      // Non-fatal: the chat device feed stays as the fallback list.
    }
  }, []);

  const loadServerInfo = useCallback(async () => {
    const getInfo = desktop.api?.deviceGetServerInfo;
    if (!getInfo) return;
    try {
      const info = await getInfo();
      setLastError(info?.lastError ?? null);
    } catch {
      // Non-fatal: keep the last known device server status.
    }
  }, [desktop.api]);

  // Prefer the invoker union (personal + org devices); fall back to the chat
  // feed prop when the endpoint is unavailable or fails.
  useEffect(() => {
    if (!open) return;
    void loadDevices();
    void loadServerInfo();
  }, [open, loadDevices, loadServerInfo]);

  // Desktop: react to engine transitions by refreshing the device list and
  // reading the latest server/device error state.
  useEffect(() => {
    if (!desktop.api) return undefined;
    void loadServerInfo();
    const unsubscribe = desktop.api.onDeviceStatus?.((event) => {
      if (event.status === "online" || event.status === "error") {
        void loadDevices();
        void loadServerInfo();
      }
    });
    return () => {
      unsubscribe?.();
    };
  }, [desktop.api, loadDevices, loadServerInfo]);

  const list = useMemo(() => {
    const source = fetched ?? devices;
    const seen = new Set<string>();
    return source.filter((device) => {
      if (seen.has(device.id)) return false;
      seen.add(device.id);
      return true;
    });
  }, [fetched, devices]);

  const onlineCount = list.filter((device) => device.online).length;
  const label =
    onlineCount > 0
      ? t("devices.pillCount").replace("{count}", String(onlineCount))
      : t("devices.pillZeroCount");

  // Outside click + Escape dismissal.
  const handleKeyDown = useCallback((event: KeyboardEvent) => {
    if (event.key === "Escape") setOpen(false);
  }, []);

  useEffect(() => {
    if (!open) return undefined;
    const onPointerDown = (event: PointerEvent) => {
      if (wrapperRef.current && !wrapperRef.current.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [open, handleKeyDown]);

  const roleBadge = (device: Device) => {
    const role = device.effective_role ?? "owner";
    const key =
      role === "viewer" ? "devices.role.viewer" : role === "editor" ? "devices.role.editor" : "devices.role.owner";
    return t(key);
  };

  const securityError =
    lastError &&
    (lastError.startsWith("server_identity_mismatch:") ||
      lastError.startsWith("insecure_server_url:"))
      ? lastError
      : null;
  const securityMessage = securityError
    ? securityError.startsWith("server_identity_mismatch:")
      ? t("devices.security.serverIdentityMismatch")
      : t("devices.security.insecureServerUrl")
    : null;

  return (
    <div className="relative" ref={wrapperRef} data-testid="device-status-wrapper">
      <button
        type="button"
        data-testid="device-status"
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-label={label}
        title={list.map((d) => `${d.name} (${d.online ? "online" : "offline"})`).join("\n")}
        onClick={() => setOpen((current) => !current)}
        className="flex max-w-full items-center gap-1.5 rounded-full border px-3 py-1 text-xs transition-colors hover:border-[var(--accent)]"
        style={{
          backgroundColor: open ? "var(--accent-soft)" : "var(--bg-subtle)",
          borderColor: open ? "var(--accent)" : "var(--border)",
          color: "var(--ink-secondary)",
          cursor: "pointer",
        }}
      >
        <span
          data-testid="device-status-dot"
          className="h-1.5 w-1.5 shrink-0 rounded-full"
          style={{ backgroundColor: onlineCount > 0 ? "var(--ok)" : "var(--ink-muted)" }}
        />
        <IconDevices size={14} />
        <span className="truncate">{label}</span>
      </button>

      {open && (
        <div
          data-testid="devices-popover"
          role="dialog"
          aria-label={t("devices.popoverTitle")}
          className="absolute right-0 top-full z-30 mt-2 w-72 rounded-xl p-3 shadow-xl"
          style={{
            backgroundColor: "var(--bg-surface)",
            border: "1px solid var(--border-strong)",
            maxWidth: "calc(100vw - 1.5rem)",
          }}
        >
          <div className="mb-2 text-xs font-semibold" style={{ color: "var(--ink-primary)" }}>
            {t("devices.popoverTitle")}
          </div>
          {securityError && securityMessage && (
            <div
              data-testid="device-security-error"
              role="alert"
              className="mb-2 rounded-lg px-2 py-1.5 text-[11px]"
              style={{
                backgroundColor: "var(--danger-soft)",
                color: "var(--danger)",
                border: "1px solid var(--danger)",
              }}
            >
              <div className="font-semibold">{securityMessage}</div>
              <div className="mt-0.5 break-all font-mono opacity-80">{securityError}</div>
            </div>
          )}
          <div className="max-h-56 space-y-1 overflow-y-auto">
            {list.length === 0 ? (
              <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
                {t("devices.popoverEmpty")}
              </div>
            ) : (
              list.map((device) => (
                <div
                  key={device.id}
                  data-testid={`devices-popover-row-${device.id}`}
                  className="flex items-center gap-2 rounded-lg px-1.5 py-1"
                >
                  <span
                    aria-hidden
                    className="h-1.5 w-1.5 shrink-0 rounded-full"
                    style={{ backgroundColor: device.online ? "var(--ok)" : "var(--ink-muted)" }}
                  />
                  <span
                    className="min-w-0 flex-1 truncate text-xs"
                    style={{ color: "var(--ink-primary)" }}
                  >
                    {device.name}
                  </span>
                  <span className="ovo-badge shrink-0">{roleBadge(device)}</span>
                </div>
              ))
            )}
          </div>
          <div
            className="mt-2.5 flex items-center justify-between gap-2 pt-2"
            style={{ borderTop: "1px solid var(--border)" }}
          >
            <Link
              to="/devices"
              onClick={() => setOpen(false)}
              className="text-xs no-underline"
              style={{ color: "var(--ink-secondary)" }}
              data-testid="devices-popover-manage"
            >
              {t("devices.manageAll")}
            </Link>
            <Link
              to="/devices?add=1"
              onClick={() => setOpen(false)}
              className="ovo-btn-primary text-xs no-underline"
              style={{ padding: "0.2rem 0.6rem" }}
              data-testid="devices-popover-connect"
            >
              {t("devices.connectDevice")}
            </Link>
          </div>
        </div>
      )}
    </div>
  );
});