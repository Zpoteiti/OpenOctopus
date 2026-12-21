/**
 * MCP & Skills page — two tabs:
 *
 * - **MCP Servers**: the three-tier registry (team shared / personal remote /
 *   device) with an HTTP/SSE notice and per-user OAuth Connect / Status /
 *   Disconnect for remote servers (`startMcpOAuth`, `getMcpOAuthStatus`,
 *   `disconnectMcpOAuth`).
 * - **Skills**: the installed skill catalogue (`api.listSkills`) as clean
 *   expandable cards showing name, path, description, a read-only badge and
 *   the instructions body.
 */

import { useCallback, useEffect, useState } from "react";

import { IconChevronRight, IconRefresh, IconShield } from "../components/Icons";
import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import type { McpServer, SkillItem } from "../lib/types";
import { useTeams } from "../state/teams";

const TIERS = ["server", "personal_remote", "device"] as const;

export function McpPage() {
  const { t } = useI18n();
  const [tab, setTab] = useState<"servers" | "skills">("servers");

  return (
    <div className="h-full overflow-auto" data-testid="mcp-page">
      <div className="mx-auto w-full max-w-5xl px-4 py-5">
        <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-base font-semibold" style={{ color: "var(--ink-primary)" }}>
            {t("nav.mcp")}
          </h2>
          <div className="flex gap-1" role="tablist" aria-label={t("nav.mcp")}>
            <button
              type="button"
              role="tab"
              aria-selected={tab === "servers"}
              data-testid="mcp-tab-servers"
              onClick={() => setTab("servers")}
              className="ovo-btn text-xs"
              style={
                tab === "servers"
                  ? { backgroundColor: "var(--accent-soft)", borderColor: "var(--accent)", color: "var(--accent-ink)" }
                  : undefined
              }
            >
              {t("mcp.servers")}
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={tab === "skills"}
              data-testid="mcp-tab-skills"
              onClick={() => setTab("skills")}
              className="ovo-btn text-xs"
              style={
                tab === "skills"
                  ? { backgroundColor: "var(--accent-soft)", borderColor: "var(--accent)", color: "var(--accent-ink)" }
                  : undefined
              }
            >
              {t("mcp.skills")}
            </button>
          </div>
        </div>

        {tab === "servers" ? <ServersTab /> : <SkillsTab />}
      </div>
    </div>
  );
}

function ServersTab() {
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
    <>
      <p className="mb-3 text-xs" style={{ color: "var(--ink-muted)" }}>
        {t("mcp.notice")}
      </p>

      <div className="mb-3 flex items-center justify-between gap-2">
        <span />
        <button
          type="button"
          data-testid="mcp-new-toggle"
          onClick={() => setShowForm((current) => !current)}
          className="ovo-btn-primary text-xs"
        >
          {t("mcp.newServer")}
        </button>
      </div>

      {showForm && (
        <div className="ovo-panel mb-3 space-y-2.5 p-3.5">
          <div>
            <label htmlFor="mcp-name" className="ovo-label">
              {t("mcp.name")}
            </label>
            <input
              id="mcp-name"
              data-testid="mcp-name"
              value={name}
              onChange={(event) => setName(event.target.value)}
              className="ovo-input"
            />
          </div>
          <div className="flex flex-wrap gap-2">
            <div>
              <label htmlFor="mcp-tier" className="ovo-label">
                {t("mcp.tier")}
              </label>
              <select
                id="mcp-tier"
                data-testid="mcp-tier"
                value={tier}
                onChange={(event) => setTier(event.target.value)}
                className="ovo-input"
                style={{ width: "auto" }}
              >
                {TIERS.map((value) => (
                  <option key={value} value={value}>
                    {tierLabel(value)}
                  </option>
                ))}
              </select>
            </div>
            {tier !== "device" && (
              <>
                <div>
                  <label htmlFor="mcp-transport" className="ovo-label">
                    {t("mcp.transport")}
                  </label>
                  <select
                    id="mcp-transport"
                    data-testid="mcp-transport"
                    value={transport}
                    onChange={(event) => setTransport(event.target.value)}
                    className="ovo-input"
                    style={{ width: "auto" }}
                  >
                    <option value="http">streamable HTTP</option>
                    <option value="sse">SSE</option>
                  </select>
                </div>
                <div className="min-w-0 flex-1">
                  <label htmlFor="mcp-url" className="ovo-label">
                    {t("mcp.url")}
                  </label>
                  <input
                    id="mcp-url"
                    data-testid="mcp-url"
                    value={url}
                    onChange={(event) => setUrl(event.target.value)}
                    inputMode="url"
                    className="ovo-input"
                  />
                </div>
              </>
            )}
            {tier === "device" && (
              <div className="min-w-0 flex-1">
                <label htmlFor="mcp-device-id" className="ovo-label">
                  {t("mcp.deviceId")}
                </label>
                <input
                  id="mcp-device-id"
                  data-testid="mcp-device-id"
                  value={deviceId}
                  onChange={(event) => setDeviceId(event.target.value)}
                  className="ovo-input font-mono"
                />
              </div>
            )}
          </div>
          {error && (
            <div className="text-xs" style={{ color: "var(--danger)" }}>
              {error}
            </div>
          )}
          <button
            type="button"
            data-testid="mcp-create-submit"
            onClick={() => void submit()}
            className="ovo-btn-primary text-xs"
          >
            {t("common.save")}
          </button>
        </div>
      )}

      <div className="space-y-2">
        {servers.map((server) => (
          <ServerRow key={server.id} server={server} tierLabel={tierLabel} onChanged={refresh} />
        ))}
      </div>
    </>
  );
}

