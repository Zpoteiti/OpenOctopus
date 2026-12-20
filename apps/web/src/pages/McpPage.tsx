/** MCP page: three-tier server registry (team shared / personal remote / device). */

import { useCallback, useEffect, useState } from "react";

import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import type { McpServer } from "../lib/types";
import { useTeams } from "../state/teams";

const TIERS = ["server", "personal_remote", "device"] as const;

export function McpPage() {
  const { t } = useI18n();
  const { activeTeam } = useTeams();
  const [servers, setServers] = useState<McpServer[]>([]);
  const [showForm, setShowForm] = useState(false);
  const [name, setName] = useState("");
  const [tier, setTier] = useState<string>("server");
  const [transport, setTransport] = useState("http");
  const [url, setUrl] = useState("");
  const [deviceId, setDeviceId] = useState("");
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    if (!activeTeam) return;
    try {
      setServers(await api.listMcpServers(activeTeam.id));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [activeTeam]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const submit = async () => {
    if (!activeTeam || !name.trim()) return;
    setError(null);
    try {
      const payload: Record<string, unknown> = {
        tier,
        name: name.trim(),
        transport: tier === "device" ? "device" : transport,
      };
      if (tier !== "device" && url.trim()) payload.url = url.trim();
      if (tier === "device" && deviceId) payload.device_id = deviceId;
      await api.createMcpServer(activeTeam.id, payload);
      setName("");
      setUrl("");
      setShowForm(false);
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const tierLabel = (value: string) =>
    value === "server"
      ? t("mcp.server")
      : value === "personal_remote"
        ? t("mcp.personalRemote")
        : t("mcp.device");

  return (
    <div className="h-full overflow-auto p-4" data-testid="mcp-page">
      <div className="mb-3 flex items-center justify-between">
        <h2 className="text-lg font-semibold text-slate-800 dark:text-slate-100">
          {t("mcp.servers")}
        </h2>
        <button
          type="button"
          data-testid="mcp-new-toggle"
          onClick={() => setShowForm((current) => !current)}
          className="rounded-lg bg-brand-600 px-3 py-1.5 text-sm text-white hover:bg-brand-700"
        >
          {t("mcp.newServer")}
        </button>
      </div>

      {showForm && (
        <div className="mb-3 space-y-2 rounded-xl bg-white p-3 shadow-sm dark:bg-slate-900">
          <input
            data-testid="mcp-name"
            value={name}
            onChange={(event) => setName(event.target.value)}
            placeholder={t("mcp.name")}
            className="w-full rounded border border-slate-300 p-2 text-sm dark:border-slate-600 dark:bg-slate-800"
          />
          <div className="flex flex-wrap gap-2">
            <select
              data-testid="mcp-tier"
              value={tier}
              onChange={(event) => setTier(event.target.value)}
              className="rounded border border-slate-300 p-2 text-sm dark:border-slate-600 dark:bg-slate-800"
            >
              {TIERS.map((value) => (
                <option key={value} value={value}>
                  {tierLabel(value)}
                </option>
              ))}
            </select>
            {tier !== "device" && (
              <>
                <select
                  data-testid="mcp-transport"
                  value={transport}
                  onChange={(event) => setTransport(event.target.value)}
                  className="rounded border border-slate-300 p-2 text-sm dark:border-slate-600 dark:bg-slate-800"
                >
                  <option value="http">streamable HTTP</option>
                  <option value="sse">SSE</option>
                </select>
                <input
                  data-testid="mcp-url"
                  value={url}
                  onChange={(event) => setUrl(event.target.value)}
                  placeholder={t("mcp.url")}
                  className="flex-1 rounded border border-slate-300 p-2 text-sm dark:border-slate-600 dark:bg-slate-800"
                />
              </>
            )}
            {tier === "device" && (
              <input
                data-testid="mcp-device-id"
                value={deviceId}
                onChange={(event) => setDeviceId(event.target.value)}
                placeholder={`${t("mcp.deviceId")} (uuid)`}
                className="flex-1 rounded border border-slate-300 p-2 text-sm dark:border-slate-600 dark:bg-slate-800"
              />
            )}
          </div>
          {error && <div className="text-xs text-rose-600">{error}</div>}
          <button
            type="button"
            data-testid="mcp-create-submit"
            onClick={() => void submit()}
            className="rounded bg-brand-600 px-3 py-1.5 text-sm text-white"
          >
            {t("common.save")}
          </button>
        </div>
      )}

      <div className="space-y-2">
        {servers.map((server) => (
          <div
            key={server.id}
            data-testid={`mcp-server-${server.id}`}
            className="flex flex-wrap items-center gap-3 rounded-xl bg-white p-3 shadow-sm dark:bg-slate-900"
          >
            <span
              className={
                server.tier === "device"
                  ? "rounded-full bg-violet-100 px-2 py-0.5 text-xs text-violet-700 dark:bg-violet-900 dark:text-violet-200"
                  : server.tier === "personal_remote"
                    ? "rounded-full bg-sky-100 px-2 py-0.5 text-xs text-sky-700 dark:bg-sky-900 dark:text-sky-200"
                    : "rounded-full bg-emerald-100 px-2 py-0.5 text-xs text-emerald-700 dark:bg-emerald-900 dark:text-emerald-200"
              }
            >
              {tierLabel(server.tier)}
            </span>
            <span className="font-medium text-slate-800 dark:text-slate-100">{server.name}</span>
            <span className="text-xs text-slate-400">{server.transport}</span>
            {server.url && <span className="truncate text-xs text-slate-400">{server.url}</span>}
            <label className="ml-auto flex items-center gap-1 text-xs text-slate-500">
              <input
                type="checkbox"
                checked={server.enabled}
                onChange={async () => {
                  if (!activeTeam) return;
                  await api.updateMcpServer(activeTeam.id, server.id, {
                    enabled: !server.enabled,
                  });
                  await refresh();
                }}
              />
              {t("automations.enabled")}
            </label>
            <button
              type="button"
              onClick={async () => {
                if (!activeTeam) return;
                await api.deleteMcpServer(activeTeam.id, server.id);
                await refresh();
              }}
              className="text-xs text-rose-600 hover:underline"
            >
              {t("common.delete")}
            </button>
          </div>
        ))}
      </div>
    </div>
  );
}