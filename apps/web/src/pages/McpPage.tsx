/**
 * MCP & Skills page (v2.1) — two tabs:
 *
 * - **MCP Servers**: the three-tier registry (Org shared / Personal / Device
 *   local) with an explicit **Authentication** dropdown (OAuth 2.1 PKCE + DCR,
 *   Bearer token, None) and an **Add & sign in with OAuth** flow; per-user
 *   Authorized / Sign in with OAuth / Disconnect states.
 * - **Skills & Packs**: renders `skill.content` so built-in skills show their
 *   instructions. Single-file skills render clean expandable Markdown;
 *   skills carrying `files.length > 1` render a recursive nested tree
 *   (SKILL.md entry + references/…) beside the content viewer.
 */

import { useCallback, useEffect, useMemo, useState } from "react";

import { IconChevronRight, IconRefresh, IconShield } from "../components/Icons";
import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import { renderMarkdown } from "../lib/markdown";
import type { Device, McpServer, SkillItem } from "../lib/types";
import { useTeams } from "../state/teams";

const TIERS = ["server", "personal_remote", "device"] as const;
type AuthMode = "oauth" | "bearer" | "none";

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
  const [authMode, setAuthMode] = useState<AuthMode>("oauth");
  const [url, setUrl] = useState("");
  const [deviceId, setDeviceId] = useState("");
  const [devices, setDevices] = useState<Device[]>([]);
  const [error, setError] = useState<string | null>(null);

  const refreshDevices = useCallback(async () => {
    try {
      const list = await api.listMyDevices();
      setDevices(Array.isArray(list) ? list : []);
      return;
    } catch {
      // Fallback below.
    }
    if (!activeTeam) return;
    try {
      const list = await api.listDevices(activeTeam.id);
      setDevices(Array.isArray(list) ? list : []);
    } catch {
      setDevices([]);
    }
  }, [activeTeam]);

  useEffect(() => {
    void refreshDevices();
  }, [refreshDevices]);

  const refresh = useCallback(async () => {
    if (!activeTeam) return;
    try {
      const list = await api.listMcpServers(activeTeam.id);
      setServers(Array.isArray(list) ? list : []);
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
        auth_mode: tier === "device" ? undefined : authMode,
      };
      if (tier !== "device" && url.trim()) payload.url = url.trim();
      if (tier === "device" && deviceId) payload.device_id = deviceId;
      const created = await api.createMcpServer(activeTeam.id, payload);
      setName("");
      setUrl("");
      setShowForm(false);
      await refresh();
      // Explicit OAuth 2.1 PKCE + DCR flow: launch the browser sign-in.
      if (tier !== "device" && authMode === "oauth" && created?.id) {
        try {
          const result = await api.startMcpOAuth(activeTeam.id, created.id);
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
        <div className="ovo-panel mb-3 space-y-3 p-4">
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
          {tier !== "device" ? (
            <>
              <div className="grid gap-3 sm:grid-cols-3">
                <div className="min-w-0">
                  <label htmlFor="mcp-tier" className="ovo-label">
                    {t("mcp.scope")}
                  </label>
                  <select
                    id="mcp-tier"
                    data-testid="mcp-tier"
                    value={tier}
                    onChange={(event) => setTier(event.target.value)}
                    className="ovo-input"
                  >
                    {TIERS.map((value) => (
                      <option key={value} value={value}>
                        {tierLabel(value)}
                      </option>
                    ))}
                  </select>
                </div>
                <div className="min-w-0">
                  <label htmlFor="mcp-auth-mode" className="ovo-label">
                    {t("mcp.authMode")}
                  </label>
                  <select
                    id="mcp-auth-mode"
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
                  <label htmlFor="mcp-transport" className="ovo-label">
                    {t("mcp.transport")}
                  </label>
                  <select
                    id="mcp-transport"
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
          ) : (
            <div className="grid gap-3 sm:grid-cols-2">
              <div className="min-w-0">
                <label htmlFor="mcp-tier" className="ovo-label">
                  {t("mcp.scope")}
                </label>
                <select
                  id="mcp-tier"
                  data-testid="mcp-tier"
                  value={tier}
                  onChange={(event) => setTier(event.target.value)}
                  className="ovo-input"
                >
                  {TIERS.map((value) => (
                    <option key={value} value={value}>
                      {tierLabel(value)}
                    </option>
                  ))}
                </select>
              </div>
              <div className="min-w-0">
                <label htmlFor="mcp-device-id" className="ovo-label">
                  {t("mcp.deviceId")}
                </label>
                <select
                  id="mcp-device-id"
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
            {tier !== "device" && authMode === "oauth"
              ? t("mcp.addAndSignIn")
              : t("common.save")}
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

  useEffect(() => {
    if (!isRemote) return;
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
  }, [isRemote, refreshStatus, server.id]);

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

// -- skills ----------------------------------------------------------------------

function skillBody(skill: SkillItem): string {
  return skill.content ?? "";
}

interface SkillTreeNode {
  name: string;
  children: SkillTreeNode[];
  file?: NonNullable<SkillItem["files"]>[number];
}

function buildSkillTree(
  files: NonNullable<SkillItem["files"]>,
): SkillTreeNode {
  const root: SkillTreeNode = { name: "", children: [] };
  for (const file of files) {
    const segments = file.relative_path.split("/").filter(Boolean);
    let cursor = root;
    for (const segment of segments.slice(0, -1)) {
      let next = cursor.children.find((child) => child.name === segment);
      if (!next) {
        next = { name: segment, children: [] };
        cursor.children.push(next);
      }
      cursor = next;
    }
    const leafName = segments[segments.length - 1] ?? file.relative_path;
    cursor.children.push({ name: leafName, children: [], file });
  }
  // Directories first, then files — stable alphabetical order.
  const sort = (node: SkillTreeNode) => {
    node.children.sort((a, b) => {
      const aDir = a.children.length > 0 ? 0 : 1;
      const bDir = b.children.length > 0 ? 0 : 1;
      if (aDir !== bDir) return aDir - bDir;
      return a.name.localeCompare(b.name);
    });
    node.children.forEach(sort);
  };
  sort(root);
  return root;
}

function SkillFileTree({
  node,
  selectedPath,
  onSelect,
}: {
  node: SkillTreeNode;
  selectedPath: string | null;
  onSelect: (path: string) => void;
}) {
  return (
    <ul className="m-0 list-none p-0 text-xs">
      {node.children.map((child) => (
        <li key={child.file?.path ?? child.name} className="mt-0.5">
          {child.file ? (
            <button
              type="button"
              data-testid={`skill-file-node-${child.file.path}`}
              onClick={() => onSelect(child.file?.path ?? "")}
              className="flex w-full items-center gap-1.5 rounded px-1.5 py-0.5 text-left"
              style={{
                background: "transparent",
                border: "none",
                cursor: "pointer",
                color:
                  selectedPath === child.file.path
                    ? "var(--accent-ink)"
                    : "var(--ink-secondary)",
                fontWeight: selectedPath === child.file.path ? 600 : 400,
              }}
            >
              <span aria-hidden>📄</span>
              <span className="truncate font-mono">{child.name}</span>
              {child.file.is_entry && (
                <span className="ovo-badge shrink-0">entry</span>
              )}
            </button>
          ) : (
            <>
              <div className="flex items-center gap-1.5 px-1.5 py-0.5" style={{ color: "var(--ink-muted)" }}>
                <span aria-hidden>📁</span>
                <span className="truncate font-mono">{child.name}</span>
              </div>
              <div className="pl-3">
                <SkillFileTree node={child} selectedPath={selectedPath} onSelect={onSelect} />
              </div>
            </>
          )}
        </li>
      ))}
    </ul>
  );
}

function SkillsTab() {
  const { t } = useI18n();
  const [skills, setSkills] = useState<SkillItem[] | null>(null);
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [selectedFile, setSelectedFile] = useState<Record<string, string | null>>({});
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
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
      {skills.map((skill) => (
        <SkillCard
          key={skill.path}
          skill={skill}
          open={Boolean(expanded[skill.name])}
          onToggle={() => setExpanded((current) => ({ ...current, [skill.name]: !expanded[skill.name] }))}
          selectedPath={
            selectedFile[skill.name] ??
            skill.files?.find((file) => file.is_entry)?.path ??
            skill.files?.[0]?.path ??
            null
          }
          onSelectFile={(path) => setSelectedFile((current) => ({ ...current, [skill.name]: path }))}
        />
      ))}
    </div>
  );
}

function SkillCard({
  skill,
  open,
  onToggle,
  selectedPath,
  onSelectFile,
}: {
  skill: SkillItem;
  open: boolean;
  onToggle: () => void;
  selectedPath: string | null;
  onSelectFile: (path: string) => void;
}) {
  const { t } = useI18n();
  const hasTree = Boolean(skill.files && skill.files.length > 1);
  const tree = useMemo(
    () => (hasTree ? buildSkillTree(skill.files ?? []) : null),
    [hasTree, skill.files],
  );
  const activeFile = skill.files?.find((file) => file.path === selectedPath) ?? null;

  return (
    <div data-testid={`skill-${skill.name}`} className="ovo-panel overflow-hidden">
      <button
        type="button"
        data-testid={`skill-expand-${skill.name}`}
        aria-expanded={open}
        onClick={onToggle}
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
          {hasTree && tree ? (
            <div className="flex flex-col gap-3 md:flex-row" data-testid={`skill-files-${skill.name}`}>
              <nav
                aria-label={t("mcp.skillFiles")}
                className="ovo-inset w-full shrink-0 p-2 md:w-56"
              >
                <div className="mb-1 text-[11px] font-semibold" style={{ color: "var(--ink-muted)" }}>
                  {t("mcp.skillFiles")}
                </div>
                <SkillFileTree node={tree} selectedPath={selectedPath} onSelect={onSelectFile} />
              </nav>
              <div className="min-w-0 flex-1">
                <div className="mb-1 text-[11px] font-semibold" style={{ color: "var(--ink-muted)" }}>
                  {selectedPath ?? t("mcp.skillInstructions")}
                </div>
                <div
                  data-testid={`skill-file-viewer-${skill.name}`}
                  className="ovo-inset overflow-x-auto p-3"
                >
                  {activeFile ? (
                    activeFile.relative_path.toLowerCase().endsWith(".md") ? (
                      <div
                        className="ovo-md"
                        dangerouslySetInnerHTML={{ __html: renderMarkdown(activeFile.content) }}
                      />
                    ) : (
                      <pre
                        className="whitespace-pre-wrap break-words text-xs"
                        style={{ color: "var(--code-ink)" }}
                      >
                        {activeFile.content}
                      </pre>
                    )
                  ) : (
                    <span className="text-xs" style={{ color: "var(--ink-muted)" }}>
                      {t("common.loading")}
                    </span>
                  )}
                </div>
              </div>
            </div>
          ) : (
            <>
              <div className="mb-1 text-[11px] font-semibold" style={{ color: "var(--ink-muted)" }}>
                {t("mcp.skillInstructions")}
              </div>
              <div
                data-testid={`skill-instructions-${skill.name}`}
                className="ovo-md"
                dangerouslySetInnerHTML={{ __html: renderMarkdown(skillBody(skill)) }}
              />
            </>
          )}
        </div>
      )}
    </div>
  );
}