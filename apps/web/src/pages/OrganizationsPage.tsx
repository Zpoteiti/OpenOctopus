/**
 * Organizations page (v2.1) — the dedicated home for everything org-wide
 * (moved out of Personal Settings).
 *
 * - Org selector strip (non-personal orgs from useTeams), Join via code and
 *   + New Org.
 * - **Members & Permission Groups**: org_groups CRUD with org model
 *   checkboxes, device access (none/viewer/editor) and workspace access,
 *   member assignment dropdowns, invites, and sole-owner Delete hidden.
 * - **Org Models**: "Share organization API keys with members" toggle
 *   (`share_org_models`) + the shared ModelProviderPanel (org scope).
 * - **Group Channels**: Discord / Telegram / Slack / WeCom visual config
 *   forms + copyable webhook URL + the IM approval explanation callout.
 * - **Org Devices & Workspaces**: read-only overview.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { MemoryRouter, useInRouterContext, useSearchParams } from "react-router-dom";

import { ChannelManager, ORG_KINDS, type ChannelKind } from "../components/ChannelManager";
import { IconTrash } from "../components/Icons";
import { McpServerManager } from "../components/McpServerManager";
import { ModalDialog } from "../components/ModalDialog";
import { ModelProviderPanel } from "../components/ModelProviderPanel";
import { UsageOverviewCard } from "../components/UsageOverviewCard";
import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import type {
  ChannelConnection,
  Device,
  Invite,
  ModelConnection,
  OrgGroup,
  Team,
  TeamMember,
  WorkspaceItem,
} from "../lib/types";
import { useAuth } from "../state/auth";
import { useTeams } from "../state/teams";

type OrgTab = "members" | "models" | "mcp" | "channels" | "resources";

const ORG_TABS: readonly OrgTab[] = ["members", "models", "mcp", "channels", "resources"];

const ACCESS_LEVELS = ["none", "viewer", "editor"] as const;

function normalizeOrgTab(raw: string | null): OrgTab | null {
  const value = (raw ?? "").trim().toLowerCase();
  return (ORG_TABS as readonly string[]).includes(value) ? (value as OrgTab) : null;
}

function normalizeChannelKind(raw: string | null): ChannelKind | undefined {
  const value = (raw ?? "").trim().toLowerCase();
  return (ORG_KINDS as readonly string[]).includes(value)
    ? (value as ChannelKind)
    : undefined;
}

function matchOrg(teams: Team[], raw: string | null): Team | null {
  const needle = (raw ?? "").trim();
  if (!needle) return null;
  const lower = needle.toLowerCase();
  return (
    teams.find((team) => team.id === needle) ??
    teams.find((team) => team.slug.toLowerCase() === lower) ??
    teams.find((team) => team.name.toLowerCase() === lower) ??
    null
  );
}

function currentHashEntry(): string {
  if (typeof window === "undefined") return "/organizations";
  const hash = window.location.hash.replace(/^#/, "");
  return hash.startsWith("/") ? hash : "/organizations";
}

export function OrganizationsPage() {
  const inRouter = useInRouterContext();
  if (!inRouter) {
    return (
      <MemoryRouter initialEntries={[currentHashEntry()]}>
        <OrganizationsPageInner />
      </MemoryRouter>
    );
  }
  return <OrganizationsPageInner />;
}

function OrganizationsPageInner() {
  const { t } = useI18n();
  const { user } = useAuth();
  const { teams, activeTeam, createTeam, joinTeam, refresh: refreshTeams } = useTeams();
  const orgs = teams.filter((team) => !team.is_personal);
  const [searchParams] = useSearchParams();

  const orgParam = searchParams.get("org");
  const tabParam = normalizeOrgTab(searchParams.get("tab"));
  const initialKind = normalizeChannelKind(searchParams.get("kind"));

  const [selectedOrgId, setSelectedOrgId] = useState<string | null>(null);
  const [tab, setTab] = useState<OrgTab>(() => tabParam ?? "members");
  const [joinCode, setJoinCode] = useState("");
  const [newOrgName, setNewOrgName] = useState("");
  const [joinOpen, setJoinOpen] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);
  const [renameOpen, setRenameOpen] = useState(false);
  const [renameValue, setRenameValue] = useState("");
  const [deleteOpen, setDeleteOpen] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Per-org data
  const [members, setMembers] = useState<TeamMember[]>([]);
  const [invites, setInvites] = useState<Invite[]>([]);
  const [groups, setGroups] = useState<OrgGroup[]>([]);
  const [orgConnections, setOrgConnections] = useState<ModelConnection[]>([]);
  const [channels, setChannels] = useState<ChannelConnection[]>([]);
  const [devices, setDevices] = useState<Device[]>([]);
  const [workspaces, setWorkspaces] = useState<WorkspaceItem[]>([]);

  const selectedOrg =
    orgs.find((team) => team.id === selectedOrgId) ??
    orgs.find((team) => activeTeam && team.id === activeTeam.id && !activeTeam.is_personal) ??
    orgs[0] ??
    null;

  useEffect(() => {
    if (selectedOrg && selectedOrg.id !== selectedOrgId) setSelectedOrgId(selectedOrg.id);
  }, [selectedOrg, selectedOrgId]);

  // Deep link `?org=<id|slug|name>` selects that org once teams load.
  const appliedOrgParamRef = useRef<string | null>(null);
  useEffect(() => {
    if (!orgParam) return;
    if (appliedOrgParamRef.current === orgParam) return;
    const nonPersonal = teams.filter((team) => !team.is_personal);
    const matched = matchOrg(nonPersonal, orgParam);
    if (matched) {
      appliedOrgParamRef.current = orgParam;
      setSelectedOrgId(matched.id);
    }
  }, [orgParam, teams]);

  // Keep the tab in sync when the deep link changes.
  useEffect(() => {
    if (tabParam) setTab(tabParam);
  }, [tabParam]);

  const refreshOrg = useCallback(async () => {
    if (!selectedOrg) return;
    setError(null);
    const safe = async <T,>(promise: Promise<T>, fallback: T): Promise<T> => {
      try {
        return await promise;
      } catch {
        return fallback;
      }
    };
    try {
      await api.getTeam(selectedOrg.id);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
    setMembers(await safe(api.listMembers(selectedOrg.id), []));
    setInvites(await safe(api.listInvites(selectedOrg.id), []));
    setGroups(await safe(api.listOrgGroups(selectedOrg.id), []));
    setOrgConnections(await safe(api.listOrgModelConnections(selectedOrg.id), []));
    setChannels(await safe(api.listChannels(selectedOrg.id), []));
    setDevices(await safe(api.listDevices(selectedOrg.id), []));
    const workspaceList = await safe(api.listWorkspaces(), []);
    setWorkspaces(
      (Array.isArray(workspaceList) ? workspaceList : []).filter(
        (workspace) => workspace.org_id === selectedOrg.id,
      ),
    );
  }, [selectedOrg]);

  useEffect(() => {
    void refreshOrg();
  }, [refreshOrg]);

  const submitJoin = async () => {
    if (!joinCode.trim()) return;
    try {
      await joinTeam(joinCode.trim());
      setJoinCode("");
      setJoinOpen(false);
      await refreshTeams();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const submitCreate = async () => {
    if (!newOrgName.trim()) return;
    try {
      const team = await createTeam(newOrgName.trim());
      setNewOrgName("");
      setCreateOpen(false);
      setSelectedOrgId(team.id);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const submitRename = async () => {
    if (!selectedOrg || !renameValue.trim()) return;
    try {
      await api.updateTeam(selectedOrg.id, { name: renameValue.trim() });
      setRenameOpen(false);
      setRenameValue("");
      await refreshTeams();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const submitDeleteOrg = async () => {
    if (!selectedOrg) return;
    try {
      await api.deleteTeam(selectedOrg.id);
      setDeleteOpen(false);
      setSelectedOrgId(null);
      await refreshTeams();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const ownerCount = members.filter((member) => member.role === "owner").length;
  const soleOwner = ownerCount <= 1;
  const myRole = members.find((member) => member.user_id === user?.id)?.role;
  const isAdmin = !myRole || myRole === "owner" || myRole === "admin";

  const tabs: Array<{ id: OrgTab; labelKey: string }> = [
    { id: "members", labelKey: "orgs.tab.members" },
    { id: "models", labelKey: "orgs.tab.models" },
    { id: "mcp", labelKey: "orgs.tab.mcp" },
    { id: "channels", labelKey: "orgs.tab.channels" },
    { id: "resources", labelKey: "orgs.tab.resources" },
  ];

  return (
    <div className="h-full overflow-auto" data-testid="organizations-page">
      <div className="mx-auto w-full max-w-5xl px-4 py-5">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-base font-semibold" style={{ color: "var(--ink-primary)" }}>
            {t("orgs.title")}
          </h2>
        </div>

        {/* Org selector strip (shown only when user has 1+ organizations) */}
        {orgs.length > 0 && (
          <div className="ovo-panel mb-4 flex flex-wrap items-center gap-2 p-2.5">
            <div className="flex flex-wrap gap-1" role="tablist" aria-label={t("orgs.title")}>
              {orgs.map((team) => (
                <button
                  key={team.id}
                  type="button"
                  role="tab"
                  aria-selected={selectedOrg?.id === team.id}
                  data-testid={`org-option-${team.id}`}
                  onClick={() => setSelectedOrgId(team.id)}
                  className="ovo-btn text-xs"
                  style={
                    selectedOrg?.id === team.id
                      ? { backgroundColor: "var(--accent-soft)", borderColor: "var(--accent)", color: "var(--accent-ink)" }
                      : undefined
                  }
                >
                  {team.name}
                </button>
              ))}
            </div>
            <div className="ml-auto flex flex-wrap items-center gap-1.5">
              {selectedOrg && isAdmin && (
                <button
                  type="button"
                  data-testid="org-open-rename"
                  onClick={() => {
                    setRenameValue(selectedOrg.name);
                    setRenameOpen(true);
                  }}
                  className="ovo-btn text-xs"
                  style={{ padding: "0.25rem 0.65rem" }}
                >
                  {t("orgs.rename")}
                </button>
              )}
              {selectedOrg && myRole === "owner" && (
                <button
                  type="button"
                  data-testid="org-open-delete"
                  onClick={() => setDeleteOpen(true)}
                  className="ovo-btn-ghost ovo-btn-danger text-xs"
                  style={{ padding: "0.25rem 0.65rem" }}
                >
                  {t("orgs.deleteOrg")}
                </button>
              )}
              <button
                type="button"
                data-testid="org-open-join"
                onClick={() => setJoinOpen(true)}
                className="ovo-btn text-xs"
                style={{ padding: "0.25rem 0.65rem" }}
              >
                {t("orgs.joinCode")}
              </button>
              <button
                type="button"
                data-testid="org-open-create"
                onClick={() => setCreateOpen(true)}
                className="ovo-btn-primary text-xs"
                style={{ padding: "0.25rem 0.65rem" }}
              >
                {t("orgs.newOrg")}
              </button>
            </div>
          </div>
        )}

        <ModalDialog
          open={joinOpen}
          title={t("orgs.joinCode")}
          testId="org-join-dialog"
          onClose={() => setJoinOpen(false)}
        >
          <form
            className="space-y-3"
            onSubmit={(event) => {
              event.preventDefault();
              void submitJoin();
            }}
          >
            <div>
              <label htmlFor="org-join-code-modal" className="ovo-label">
                {t("orgs.joinCodePlaceholder")}
              </label>
              <input
                id="org-join-code-modal"
                data-testid="org-join-code"
                autoFocus
                value={joinCode}
                onChange={(event) => setJoinCode(event.target.value)}
                placeholder={t("orgs.joinCodePlaceholder")}
                className="ovo-input"
              />
            </div>
            <div className="flex justify-end gap-2">
              <button type="button" className="ovo-btn text-xs" onClick={() => setJoinOpen(false)}>
                {t("common.cancel")}
              </button>
              <button
                type="submit"
                data-testid="org-join-submit"
                disabled={!joinCode.trim()}
                className="ovo-btn-primary text-xs"
              >
                {t("orgs.joinCode")}
              </button>
            </div>
          </form>
        </ModalDialog>

        <ModalDialog
          open={createOpen}
          title={t("orgs.newOrg")}
          testId="org-create-dialog"
          onClose={() => setCreateOpen(false)}
        >
          <form
            className="space-y-3"
            onSubmit={(event) => {
              event.preventDefault();
              void submitCreate();
            }}
          >
            <div>
              <label htmlFor="org-new-name-modal" className="ovo-label">
                {t("orgs.newOrgName")}
              </label>
              <input
                id="org-new-name-modal"
                data-testid="org-new-name"
                autoFocus
                value={newOrgName}
                onChange={(event) => setNewOrgName(event.target.value)}
                placeholder={t("orgs.newOrgName")}
                className="ovo-input"
              />
            </div>
            <div className="flex justify-end gap-2">
              <button type="button" className="ovo-btn text-xs" onClick={() => setCreateOpen(false)}>
                {t("common.cancel")}
              </button>
              <button
                type="submit"
                data-testid="org-new-submit"
                disabled={!newOrgName.trim()}
                className="ovo-btn-primary text-xs"
              >
                {t("orgs.newOrg")}
              </button>
            </div>
          </form>
        </ModalDialog>

        <ModalDialog
          open={renameOpen}
          title={t("orgs.renameTitle")}
          testId="org-rename-dialog"
          onClose={() => setRenameOpen(false)}
        >
          <form
            className="space-y-3"
            onSubmit={(event) => {
              event.preventDefault();
              void submitRename();
            }}
          >
            <div>
              <label htmlFor="org-rename-input" className="ovo-label">
                {t("orgs.newOrgName")}
              </label>
              <input
                id="org-rename-input"
                data-testid="org-rename-input"
                autoFocus
                value={renameValue}
                onChange={(event) => setRenameValue(event.target.value)}
                className="ovo-input"
              />
            </div>
            <div className="flex justify-end gap-2">
              <button type="button" className="ovo-btn text-xs" onClick={() => setRenameOpen(false)}>
                {t("common.cancel")}
              </button>
              <button
                type="submit"
                data-testid="org-rename-submit"
                disabled={!renameValue.trim()}
                className="ovo-btn-primary text-xs"
              >
                {t("orgs.renameSubmit")}
              </button>
            </div>
          </form>
        </ModalDialog>

        <ModalDialog
          open={deleteOpen}
          title={t("orgs.deleteOrgTitle")}
          testId="org-delete-dialog"
          onClose={() => setDeleteOpen(false)}
        >
          <div className="space-y-3">
            <p className="text-sm" style={{ color: "var(--ink-secondary)" }}>
              {t("orgs.deleteOrgConfirm").replace("{name}", selectedOrg?.name ?? "")}
            </p>
            <div className="flex justify-end gap-2">
              <button type="button" className="ovo-btn text-xs" onClick={() => setDeleteOpen(false)}>
                {t("common.cancel")}
              </button>
              <button
                type="button"
                data-testid="org-delete-submit"
                onClick={() => void submitDeleteOrg()}
                className="ovo-btn text-xs"
                style={{
                  backgroundColor: "var(--danger)",
                  borderColor: "var(--danger)",
                  color: "#fff",
                }}
              >
                {t("orgs.deleteOrg")}
              </button>
            </div>
          </div>
        </ModalDialog>

        {error && (
          <div className="mb-2 text-sm" style={{ color: "var(--danger)" }}>
            {error}
          </div>
        )}

        {orgs.length === 0 && (
          <div
            className="ovo-panel mx-auto mb-4 max-w-lg px-6 py-8 text-center"
            data-testid="orgs-empty-card"
          >
            <p className="text-sm font-medium" style={{ color: "var(--ink-primary)" }}>
              {t("orgs.empty")}
            </p>
            <div className="mt-5 grid gap-3 text-left sm:grid-cols-2">
              <div className="ovo-inset p-3">
                <label htmlFor="org-new-name" className="ovo-label">
                  {t("orgs.newOrgName")}
                </label>
                <input
                  id="org-new-name"
                  data-testid="org-new-name"
                  value={newOrgName}
                  onChange={(event) => setNewOrgName(event.target.value)}
                  placeholder={t("orgs.newOrgName")}
                  className="ovo-input text-xs"
                />
                <button
                  type="button"
                  data-testid="org-new-submit"
                  disabled={!newOrgName.trim()}
                  onClick={() => void submitCreate()}
                  className="ovo-btn-primary mt-2 w-full text-xs"
                >
                  {t("orgs.newOrg")}
                </button>
              </div>
              <div className="ovo-inset p-3">
                <label htmlFor="org-join-code" className="ovo-label">
                  {t("orgs.joinCode")}
                </label>
                <input
                  id="org-join-code"
                  data-testid="org-join-code"
                  value={joinCode}
                  onChange={(event) => setJoinCode(event.target.value)}
                  placeholder={t("orgs.joinCodePlaceholder")}
                  className="ovo-input text-xs"
                />
                <button
                  type="button"
                  data-testid="org-join-submit"
                  disabled={!joinCode.trim()}
                  onClick={() => void submitJoin()}
                  className="ovo-btn mt-2 w-full text-xs"
                >
                  {t("orgs.joinCode")}
                </button>
              </div>
            </div>
          </div>
        )}

        {selectedOrg && (
          <>
            {/* Sub-tabs */}
            <div className="mb-3 flex flex-wrap gap-1" role="tablist" aria-label={t("orgs.title")}>
              {tabs.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  role="tab"
                  aria-selected={tab === item.id}
                  data-testid={`orgs-tab-${item.id}`}
                  onClick={() => setTab(item.id)}
                  className="ovo-btn text-xs"
                  style={
                    tab === item.id
                      ? { backgroundColor: "var(--accent-soft)", borderColor: "var(--accent)", color: "var(--accent-ink)" }
                      : undefined
                  }
                >
                  {t(item.labelKey)}
                </button>
              ))}
            </div>

            {tab === "members" && (
              <MembersTab
                org={selectedOrg}
                members={members}
                invites={invites}
                groups={groups}
                orgConnections={orgConnections}
                devices={devices}
                workspaces={workspaces}
                soleOwner={soleOwner}
                isAdmin={isAdmin}
                onChanged={refreshOrg}
              />
            )}

            {tab === "models" && (
              <section className="ovo-panel p-4" data-testid="orgs-models-tab">
                <p className="ovo-hint">{t("orgs.modelsSharedNote")}</p>
                <div className="mt-3">
                  <ModelProviderPanel
                    scope="org"
                    teamId={selectedOrg.id}
                    base="orgmodel"
                    saveTestid="orgmodel-save"
                    defaultCollapsed
                    onChanged={refreshOrg}
                  />
                </div>
              </section>
            )}

            {tab === "mcp" && (
              <section className="ovo-panel p-4" data-testid="orgs-mcp-tab">
                <p className="ovo-hint" style={{ marginTop: 0, marginBottom: "0.6rem" }}>
                  {t("orgs.mcpHint")}
                </p>
                <McpServerManager
                  mode="org"
                  teamId={selectedOrg.id}
                  canManage={isAdmin}
                  onChanged={refreshOrg}
                />
              </section>
            )}

            {tab === "channels" && (
              <section className="ovo-panel p-4" data-testid="orgs-channels-tab">
                <div
                  className="ovo-inset mb-3 px-3 py-2.5 text-xs"
                  style={{ color: "var(--ink-secondary)" }}
                  data-testid="org-approvals-callout"
                >
                  {t("orgs.approvalsCallout")}
                </div>
                <ChannelManager
                  teamId={selectedOrg.id}
                  channels={channels}
                  onChanged={refreshOrg}
                  initialKind={initialKind}
                />
              </section>
            )}

            {tab === "resources" && (
              <section className="space-y-3" data-testid="orgs-resources-tab">
                <div className="ovo-panel p-4">
                  <div className="mb-2 text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
                    {t("orgs.devices")}
                  </div>
                  {devices.length === 0 ? (
                    <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
                      {t("devices.popoverEmpty")}
                    </div>
                  ) : (
                    devices.map((device) => (
                      <div
                        key={device.id}
                        data-testid={`org-device-${device.id}`}
                        className="mb-1 flex flex-wrap items-center gap-2 text-xs"
                      >
                        <span
                          aria-hidden
                          className="h-1.5 w-1.5 rounded-full"
                          style={{ backgroundColor: device.online ? "var(--ok)" : "var(--ink-muted)" }}
                        />
                        <span style={{ color: "var(--ink-primary)" }}>{device.name}</span>
                        <span className="ovo-badge">{device.platform}</span>
                        {device.effective_role && (
                          <span className="ovo-badge">{device.effective_role}</span>
                        )}
                      </div>
                    ))
                  )}
                </div>
                <div className="ovo-panel p-4">
                  <div className="mb-2 text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
                    {t("orgs.workspaces")}
                  </div>
                  {workspaces.length === 0 ? (
                    <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
                      {t("workspace.emptyFiles")}
                    </div>
                  ) : (
                    workspaces.map((workspace) => (
                      <div
                        key={workspace.id}
                        data-testid={`org-workspace-${workspace.id}`}
                        className="mb-1 flex flex-wrap items-center gap-2 text-xs"
                      >
                        <span style={{ color: "var(--ink-primary)" }}>{workspace.name}</span>
                        {workspace.effective_role && (
                          <span className="ovo-badge">{workspace.effective_role}</span>
                        )}
                      </div>
                    ))
                  )}
                </div>
              </section>
            )}
          </>
        )}
      </div>
    </div>
  );
}