function ServerRow({
  server,
  tierLabel,
  onChanged,
}: {
  server: McpServer;
  tierLabel: (value: string) => string;
  onChanged: () => Promise<void>;
}) {
  const { t } = useI18n();
  const { activeTeam } = useTeams();
  const isRemote = server.tier !== "device" && Boolean(server.url);
  const [oauthState, setOauthState] = useState<boolean | null>(null);
  const [busy, setBusy] = useState(false);

  const refreshStatus = useCallback(async () => {
    if (!activeTeam || !isRemote) return;
    if (typeof api.getMcpOAuthStatus !== "function") return;
    try {
      const status = await api.getMcpOAuthStatus(activeTeam.id, server.id);
      setOauthState(Boolean(status?.authorized));
    } catch {
      setOauthState(null);
    }
  }, [activeTeam, isRemote, server.id]);

  useEffect(() => {
    void refreshStatus();
  }, [refreshStatus]);

  const connect = async () => {
    if (!activeTeam) return;
    setBusy(true);
    try {
      const result = await api.startMcpOAuth(activeTeam.id, server.id);
      if (result?.authorization_url) {
        window.open(result.authorization_url, "_blank", "noopener");
      }
    } catch {
      // Non-fatal: the user can retry.
    } finally {
      setBusy(false);
    }
  };

  const disconnect = async () => {
    if (!activeTeam) return;
    setBusy(true);
    try {
      await api.disconnectMcpOAuth(activeTeam.id, server.id);
      setOauthState(false);
    } catch {
      // Non-fatal.
    } finally {
      setBusy(false);
    }
  };

  const tierTone =
    server.tier === "device"
      ? { backgroundColor: "var(--info-soft)", color: "var(--info)" }
      : server.tier === "personal_remote"
        ? { backgroundColor: "var(--accent-soft)", color: "var(--accent-ink)" }
        : { backgroundColor: "var(--ok-soft)", color: "var(--ok)" };

  return (
    <div
      data-testid={`mcp-server-${server.id}`}
      className="ovo-panel flex flex-wrap items-center gap-2.5 px-3.5 py-3"
    >
      <span className="ovo-badge" style={tierTone}>
        {tierLabel(server.tier)}
      </span>
      <span className="text-sm font-medium" style={{ color: "var(--ink-primary)" }}>
        {server.name}
      </span>
      <span className="text-xs" style={{ color: "var(--ink-muted)" }}>
        {server.transport}
        {server.auth_mode ? ` · ${server.auth_mode}` : ""}
      </span>
      {server.url && (
        <span className="truncate text-xs" style={{ color: "var(--ink-muted)" }}>
          {server.url}
        </span>
      )}

      {isRemote && (
        <span className="flex items-center gap-1.5" data-testid={`mcp-oauth-${server.id}`}>
          <span
            data-testid={`mcp-oauth-status-${server.id}`}
            className="ovo-badge"
            style={
              oauthState === true
                ? { backgroundColor: "var(--ok-soft)", color: "var(--ok)" }
                : oauthState === false
                  ? { backgroundColor: "var(--warn-soft)", color: "var(--warn)" }
                  : undefined
            }
          >
            <IconShield size={11} />
            {oauthState === true
              ? t("mcp.oauthAuthorized")
              : oauthState === false
                ? t("mcp.oauthNotAuthorized")
                : t("mcp.oauthStatus")}
          </span>
          {oauthState !== true && (
            <button
              type="button"
              data-testid={`mcp-oauth-connect-${server.id}`}
              disabled={busy}
              onClick={() => void connect()}
              className="ovo-btn text-xs"
              style={{ padding: "0.15rem 0.55rem" }}
            >
              {t("mcp.oauthConnect")}
            </button>
          )}
          {oauthState === true && (
            <button
              type="button"
              data-testid={`mcp-oauth-disconnect-${server.id}`}
              disabled={busy}
              onClick={() => void disconnect()}
              className="ovo-btn-ghost ovo-btn-danger text-xs"
              style={{ padding: "0.15rem 0.55rem" }}
            >
              {t("mcp.oauthDisconnect")}
            </button>
          )}
          <button
            type="button"
            aria-label={t("mcp.oauthStatus")}
            onClick={() => void refreshStatus()}
            className="ovo-btn-ghost"
            style={{ padding: "0.15rem 0.4rem" }}
          >
            <IconRefresh size={13} />
          </button>
        </span>
      )}

      <label className="ml-auto flex items-center gap-1.5 text-xs" style={{ color: "var(--ink-secondary)" }}>
        <input
          type="checkbox"
          checked={server.enabled}
          onChange={async () => {
            if (!activeTeam) return;
            await api.updateMcpServer(activeTeam.id, server.id, {
              enabled: !server.enabled,
            });
            await onChanged();
          }}
        />
        {t("automations.enabled")}
      </label>
      <button
        type="button"
        onClick={async () => {
          if (!activeTeam) return;
          await api.deleteMcpServer(activeTeam.id, server.id);
          await onChanged();
        }}
        className="ovo-btn-ghost ovo-btn-danger text-xs"
        style={{ padding: "0.15rem 0.5rem" }}
      >
        {t("common.delete")}
      </button>
    </div>
  );
}

