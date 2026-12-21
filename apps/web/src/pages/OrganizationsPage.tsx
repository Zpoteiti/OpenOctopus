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

import { useCallback, useEffect, useState } from "react";

import { ChannelManager } from "../components/ChannelManager";
import { IconTrash } from "../components/Icons";
import { ModelProviderPanel } from "../components/ModelProviderPanel";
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
import { useTeams } from "../state/teams";

type OrgTab = "members" | "models" | "channels" | "resources";

const ACCESS_LEVELS = ["none", "viewer", "editor"] as const;

export function OrganizationsPage() {
  const { t } = useI18n();
  const { teams, activeTeam, createTeam, joinTeam, refresh: refreshTeams } = useTeams();
  const orgs = teams.filter((team) => !team.is_personal);

  const [selectedOrgId, setSelectedOrgId] = useState<string | null>(null);
  const [tab, setTab] = useState<OrgTab>("members");
  const [joinCode, setJoinCode] = useState("");
  const [newOrgName, setNewOrgName] = useState("");
  const [error, setError] = useState<string | null>(null);

  // Per-org data
  const [org, setOrg] = useState<Team | null>(null);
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
      setOrg(await api.getTeam(selectedOrg.id));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setOrg(selectedOrg);
    }
    setMembers(await safe(api.listMembers(selectedOrg.id), []));
    setInvites(await safe(api.listInvites(selectedOrg.id), []));
    setGroups(
      typeof api.listOrgGroups === "function"
        ? await safe(api.listOrgGroups(selectedOrg.id), [])
        : [],
    );
    setOrgConnections(
      typeof api.listOrgModelConnections === "function"
        ? await safe(api.listOrgModelConnections(selectedOrg.id), [])
        : [],
    );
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
      setSelectedOrgId(team.id);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const ownerCount = members.filter((member) => member.role === "owner").length;
  const soleOwner = ownerCount <= 1;

  const tabs: Array<{ id: OrgTab; labelKey: string }> = [
    { id: "members", labelKey: "orgs.tab.members" },
    { id: "models", labelKey: "orgs.tab.models" },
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
              <label htmlFor="org-join-code" className="sr-only">
                {t("orgs.joinCode")}
              </label>
              <input
                id="org-join-code"
                data-testid="org-join-code"
                value={joinCode}
                onChange={(event) => setJoinCode(event.target.value)}
                placeholder={t("orgs.joinCodePlaceholder")}
                className="ovo-input text-xs"
                style={{ width: "9rem", padding: "0.25rem 0.55rem" }}
              />
              <button
                type="button"
                data-testid="org-join-submit"
                disabled={!joinCode.trim()}
                onClick={() => void submitJoin()}
                className="ovo-btn text-xs"
                style={{ padding: "0.25rem 0.6rem" }}
              >
                {t("orgs.joinCode")}
              </button>
              <input
                id="org-new-name"
                data-testid="org-new-name"
                value={newOrgName}
                onChange={(event) => setNewOrgName(event.target.value)}
                placeholder={t("orgs.newOrgName")}
                className="ovo-input text-xs"
                style={{ width: "9rem", padding: "0.25rem 0.55rem" }}
              />
              <button
                type="button"
                data-testid="org-new-submit"
                disabled={!newOrgName.trim()}
                onClick={() => void submitCreate()}
                className="ovo-btn-primary text-xs"
                style={{ padding: "0.25rem 0.6rem" }}
              >
                {t("orgs.newOrg")}
              </button>
            </div>
          </div>
        )}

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
                soleOwner={soleOwner}
                onChanged={refreshOrg}
              />
            )}

            {tab === "models" && (
              <section className="ovo-panel p-4" data-testid="orgs-models-tab">
                <label
                  className="flex items-center gap-2 text-sm"
                  style={{ color: "var(--ink-secondary)" }}
                >
                  <input
                    type="checkbox"
                    data-testid="org-share-models"
                    checked={Boolean(org?.share_org_models)}
                    onChange={async (event) => {
                      await api.updateTeam(selectedOrg.id, {
                        share_org_models: event.target.checked,
                      });
                      await refreshOrg();
                      await refreshTeams();
                    }}
                  />
                  {t("orgs.shareModels")}
                </label>
                <p className="ovo-hint">{t("orgs.shareModelsHint")}</p>
                <div className="mt-3">
                  <ModelProviderPanel
                    scope="org"
                    teamId={selectedOrg.id}
                    base="orgmodel"
                    saveTestid="orgmodel-save"
                    onChanged={refreshOrg}
                  />
                </div>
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
  soleOwner,
  onChanged,
}: {
  org: Team;
  members: TeamMember[];
  invites: Invite[];
  groups: OrgGroup[];
  orgConnections: ModelConnection[];
  soleOwner: boolean;
  onChanged: () => Promise<void>;
}) {
  const { t } = useI18n();
  const [groupName, setGroupName] = useState("");
  const [groupDeviceAccess, setGroupDeviceAccess] = useState<(typeof ACCESS_LEVELS)[number]>("none");
  const [groupWorkspaceAccess, setGroupWorkspaceAccess] = useState<(typeof ACCESS_LEVELS)[number]>("none");
  const [groupError, setGroupError] = useState<string | null>(null);

  const createGroup = async () => {
    if (!groupName.trim()) return;
    setGroupError(null);
    try {
      await api.createOrgGroup(org.id, {
        name: groupName.trim(),
        device_access: groupDeviceAccess,
        workspace_access: groupWorkspaceAccess,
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
        {soleOwner && (
          <p className="ovo-hint" style={{ marginBottom: "0.4rem" }} data-testid="sole-owner-hint">
            {t("settings.soleOwnerHint")}
          </p>
        )}
        {members.map((member) => (
          <div
            key={member.user_id}
            data-testid={`member-${member.user_id}`}
            className="mb-1 flex flex-wrap items-center gap-2 text-sm"
          >
            <span style={{ color: "var(--ink-primary)" }}>{member.display_name}</span>
            <span className="text-xs" style={{ color: "var(--ink-muted)" }}>
              {member.email}
            </span>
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
            {/* Sole owner: hiding Delete keeps the org from orphaning. */}
            {!(soleOwner && member.role === "owner") && (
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

      {/* Invites */}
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
  onChanged,
}: {
  group: OrgGroup;
  org: Team;
  members: TeamMember[];
  orgConnections: ModelConnection[];
  onChanged: () => Promise<void>;
}) {
  const { t } = useI18n();
  const [name, setName] = useState(group.name);
  const [deviceAccess, setDeviceAccess] = useState(group.device_access || "none");
  const [workspaceAccess, setWorkspaceAccess] = useState(group.workspace_access || "none");
  // `null` = all org models allowed; `string[]` = explicit whitelist (may be empty).
  const [modelIds, setModelIds] = useState<string[] | null>(
    group.allowed_model_connection_ids ?? null,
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
        workspace_access: workspaceAccess,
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