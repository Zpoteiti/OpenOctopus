/** Online device indicator (top bar / composer area). Event-driven refresh. */

import { memo } from "react";

import { useI18n } from "../lib/i18n";
import type { Device } from "../lib/types";

export const DeviceStatus = memo(function DeviceStatus({ devices }: { devices: Device[] }) {
  const { t } = useI18n();
  const online = devices.filter((device) => device.online);
  const offlineCount = devices.length - online.length;

  return (
    <div
      data-testid="device-status"
      className="flex max-w-full items-center gap-2 rounded-full bg-white/70 px-3 py-1 text-xs shadow-sm dark:bg-slate-800/70"
      title={devices.map((d) => `${d.name} (${d.online ? "online" : "offline"})`).join("\n")}
    >
      <span
        data-testid="device-status-dot"
        className={
          online.length > 0
            ? "h-2 w-2 shrink-0 rounded-full bg-emerald-500"
            : "h-2 w-2 shrink-0 rounded-full bg-slate-400"
        }
      />
      <span className="truncate text-slate-600 dark:text-slate-300">
        {online.length > 0
          ? `${t("devices.online")}: ${online.map((device) => device.name).join(", ")}`
          : `${t("devices.offline")}: 0`}
      </span>
      {offlineCount > 0 && (
        <span className="text-slate-400 dark:text-slate-500">({offlineCount} {t("devices.offline")})</span>
      )}
    </div>
  );
});