function SkillsTab() {
  const { t } = useI18n();
  const [skills, setSkills] = useState<SkillItem[] | null>(null);
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      if (typeof api.listSkills !== "function") {
        if (!cancelled) setSkills([]);
        return;
      }
      try {
        const list = await api.listSkills();
        if (!cancelled) setSkills(Array.isArray(list) ? list : []);
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : String(err));
          setSkills([]);
        }
      }
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, []);

  if (skills === null) {
    return (
      <div className="text-sm" style={{ color: "var(--ink-muted)" }}>
        {t("common.loading")}
      </div>
    );
  }

  if (error) {
    return (
      <div className="text-sm" style={{ color: "var(--danger)" }}>
        {error}
      </div>
    );
  }

  if (skills.length === 0) {
    return (
      <div className="ovo-panel px-5 py-8 text-center text-sm" style={{ color: "var(--ink-muted)" }}>
        {t("mcp.skillsEmpty")}
      </div>
    );
  }

  return (
    <div className="space-y-2" data-testid="skills-list">
      {skills.map((skill) => {
        const open = Boolean(expanded[skill.name]);
        return (
          <div key={skill.path} data-testid={`skill-${skill.name}`} className="ovo-panel overflow-hidden">
            <button
              type="button"
              data-testid={`skill-expand-${skill.name}`}
              onClick={() => setExpanded((current) => ({ ...current, [skill.name]: !open }))}
              className="flex w-full items-center gap-2 px-3.5 py-3 text-left"
              style={{ background: "transparent", border: "none", cursor: "pointer" }}
            >
              <IconChevronRight
                size={14}
                style={{
                  color: "var(--ink-muted)",
                  transform: open ? "rotate(90deg)" : undefined,
                  transition: "transform 120ms ease",
                }}
              />
              <span className="text-sm font-medium" style={{ color: "var(--ink-primary)" }}>
                {skill.name}
              </span>
              {skill.read_only && (
                <span className="ovo-badge" data-testid={`skill-readonly-${skill.name}`}>
                  {t("mcp.skillReadOnly")}
                </span>
              )}
              <span
                className="ml-auto truncate font-mono text-[11px]"
                style={{ color: "var(--ink-muted)", maxWidth: "40%" }}
              >
                {skill.path}
              </span>
            </button>
            {open && (
              <div className="px-3.5 pb-3.5">
                {skill.description && (
                  <p className="mb-2 text-xs" style={{ color: "var(--ink-secondary)" }}>
                    {skill.description}
                  </p>
                )}
                <div className="mb-1 text-[11px] font-semibold" style={{ color: "var(--ink-muted)" }}>
                  {t("mcp.skillInstructions")}
                </div>
                <pre
                  className="ovo-inset overflow-x-auto whitespace-pre-wrap break-words p-3 text-xs"
                  style={{ color: "var(--code-ink)" }}
                >
                  {skill.instructions ?? ""}
                </pre>
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}