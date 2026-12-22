/**
 * Reusable MCP Server manager — cleanly separated between:
 * - `mode="personal"`: personal remote HTTPS/SSE + paired device-local MCPs
 *   (shown on `/#/mcp`, NEVER mixes in org-shared `server` tier).
 * - `mode="org"`: org-shared `server` tier MCPs (shown on `/#/organizations`
 *   under the Shared MCP tab; admins manage CRUD & bearer tokens, all members
 *   see the list and complete per-user OAuth when `auth_mode === "oauth"`).
 */

import { useCallback, useEffect, useState } from "react";

import { IconRefresh, IconShield } from "./Icons";
import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import type { Device, McpServer } from "../lib/types";

const PERSONAL_TIERS = ["personal_remote", "device"] as const;
type AuthMode = "oauth" | "bearer" | "none";

export interface McpServerManagerProps {
  mode: "personal" | "org";
  teamId: string;
  canManage: boolean;
  devices?: Device[];
  onChanged?: () => Promise<void>;
}

export function McpServerManager({
  mode,
  teamId,
  canManage,
  devices = [],
  onChanged,
}: McpServerManagerProps) {
  const { t } = useI18n();
  const isOrg = mode === "org";
  const [servers, setServers] = useState<McpServer[]>([]);
  const [showForm, setShowForm] = useState(false);
  const [name, setName] = useState("");
  const [tier, setTier] = useState<string>(isOrg ? "server" : "personal_remote");
  const [transport, setTransport] = useState("http");
  const [authMode, setAuthMode] = useState<AuthMode>("oauth");
  const [url, setUrl] = useState("");
  const [bearerToken, setBearerToken] = useState("");
  const [deviceId, setDeviceId] = useState("");
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setTier(isOrg ? "server" : "personal_remote");
  }, [isOrg]);

  const refresh = useCallback(async () => {
    if (!teamId) return;
    try {
      const list = await api.listMcpServers(teamId);
      const rows = Array.isArray(list) ? list : [];
      setServers(
        isOrg
          ? rows.filter((server) => server.tier === "server")
          : rows.filter((server) => server.tier !== "server"),
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [teamId, isOrg]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const effectiveTier = isOrg ? "server" : tier;

  const submit = async () => {
    if (!teamId || !name.trim()) return;
    setError(null);
    try {
      const payload: Record<string, unknown> = {
        tier: effectiveTier,
        name: name.trim(),
        transport: effectiveTier === "device" ? "device" : transport,
        auth_mode: effectiveTier === "device" ? undefined : authMode,
      };
      if (effectiveTier !== "device" && url.trim()) payload.url = url.trim();
      if (effectiveTier === "device" && deviceId) payload.device_id = deviceId;
      if (effectiveTier !== "device" && authMode === "bearer" && bearerToken.trim()) {
        payload.credentials = {
          headers: { Authorization: `Bearer ${bearerToken.trim()}` },
        };
      }
      const created = await api.createMcpServer(teamId, payload);
      setName("");
      setUrl("");
      setBearerToken("");
      setDeviceId("");
      setShowForm(false);
      await refresh();
      if (onChanged) await onChanged();
      if (effectiveTier !== "device" && authMode === "oauth" && created?.id) {
        try {
          const result = await api.startMcpOAuth(teamId, created.id);
          if (result?.authorization_url) {
            window.open(result.authorization_url, "_blank", "noopener");
          }
        } catch {
          // Non-fatal: the row keeps a "Sign in with OAuth" button.
        }
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const tierLabel = (value: string) =>
    value === "server"
      ? t("mcp.scope.orgShared")
      : value === "personal_remote"
        ? t("mcp.scope.personal")
        : t("mcp.scope.deviceLocal");

  return (
    <div data-testid={isOrg ? "org-mcp-manager" : "personal-mcp-manager"}>
      {canManage && (
        <div className="mb-3 flex items-center justify-between gap-2">
          <span />
          <button
            type="button"
            data-testid={isOrg ? "org-mcp-new-toggle" : "mcp-new-toggle"}
            onClick={() => setShowForm((current) => !current)}
            className="ovo-btn-primary text-xs"
          >
            {t("mcp.newServer")}
          </button>
        </div>
      )}

      {canManage && showForm && (
        <div className="ovo-panel mb-3 space-y-3 p-4">
          <div>
            <label htmlFor={`${mode}-mcp-name`} className="ovo-label">
              {t("mcp.name")}
            </label>
            <input
              id={`${mode}-mcp-name`}
              data-testid="mcp-name"
              value={name}
              onChange={(event) => setName(event.target.value)}
              className="ovo-input"
            />
          </div>
          {effectiveTier !== "device" ? (
            <>
              <div className={`grid gap-3 ${isOrg ? "sm:grid-cols-2" : "sm:grid-cols-3"}`}>
                {!isOrg && (
                  <div className="min-w-0">
                    <label htmlFor={`${mode}-mcp-tier`} className="ovo-label">
                      {t("mcp.scope")}
                    </label>
                    <select
                      id={`${mode}-mcp-tier`}
                      data-testid="mcp-tier"
                      value={tier}
                      onChange={(event) => setTier(event.target.value)}
                      className="ovo-input"
                    >
                      {PERSONAL_TIERS.map((value) => (
                        <option key={value} value={value}>
                          {tierLabel(value)}
                        </option>
                      ))}
                    </select>
                  </div>
                )}
                <div className="min-w-0">
                  <label htmlFor={`${mode}-mcp-auth-mode`} className="ovo-label">
                    {t("mcp.authMode")}
                  </label>
                  <select
                    id={`${mode}-mcp-auth-mode`}
                    data-testid="mcp-auth-mode"
                    value={authMode}
                    onChange={(event) => setAuthMode(event.target.value as AuthMode)}
                    className="ovo-input"
                  >
                    <option value="oauth">{t("mcp.auth.oauth")}</option>
                    <option value="bearer">{t("mcp.auth.bearer")}</option>
                    <option value="none">{t("mcp.auth.none")}</option>
                  </select>
                </div>
                <div className="min-w-0">
                  <label htmlFor={`${mode}-mcp-transport`} className="ovo-label">
                    {t("mcp.transport")}
                  </label>
                  <select
                    id={`${mode}-mcp-transport`}
                    data-testid="mcp-transport"
                    value={transport}
                    onChange={(event) => setTransport(event.target.value)}
                    className="ovo-input"
                  >
                    <option value="http">streamable HTTP</option>
                    <option value="sse">SSE</option>
                  </select>
                </div>
              </div>
              <div>
                <label htmlFor={`${mode}-mcp-url`} className="ovo-label">
                  {t("mcp.url")}
                </label>
                <input
                  id={`${mode}-mcp-url`}
                  data-testid="mcp-url"
                  value={url}
                  onChange={(event) => setUrl(event.target.value)}
                  inputMode="url"
                  className="ovo-input"
                />
              </div>
              {authMode === "bearer" && (
                <div>
                  <label htmlFor={`${mode}-mcp-bearer-token`} className="ovo-label">
                    {t("mcp.bearerToken")}
                  </label>
                  <input
                    id={`${mode}-mcp-bearer-token`}
                    data-testid="mcp-bearer-token"
                    type="password"
                    autoComplete="off"
                    value={bearerToken}
                    onChange={(event) => setBearerToken(event.target.value)}
                    className="ovo-input font-mono"
                  />
                </div>
              )}
            </>
          ) : (
            <div className="grid gap-3 sm:grid-cols-2">
              <div className="min-w-0">
                <label htmlFor={`${mode}-mcp-tier`} className="ovo-label">
                  {t("mcp.scope")}
                </label>
                <select
                  id={`${mode}-mcp-tier`}
                  data-testid="mcp-tier"
                  value={tier}
                  onChange={(event) => setTier(event.target.value)}
                  className="ovo-input"
                >
                  {PERSONAL_TIERS.map((value) => (
                    <option key={value} value={value}>
                      {tierLabel(value)}
                    </option>
                  ))}
                </select>
              </div>
              <div className="min-w-0">
                <label htmlFor={`${mode}-mcp-device-id`} className="ovo-label">
                  {t("mcp.deviceId")}
                </label>
                <select
                  id={`${mode}-mcp-device-id`}
                  data-testid="mcp-device-id"
                  value={deviceId}
                  onChange={(event) => setDeviceId(event.target.value)}
                  className="ovo-input"
                >
                  <option value="">{t("mcp.deviceSelectPlaceholder")}</option>
                  {devices.map((device) => (
                    <option key={device.id} value={device.id}>
                      {device.display_name ?? device.name} ({device.platform}
                      {device.online ? " · online" : " · offline"})
                    </option>
                  ))}
                </select>
                <p className="ovo-hint">{t("mcp.deviceLocalNote")}</p>
              </div>
            </div>
          )}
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
            {effectiveTier !== "device" && authMode === "oauth"
              ? t("mcp.addAndSignIn")
              : t("common.save")}
          </button>
        </div>
      )}

      {error && !showForm && (
        <div className="mb-2 text-xs" style={{ color: "var(--danger)" }}>
          {error}
        </div>
      )}

      {servers.length === 0 ? (
        <div className="ovo-panel px-4 py-6 text-center text-xs" style={{ color: "var(--ink-muted)" }}>
          {t("mcp.empty")}
        </div>
      ) : (
        <div className="space-y-2">
          {servers.map((server) => (
            <ServerRow
              key={server.id}
              server={server}
              canManage={canManage}
              tierLabel={tierLabel}
              onChanged={async () => {
                await refresh();
                if (onChanged) await onChanged();
              }}
            />
          ))}
        </div>
      )}
    </div>
  );
}

function ServerRow({
  server,
  canManage,
  tierLabel,
  onChanged,
}: {
  server: McpServer;
  canManage: boolean;
  tierLabel: (value: string) => string;
  onChanged: () => Promise<void>;
}) {
  const { t } = useI18n();
  const isOAuth = server.tier !== "device" && Boolean(server.url) && server.auth_mode === "oauth";
  const isBearerOrStatic =
    server.tier !== "device" &&
    (server.auth_mode === "bearer" || server.auth_mode === "static");
  const [oauthState, setOauthState] = useState<boolean | null>(null);
  const [busy, setBusy] = useState(false);
  const [tokenOpen, setTokenOpen] = useState(false);
  const [newToken, setNewToken] = useState("");
  const [tokenSaved, setTokenSaved] = useState(false);

  const refreshStatus = useCallback(async () => {
    if (!isOAuth) return;
    try {
      const status = await api.getMcpOAuthStatus(server.team_id, server.id);
      setOauthState(Boolean(status?.authorized));
    } catch {
      setOauthState(null);
    }
  }, [isOAuth, server.team_id, server.id]);

  useEffect(() => {
    void refreshStatus();
  }, [refreshStatus]);

  useEffect(() => {
    if (!isOAuth) return;
    const onFocus = () => {
      void refreshStatus();
    };
    window.addEventListener("focus", onFocus);
    const channel =
      typeof BroadcastChannel !== "undefined" ? new BroadcastChannel("ovo-mcp-oauth") : null;
    if (channel) {
      channel.onmessage = (event: MessageEvent<{ type?: string; server_id?: string | null }>) => {
        const data = event.data;
        if (data?.type === "authorized" && (!data.server_id || data.server_id === server.id)) {
          void refreshStatus();
        }
      };
    }
    return () => {
      window.removeEventListener("focus", onFocus);
      channel?.close();
    };
  }, [isOAuth, refreshStatus, server.id]);

  const connect = async () => {
    setBusy(true);
    try {
      const result = await api.startMcpOAuth(server.team_id, server.id);
      if (result?.authorization_url) {
        window.open(result.authorization_url, "_blank", "noopener");
      }
    } catch {
      // Non-fatal: user can retry.
    } finally {
      setBusy(false);
    }
  };

  const disconnect = async () => {
    setBusy(true);
    try {
      await api.disconnectMcpOAuth(server.team_id, server.id);
      setOauthState(false);
    } catch {
      // Non-fatal.
    } finally {
      setBusy(false);
    }
  };

  const saveToken = async () => {
    if (!newToken.trim()) return;
    setBusy(true);
    setTokenSaved(false);
    try {
      await api.updateMcpServer(server.team_id, server.id, {
        credentials: { headers: { Authorization: `Bearer ${newToken.trim()}` } },
      });
      setNewToken("");
      setTokenOpen(false);
      setTokenSaved(true);
      await onChanged();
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
      className="ovo-panel space-y-2 px-3.5 py-3"
    >
      <div className="flex flex-wrap items-center gap-2.5">
        <span className="ovo-badge" style={tierTone}>
          {tierLabel(server.tier)}
        </span>
        <span className="text-sm font-medium" style={{ color: "var(--ink-primary)" }}>
          {server.name}
        </span>
        <span className="text-xs" style={{ color: "var(--ink-muted)" }}>
          {server.transport}
          {server.auth_mode ? ` · ${server.auth_mode}` : ""}
          {isBearerOrStatic && server.credentials_masked ? ` · ${server.credentials_masked}` : ""}
        </span>
        {server.url && (
          <span className="truncate text-xs" style={{ color: "var(--ink-muted)" }}>
            {server.url}
          </span>
        )}
        {tokenSaved && (
          <span className="ovo-badge" style={{ backgroundColor: "var(--ok-soft)", color: "var(--ok)" }}>
            {t("mcp.tokenSaved")}
          </span>
        )}

        {isOAuth && (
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

        {canManage && (
          <span className="ml-auto flex items-center gap-2">
            {isBearerOrStatic && (
              <button
                type="button"
                data-testid={`mcp-token-toggle-${server.id}`}
                onClick={() => {
                  setTokenSaved(false);
                  setTokenOpen((current) => !current);
                }}
                className="ovo-btn-ghost text-xs"
                style={{ padding: "0.15rem 0.45rem" }}
              >
                {t("mcp.updateToken")}
              </button>
            )}
            <label className="flex items-center gap-1.5 text-xs" style={{ color: "var(--ink-secondary)" }}>
              <input
                type="checkbox"
                data-testid={`mcp-enabled-${server.id}`}
                checked={server.enabled}
                onChange={async () => {
                  await api.updateMcpServer(server.team_id, server.id, {
                    enabled: !server.enabled,
                  });
                  await onChanged();
                }}
              />
              {t("automations.enabled")}
            </label>
            <button
              type="button"
              data-testid={`mcp-delete-${server.id}`}
              onClick={async () => {
                await api.deleteMcpServer(server.team_id, server.id);
                await onChanged();
              }}
              className="ovo-btn-ghost ovo-btn-danger text-xs"
              style={{ padding: "0.15rem 0.5rem" }}
            >
              {t("common.delete")}
            </button>
          </span>
        )}
      </div>

      {canManage && isBearerOrStatic && tokenOpen && (
        <div className="flex flex-wrap items-center gap-2 pt-1">
          <input
            type="password"
            autoComplete="off"
            data-testid={`mcp-token-input-${server.id}`}
            value={newToken}
            onChange={(event) => setNewToken(event.target.value)}
            placeholder={t("mcp.bearerToken")}
            className="ovo-input min-w-0 flex-1 font-mono text-xs"
          />
          <button
            type="button"
            data-testid={`mcp-token-save-${server.id}`}
            disabled={busy || !newToken.trim()}
            onClick={() => void saveToken()}
            className="ovo-btn-primary text-xs"
          >
            {t("common.save")}
          </button>
        </div>
      )}
    </div>
  );
}
