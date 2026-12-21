/**
 * Online device indicator (top bar). A quiet, clickable pill that links to
 * /devices — "0 devices online · Connect" when idle, "N devices online ·
 * Manage" when bodies are attached. Event-driven refresh.
 */

import { memo } from "react";
import { Link } from "react-router-dom";

import { useI18n } from "../lib/i18n";
import type { Device } from "../lib/types";
import { IconDevices } from "./Icons";

export const DeviceStatus = memo(function DeviceStatus({ devices }: { devices: Device[] }) {
  const { t } = useI18n();
  const online = devices.filter((device) => device.online);
  const offlineCount = devices.length - online.length;
  const label =
    online.length > 0
      ? t("devices.pillOnline").replace("{count}", String(online.length))
      : t("devices.pillZero");

  return (
    <Link
      to="/devices"
      data-testid="device-status"
      title={devices.map((d) => `${d.name} (${d.online ? "online" : "offline"})`).join("\n")}
      className="flex max-w-full items-center gap-1.5 rounded-full border px-3 py-1 text-xs no-underline transition-colors hover:border-[var(--accent)]"
      style={{
        backgroundColor: "var(--bg-subtle)",
        borderColor: "var(--border)",
        color: "var(--ink-secondary)",
      }}
    >
      <span
        data-testid="device-status-dot"
        className={
          online.length > 0
            ? "h-1.5 w-1.5 shrink-0 rounded-full"
            : "h-1.5 w-1.5 shrink-0 rounded-full"
        }
        style={{ backgroundColor: online.length > 0 ? "var(--ok)" : "var(--ink-muted)" }}
      />
      <IconDevices size={14} />
      <span className="truncate">{label}</span>
      {offlineCount > 0 && (
        <span style={{ color: "var(--ink-muted)" }}>
          ({offlineCount} {t("devices.offline")})
        </span>
      )}
    </Link>
  );
});