function MembersTab({
  org,
  members,
  invites,
  groups,
  orgConnections,
  devices,
  workspaces,
  soleOwner,
  isAdmin,
  onChanged,
}: {
  org: Team;
  members: TeamMember[];
  invites: Invite[];
  groups: OrgGroup[];
  orgConnections: ModelConnection[];
  devices: Device[];
  workspaces: WorkspaceItem[];
  soleOwner: boolean;
  isAdmin: boolean;
  onChanged: () => Promise<void>;
}) {
  const { t } = useI18n();
  const [groupName, setGroupName] = useState("");
  const [groupDeviceAccess, setGroupDeviceAccess] = useState<(typeof ACCESS_LEVELS)[number]>("none");
  const [groupWorkspaceAccess, setGroupWorkspaceAccess] = useState<(typeof ACCESS_LEVELS)[number]>("none");
  const [groupError, setGroupError] = useState<string | null>(null);
  const [usageMember, setUsageMember] = useState<TeamMember | null>(null);

  const createGroup = async () => {
    if (!groupName.trim()) return;
    setGroupError(null);
    try {
      await api.createOrgGroup(org.id, {
        name: groupName.trim(),
        device_access: groupDeviceAccess,
        allowed_device_ids: null,
        workspace_access: groupWorkspaceAccess,
        allowed_workspace_ids: null,
        allowed_model_connection_ids: null,
      });
      setGroupName("");
      await onChanged();
    } catch (err) {
      setGroupError(err instanceof Error ? err.message : String(err));
    }
  };

  const createInvite = async () => {
    await api.createInvite(org.id, { role: "member" });
    await onChanged();
  };

  return (
    <div className="space-y-3">
      {/* Members */}
      <section className="ovo-panel p-4" data-testid="orgs-members-section">
        <div className="mb-2 text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
          {t("teams.members")}
        </div>
        {soleOwner && isAdmin && (
          <p className="ovo-hint" style={{ marginBottom: "0.4rem" }} data-testid="sole-owner-hint">
            {t("settings.soleOwnerHint")}
          </p>
        )}
        {members.map((member) => (
          <div
            key={member.user_id}
            data-testid={`member-${member.user_id}`}
            className="mb-1.5 flex flex-wrap items-center gap-2 text-sm"
          >
            <button
              type="button"
              data-testid={`member-usage-${member.user_id}`}
              onClick={() => setUsageMember(member)}
              className="cursor-pointer rounded px-1 py-0.5 text-left hover:underline"
              style={{ color: "var(--ink-primary)", background: "none", border: "none" }}
              title={t("usage.viewUsage")}
            >
              {member.display_name}
            </button>
            <span className="text-xs" style={{ color: "var(--ink-muted)" }}>
              {member.email}
            </span>
            {isAdmin ? (
              <select
                aria-label={`${member.display_name} role`}
                value={member.role}
                onChange={async (event) => {
                  await api.setMemberRole(org.id, member.user_id, event.target.value);
                  await onChanged();
                }}
                className="ovo-input text-xs"
                style={{ width: "auto", padding: "0.15rem 0.4rem" }}
              >
                <option value="owner">owner</option>
                <option value="admin">admin</option>
                <option value="member">member</option>
              </select>
            ) : (
              <span className="ovo-badge">{member.role}</span>
            )}
            <button
              type="button"
              onClick={() => setUsageMember(member)}
              className="ovo-btn text-[11px]"
              style={{ padding: "0.1rem 0.45rem" }}
            >
              {t("usage.viewUsage")}
            </button>
            {/* Sole owner: hiding Delete keeps the org from orphaning. */}
            {isAdmin && !(soleOwner && member.role === "owner") && (
              <button
                type="button"
                data-testid={`member-remove-${member.user_id}`}
                onClick={async () => {
                  await api.removeMember(org.id, member.user_id);
                  await onChanged();
                }}
                className="ml-auto ovo-btn-ghost ovo-btn-danger text-xs"
                style={{ padding: "0.1rem 0.45rem" }}
              >
                <IconTrash size={12} />
                {t("common.delete")}
              </button>
            )}
          </div>
        ))}
      </section>

      <ModalDialog
        open={Boolean(usageMember)}
        wide
        testId="orgs-member-usage-dialog"
        title={usageMember ? `${usageMember.display_name} (${usageMember.role})` : ""}
        onClose={() => setUsageMember(null)}
      >
        {usageMember && (
          <div className="space-y-3">
            <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
              {t("usage.orgBilledOnly")}
            </div>
            <UsageOverviewCard
              scope="org"
              teamId={org.id}
              targetUserId={usageMember.user_id}
            />
          </div>
        )}
      </ModalDialog>

      {/* Invites (admin/owner only) */}
      {isAdmin && (
        <section className="ovo-panel p-4" data-testid="orgs-invites-section">
        <div className="mb-2 flex items-center justify-between">
          <span className="text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
            {t("teams.invites")}
          </span>
          <button
            type="button"
            data-testid="org-invite-create"
            onClick={() => void createInvite()}
            className="ovo-btn-primary text-xs"
            style={{ padding: "0.2rem 0.6rem" }}
          >
            {t("teams.generateInvite")}
          </button>
        </div>
        {invites.map((invite) => (
          <div key={invite.id} className="mb-1 flex flex-wrap items-center gap-2 text-xs">
            <code className="font-mono" data-testid={`org-invite-code-${invite.id}`}>
              {invite.code}
            </code>
            <span style={{ color: "var(--ink-muted)" }}>
              {invite.role} · {invite.uses_count}
              {invite.max_uses ? `/${invite.max_uses}` : ""} uses
            </span>
            <button
              type="button"
              onClick={async () => {
                await api.revokeInvite(org.id, invite.id);
                await onChanged();
              }}
              className="ml-auto ovo-btn-ghost ovo-btn-danger text-xs"
              style={{ padding: "0.1rem 0.45rem" }}
            >
              {t("common.delete")}
            </button>
          </div>
        ))}
      </section>
      )}

      {/* Permission groups */}
      <section className="ovo-panel p-4" data-testid="orgs-groups-section">
        <div className="mb-2 text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
          {t("orgs.groups")}
        </div>

        {groups.length === 0 && (
          <div className="mb-2 text-xs" style={{ color: "var(--ink-muted)" }}>
            {t("orgs.noGroups")}
          </div>
        )}
        <div className="space-y-2">
          {groups.map((group) => (
            <OrgGroupCard
              key={group.id}
              group={group}
              org={org}
              members={members}
              orgConnections={orgConnections}
              devices={devices}
              workspaces={workspaces}
              onChanged={onChanged}
            />
          ))}
        </div>

        {/* New group form */}
        <div className="ovo-inset mt-3 p-3">
          <div className="mb-1.5 text-xs font-semibold" style={{ color: "var(--ink-primary)" }}>
            {t("orgs.newGroup")}
          </div>
          <div className="grid gap-2 sm:grid-cols-3">
            <div>
              <label htmlFor="org-group-name" className="ovo-label">
                {t("orgs.groupName")}
              </label>
              <input
                id="org-group-name"
                data-testid="org-group-name"
                value={groupName}
                onChange={(event) => setGroupName(event.target.value)}
                className="ovo-input"
              />
            </div>
            <div>
              <label htmlFor="org-group-device-access" className="ovo-label">
                {t("orgs.deviceAccess")}
              </label>
              <select
                id="org-group-device-access"
                data-testid="org-group-device-access"
                value={groupDeviceAccess}
                onChange={(event) =>
                  setGroupDeviceAccess(event.target.value as (typeof ACCESS_LEVELS)[number])
                }
                className="ovo-input"
              >
                {ACCESS_LEVELS.map((level) => (
                  <option key={level} value={level}>
                    {t(`orgs.access.${level}`)}
                  </option>
                ))}
              </select>
            </div>
            <div>
              <label htmlFor="org-group-workspace-access" className="ovo-label">
                {t("orgs.workspaceAccess")}
              </label>
              <select
                id="org-group-workspace-access"
                data-testid="org-group-workspace-access"
                value={groupWorkspaceAccess}
                onChange={(event) =>
                  setGroupWorkspaceAccess(event.target.value as (typeof ACCESS_LEVELS)[number])
                }
                className="ovo-input"
              >
                {ACCESS_LEVELS.map((level) => (
                  <option key={level} value={level}>
                    {t(`orgs.access.${level}`)}
                  </option>
                ))}
              </select>
            </div>
          </div>
          {groupError && (
            <div className="mt-1.5 text-xs" style={{ color: "var(--danger)" }}>
              {groupError}
            </div>
          )}
          <button
            type="button"
            data-testid="org-group-create"
            disabled={!groupName.trim()}
            onClick={() => void createGroup()}
            className="ovo-btn-primary mt-2 text-xs"
          >
            {t("common.save")}
          </button>
        </div>
      </section>
    </div>
  );
}

