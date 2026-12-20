/** Devices page: pairing codes, hard capability switches, grants, registry. */

import { useCallback, useEffect, useState } from "react";

import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import type { Device, PairingCode } from "../lib/types";
import { useTeams } from "../state/teams";
import { FreefallCard } from "../components/FreefallCard";

const CAPABILITY_KEYS = [
  "allow_exec",
  "allow_file_write",
  "allow_web_fetch",
  "allow_browser",
] as const;

export function DevicesPage() {
  const { t } = useI18n();
  const { activeTeam } = useTeams();
  const [devices, setDevices] = useState<Device[]>([]);
  const [pairingCode, setPairingCode] = useState<PairingCode | null>(null);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    if (!activeTeam) return;
    try {
      setDevices(await api.listDevices(activeTeam.id));
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [activeTeam]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const toggleCapability = async (device: Device, key: (typeof CAPABILITY_KEYS)[number]) => {
    if (!activeTeam) return;
    await api.updateDevice(activeTeam.id, device.id, { [key]: !device[key] });
    await refresh();
  };

  const generatePairingCode = async () => {
    if (!activeTeam) return;
    setPairingCode(await api.createPairingCode(activeTeam.id));
  };

  return (
    <div className="h-full overflow-auto p-4" data-testid="devices-page">
      <div className="mb-3 flex items-center justify-between">
        <h2 className="text-lg font-semibold text-slate-800 dark:text-slate-100">
          {t("nav.devices")}
        </h2>
        <button
          type="button"
          data-testid="new-pairing-code"
          onClick={() => void generatePairingCode()}
          className="rounded-lg bg-brand-600 px-3 py-1.5 text-sm text-white hover:bg-brand-700"
        >
          {t("devices.newPairingCode")}
        </button>
      </div>

      {pairingCode && (
        <div className="mb-3 rounded-lg border border-brand-300 bg-brand-50 p-3 text-sm dark:border-brand-700 dark:bg-brand-950">
          <span className="text-slate-500">{t("devices.pairingCode")}: </span>
          <code className="font-mono text-base font-bold text-brand-800 dark:text-brand-100" data-testid="pairing-code-value">
            {pairingCode.code}
          </code>
          <span className="ml-2 text-xs text-slate-400">
            ({pairingCode.ttl_seconds}s TTL — shown once)
          </span>
        </div>
      )}

      {error && <div className="mb-3 text-sm text-rose-600">{error}</div>}

      <div className="space-y-2">
        {devices.map((device) => (
          <div
            key={device.id}
            data-testid={`device-${device.id}`}
            className="rounded-xl bg-white p-3 shadow-sm dark:bg-slate-900"
          >
            <div className="flex flex-wrap items-center gap-2">
              <span
                className={
                  device.online
                    ? "h-2.5 w-2.5 rounded-full bg-emerald-500"
                    : "h-2.5 w-2.5 rounded-full bg-slate-300"
                }
              />
              <span className="font-medium text-slate-800 dark:text-slate-100">{device.name}</span>
              <span className="text-xs text-slate-400">
                {t("devices.platform")}: {device.platform}
              </span>
              <span className="ml-auto text-xs text-slate-400">
                {device.last_seen_at
                  ? `${t("devices.lastSeen")}: ${new Date(device.last_seen_at).toLocaleString()}`
                  : t("devices.neverSeen")}
              </span>
            </div>
            <div className="mt-2 flex flex-wrap gap-2">
              {CAPABILITY_KEYS.map((key) => (
                <label key={key} className="flex items-center gap-1 text-xs text-slate-600 dark:text-slate-300">
                  <input
                    type="checkbox"
                    data-testid={`capability-${device.id}-${key}`}
                    checked={device[key]}
                    onChange={() => void toggleCapability(device, key)}
                  />
                  {t(`devices.${key === "allow_exec" ? "allowExec" : key === "allow_file_write" ? "allowFileWrite" : key === "allow_web_fetch" ? "allowWebFetch" : "allowBrowser"}`)}
                </label>
              ))}
              <button
                type="button"
                data-testid={`delete-device-${device.id}`}
                onClick={async () => {
                  if (!activeTeam) return;
                  await api.deleteDevice(activeTeam.id, device.id);
                  await refresh();
                }}
                className="ml-auto text-xs text-rose-600 hover:underline"
              >
                {t("common.delete")}
              </button>
            </div>
          </div>
        ))}
        {devices.length === 0 && !error && (
          <div className="text-sm text-slate-400">
            {t("devices.offline")}: 0 — {t("devices.newPairingCode")}
          </div>
        )}
      </div>

      {/* Desktop-only: one-click Freefall-enhanced Computer Use guidance. */}
      <div className="mt-4">
        <FreefallCard />
      </div>
    </div>
  );
}