function OrgGroupCard({
  group,
  org,
  members,
  orgConnections,
  devices,
  workspaces,
  onChanged,
}: {
  group: OrgGroup;
  org: Team;
  members: TeamMember[];
  orgConnections: ModelConnection[];
  devices: Device[];
  workspaces: WorkspaceItem[];
  onChanged: () => Promise<void>;
}) {
  const { t } = useI18n();
  const [name, setName] = useState(group.name);
  const [deviceAccess, setDeviceAccess] = useState(group.device_access || "none");
  const [workspaceAccess, setWorkspaceAccess] = useState(group.workspace_access || "none");
  // `null` = all org resources allowed; `string[]` = explicit allowlist.
  const [modelIds, setModelIds] = useState<string[] | null>(
    group.allowed_model_connection_ids ?? null,
  );
  const [deviceIds, setDeviceIds] = useState<string[] | null>(
    group.allowed_device_ids ?? null,
  );
  const [workspaceIds, setWorkspaceIds] = useState<string[] | null>(
    group.allowed_workspace_ids ?? null,
  );
  const [busy, setBusy] = useState(false);

  const memberById = useMemoMap(members);
  const assignableMembers = members.filter(
    (member) => !(group.member_user_ids ?? []).includes(member.user_id),
  );

  const save = async () => {
    setBusy(true);
    try {
      await api.updateOrgGroup(org.id, group.id, {
        name: name.trim() || group.name,
        device_access: deviceAccess,
        allowed_device_ids: deviceAccess === "none" ? null : deviceIds,
        workspace_access: workspaceAccess,
        allowed_workspace_ids: workspaceAccess === "none" ? null : workspaceIds,
        allowed_model_connection_ids: modelIds,
      });
      await onChanged();
    } finally {
      setBusy(false);
    }
  };

  const removeMember = async (userId: string) => {
    await api.removeOrgGroupMember(org.id, group.id, userId);
    await onChanged();
  };

  const assignMember = async (userId: string) => {
    if (!userId) return;
    await api.assignOrgGroupMember(org.id, group.id, userId);
    await onChanged();
  };

  return (
    <div data-testid={`org-group-${group.id}`} className="ovo-inset p-3">
      <div className="flex flex-wrap items-center gap-2">
        <label htmlFor={`org-group-rename-${group.id}`} className="sr-only">
          {t("orgs.groupName")}
        </label>
        <input
          id={`org-group-rename-${group.id}`}
          data-testid={`org-group-rename-${group.id}`}
          value={name}
          onChange={(event) => setName(event.target.value)}
          className="ovo-input text-xs"
          style={{ width: "10rem", padding: "0.2rem 0.5rem" }}
        />
        <label
          className="flex items-center gap-1 text-[11px]"
          style={{ color: "var(--ink-muted)" }}
        >
          {t("orgs.deviceAccess")}
          <select
            aria-label={`${group.name} ${t("orgs.deviceAccess")}`}
            data-testid={`org-group-device-${group.id}`}
            value={deviceAccess}
            onChange={(event) => setDeviceAccess(event.target.value)}
            className="ovo-input text-xs"
            style={{ width: "auto", padding: "0.15rem 0.4rem" }}
          >
            {ACCESS_LEVELS.map((level) => (
              <option key={level} value={level}>
                {t(`orgs.access.${level}`)}
              </option>
            ))}
          </select>
        </label>
        <label
          className="flex items-center gap-1 text-[11px]"
          style={{ color: "var(--ink-muted)" }}
        >
          {t("orgs.workspaceAccess")}
          <select
            aria-label={`${group.name} ${t("orgs.workspaceAccess")}`}
            data-testid={`org-group-workspace-${group.id}`}
            value={workspaceAccess}
            onChange={(event) => setWorkspaceAccess(event.target.value)}
            className="ovo-input text-xs"
            style={{ width: "auto", padding: "0.15rem 0.4rem" }}
          >
            {ACCESS_LEVELS.map((level) => (
              <option key={level} value={level}>
                {t(`orgs.access.${level}`)}
              </option>
            ))}
          </select>
        </label>
        <div className="ml-auto flex items-center gap-1.5">
          <button
            type="button"
            data-testid={`org-group-save-${group.id}`}
            disabled={busy}
            onClick={() => void save()}
            className="ovo-btn text-xs"
            style={{ padding: "0.15rem 0.55rem" }}
          >
            {t("common.save")}
          </button>
          <button
            type="button"
            data-testid={`org-group-delete-${group.id}`}
            onClick={async () => {
              await api.deleteOrgGroup(org.id, group.id);
              await onChanged();
            }}
            className="ovo-btn-ghost ovo-btn-danger text-xs"
            style={{ padding: "0.15rem 0.45rem" }}
          >
            <IconTrash size={12} />
          </button>
        </div>
      </div>

      {/* Org model checkboxes */}
      <div className="mt-2">
        <div className="text-[11px] font-semibold" style={{ color: "var(--ink-muted)" }}>
          {t("orgs.groupModels")}
        </div>
        {orgConnections.length === 0 ? (
          <div className="text-[11px]" style={{ color: "var(--ink-muted)" }}>
            {t("settings.noConnections")}
          </div>
        ) : (
          <div className="mt-1 flex flex-wrap gap-2">
            {orgConnections.map((connection) => (
              <label
                key={connection.id}
                className="flex items-center gap-1.5 text-xs"
                style={{ color: "var(--ink-secondary)" }}
              >
                <input
                  type="checkbox"
                  data-testid={`org-group-model-${group.id}-${connection.id}`}
                  checked={modelIds === null || modelIds.includes(connection.id)}
                  onChange={() =>
                    setModelIds((current) => {
                      const base = current ?? orgConnections.map((item) => item.id);
                      return base.includes(connection.id)
                        ? base.filter((id) => id !== connection.id)
                        : [...base, connection.id];
                    })
                  }
                />
                {connection.name}
              </label>
            ))}
          </div>
        )}
      </div>

      {/* Org device allowlist (when device_access != none) */}
      {deviceAccess !== "none" && (
        <div className="mt-2">
          <div className="text-[11px] font-semibold" style={{ color: "var(--ink-muted)" }}>
            {t("orgs.groupDevices")}
          </div>
          <div className="mt-1 flex flex-wrap gap-2">
            <label
              className="flex items-center gap-1.5 text-xs"
              style={{ color: "var(--ink-secondary)" }}
            >
              <input
                type="checkbox"
                data-testid={`org-group-device-all-${group.id}`}
                checked={deviceIds === null}
                onChange={(event) => setDeviceIds(event.target.checked ? null : [])}
              />
              {t("orgs.allOrgResources")}
            </label>
            {devices.map((device) => (
              <label
                key={device.id}
                className="flex items-center gap-1.5 text-xs"
                style={{ color: "var(--ink-secondary)" }}
              >
                <input
                  type="checkbox"
                  data-testid={`org-group-device-item-${group.id}-${device.id}`}
                  checked={deviceIds === null || deviceIds.includes(device.id)}
                  onChange={() =>
                    setDeviceIds((current) => {
                      const base = current ?? devices.map((item) => item.id);
                      return base.includes(device.id)
                        ? base.filter((id) => id !== device.id)
                        : [...base, device.id];
                    })
                  }
                />
                {device.name}
              </label>
            ))}
          </div>
        </div>
      )}

      {/* Org workspace allowlist (when workspace_access != none) */}
      {workspaceAccess !== "none" && (
        <div className="mt-2">
          <div className="text-[11px] font-semibold" style={{ color: "var(--ink-muted)" }}>
            {t("orgs.groupWorkspaces")}
          </div>
          <div className="mt-1 flex flex-wrap gap-2">
            <label
              className="flex items-center gap-1.5 text-xs"
              style={{ color: "var(--ink-secondary)" }}
            >
              <input
                type="checkbox"
                data-testid={`org-group-workspace-all-${group.id}`}
                checked={workspaceIds === null}
                onChange={(event) => setWorkspaceIds(event.target.checked ? null : [])}
              />
              {t("orgs.allOrgResources")}
            </label>
            {workspaces.map((workspace) => (
              <label
                key={workspace.id}
                className="flex items-center gap-1.5 text-xs"
                style={{ color: "var(--ink-secondary)" }}
              >
                <input
                  type="checkbox"
                  data-testid={`org-group-workspace-item-${group.id}-${workspace.id}`}
                  checked={workspaceIds === null || workspaceIds.includes(workspace.id)}
                  onChange={() =>
                    setWorkspaceIds((current) => {
                      const base = current ?? workspaces.map((item) => item.id);
                      return base.includes(workspace.id)
                        ? base.filter((id) => id !== workspace.id)
                        : [...base, workspace.id];
                    })
                  }
                />
                {workspace.name}
              </label>
            ))}
          </div>
        </div>
      )}

      {/* Members */}
      <div className="mt-2">
        <div className="text-[11px] font-semibold" style={{ color: "var(--ink-muted)" }}>
          {t("teams.members")}
        </div>
        <div className="mt-1 flex flex-wrap items-center gap-1.5">
          {(group.member_user_ids ?? []).map((userId) => (
            <span
              key={userId}
              data-testid={`org-group-member-${group.id}-${userId}`}
              className="ovo-badge"
            >
              {memberById.get(userId) ?? userId}
              <button
                type="button"
                aria-label={`${t("common.delete")} ${memberById.get(userId) ?? userId}`}
                data-testid={`org-group-unmember-${group.id}-${userId}`}
                onClick={() => void removeMember(userId)}
                className="cursor-pointer"
                style={{ background: "none", border: "none", color: "inherit", padding: 0 }}
              >
                ✕
              </button>
            </span>
          ))}
          <select
            aria-label={t("orgs.assignMember")}
            data-testid={`org-group-assign-${group.id}`}
            value=""
            onChange={async (event) => {
              await assignMember(event.target.value);
            }}
            className="ovo-input text-xs"
            style={{ width: "auto", padding: "0.15rem 0.4rem" }}
          >
            <option value="">{t("orgs.assignMember")}</option>
            {assignableMembers.map((member) => (
              <option key={member.user_id} value={member.user_id}>
                {member.display_name}
              </option>
            ))}
          </select>
        </div>
      </div>
    </div>
  );
}

/** userId -> display name map (small helper to keep OrgGroupCard tidy). */
function useMemoMap(members: TeamMember[]): Map<string, string> {
  const map = new Map<string, string>();
  for (const member of members) map.set(member.user_id, member.display_name);
  return map;
}