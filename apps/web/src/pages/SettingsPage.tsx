/**
 * Settings page — one well-organized, scrollable layout (centered max-w-4xl)
 * with quick-jump anchors and `?tab=` deep links (HashRouter-safe: the query
 * is parsed from the hash, so the page also renders outside a Router in
 * unit tests).
 *
 * Sections (all always rendered — the settings test contract asserts every
 * block is present on a fresh team):
 *  - Preferences: theme, language, native SearXNG search, account deletion.
 *  - Organization: permission-mode cards + synced select, BYOK, org search,
 *    members (sole-owner delete hidden), invites, PAT tokens.
 *  - Models: provider presets + catalog-backed dropdown, My/Org connections,
 *    the three-tier form with preserved testids, resolve badge.
 *  - IM Channels: visual configuration forms for Discord / Telegram / Slack /
 *    WeCom / WeChat iLink + live connection management (enable, policy,
 *    test send, delete, identities).
 *  - Tokens: PAT list (plaintext shown exactly once — QA P1-5).
 */

import { useCallback, useEffect, useRef, useState } from "react";

import { api, ApiError } from "../lib/api";
import { useI18n } from "../lib/i18n";
import { useTheme } from "../lib/theme";
import type {
  ApiToken,
  ChannelConnection,
  ChannelIdentity,
  Invite,
  ModelCatalogProvider,
  ModelConfig,
  ModelConfigTest,
  ModelConnection,
  ModelResolve,
  OwnedResources,
  ResourceDisposition,
  Team,
  TeamMember,
  TrialPolicy,
} from "../lib/types";
import { useAuth } from "../state/auth";
import { useTeams } from "../state/teams";
import { IconCheck, IconCopy, IconTrash } from "../components/Icons";

const PERMISSION_MODES = [
  { value: "read_only", titleKey: "settings.perm.readOnly", descKey: "settings.perm.readOnlyDesc" },
  { value: "request_review", titleKey: "settings.perm.requestReview", descKey: "settings.perm.requestReviewDesc" },
  { value: "turbo", titleKey: "settings.perm.turbo", descKey: "settings.perm.turboDesc" },
] as const;

const PROVIDER_PRESETS = [
  { id: "openai", baseUrl: "https://api.openai.com/v1" },
  { id: "anthropic", baseUrl: "https://api.anthropic.com" },
  { id: "gemini", baseUrl: "https://generativelanguage.googleapis.com" },
  { id: "siliconflow", baseUrl: "https://api.siliconflow.cn/v1" },
  { id: "deepseek", baseUrl: "https://api.deepseek.com" },
  { id: "openrouter", baseUrl: "https://openrouter.ai/api/v1" },
  { id: "custom", baseUrl: "" },
] as const;

const CHANNEL_KINDS = ["discord", "telegram", "slack", "wecom", "wechat"] as const;

type ChannelKind = (typeof CHANNEL_KINDS)[number];

export function SettingsPage() {
  const { t, locale, setLocale } = useI18n();
  const { theme, setTheme } = useTheme();
  const { user, logout, refreshMe } = useAuth();
  const { activeTeam, refresh: refreshTeams } = useTeams();
  const [team, setTeam] = useState<Team | null>(null);
  const [personalConfigs, setPersonalConfigs] = useState<ModelConfig[]>([]);
  const [teamConfigs, setTeamConfigs] = useState<ModelConfig[]>([]);
  const [resolve, setResolve] = useState<ModelResolve | null>(null);
  const [trial, setTrial] = useState<TrialPolicy | null>(null);
  const [members, setMembers] = useState<TeamMember[]>([]);
  const [invites, setInvites] = useState<Invite[]>([]);
  const [tokens, setTokens] = useState<ApiToken[]>([]);
  const [channels, setChannels] = useState<ChannelConnection[]>([]);
  const [myConnections, setMyConnections] = useState<ModelConnection[]>([]);
  const [orgConnections, setOrgConnections] = useState<ModelConnection[]>([]);
  const [catalogProviders, setCatalogProviders] = useState<ModelCatalogProvider[]>([]);
  const [error, setError] = useState<string | null>(null);

  // Model form state (shared by personal + team tiers).
  const [provider, setProvider] = useState("openai");
  const [modelName, setModelName] = useState("gpt-4o");
  const [apiKey, setApiKey] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<ModelConfigTest | null>(null);
  const [testError, setTestError] = useState<string | null>(null);

  // Org search settings (local mirror of the team row).
  const [searxngUrl, setSearxngUrl] = useState("");

  // QA P1-5: PAT plaintext shown exactly once at creation.
  const [createdToken, setCreatedToken] = useState<string | null>(null);
  const [tokenCopied, setTokenCopied] = useState(false);

  const refreshAll = useCallback(async () => {
    if (!activeTeam) return;
    try {
      // QA P1-1: the resolve probe 404s on a team without any model config —
      // that is NOT an error, it simply means "nothing resolved yet". Catch it
      // per-call so the remaining sections all render.
      const resolvePromise = api.resolveModel(activeTeam.id).catch((err: unknown) => {
        if (err instanceof ApiError && err.status === 404) return null;
        throw err;
      });
      const [
        teamRow,
        personal,
        teamModelConfigs,
        resolveRow,
        trialRow,
        memberRows,
        inviteRows,
        tokenRows,
        channelRows,
      ] = await Promise.all([
        api.getTeam(activeTeam.id),
        api.personalModelConfigs(),
        api.teamModelConfigs(activeTeam.id),
        resolvePromise,
        api.trialPolicy(),
        api.listMembers(activeTeam.id),
        api.listInvites(activeTeam.id),
        api.listTokens(),
        api.listChannels(activeTeam.id),
      ]);
      setTeam(teamRow);
      setPersonalConfigs(personal);
      setTeamConfigs(teamModelConfigs);
      setResolve(resolveRow);
      setTrial(trialRow);
      setMembers(memberRows);
      setInvites(inviteRows);
      setTokens(tokenRows);
      setChannels(channelRows);
      setSearxngUrl(teamRow.searxng_url ?? "");
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [activeTeam]);

  // Model connections + catalog: graceful — absent endpoints simply leave
  // these lists empty (the rest of the page is unaffected).
  const refreshConnections = useCallback(async () => {
    if (!activeTeam) return;
    try {
      if (typeof api.listMyModelConnections === "function") {
        const list = await api.listMyModelConnections();
        setMyConnections(Array.isArray(list) ? list : []);
      }
    } catch {
      // Non-fatal.
    }
    try {
      if (typeof api.listOrgModelConnections === "function") {
        const list = await api.listOrgModelConnections(activeTeam.id);
        setOrgConnections(Array.isArray(list) ? list : []);
      }
    } catch {
      // Non-fatal.
    }
    try {
      if (typeof api.getModelCatalog === "function") {
        const catalog = await api.getModelCatalog();
        setCatalogProviders(Array.isArray(catalog?.providers) ? catalog.providers : []);
      }
    } catch {
      // Non-fatal: preset dropdowns simply stay hidden.
    }
  }, [activeTeam]);

  useEffect(() => {
    void refreshAll();
    void refreshConnections();
  }, [refreshAll, refreshConnections]);

  // `?tab=` deep link (parsed from the HASH so the page works outside a
  // Router too — unit tests render it bare).
  useEffect(() => {
    const hash = window.location.hash ?? "";
    const queryIndex = hash.indexOf("?");
    if (queryIndex === -1) return;
    const params = new URLSearchParams(hash.slice(queryIndex + 1));
    const tab = params.get("tab");
    if (!tab) return;
    const section = document.getElementById(`settings-section-${tab}`);
    section?.scrollIntoView({ behavior: "smooth", block: "start" });
  }, []);

  const saveModelConfig = async (scope: "personal" | "team") => {
    if (!activeTeam) return;
    const payload: Record<string, unknown> = {
      provider,
      model_name: modelName,
      is_default: scope === "personal" ? personalConfigs.length === 0 : teamConfigs.length === 0,
    };
    if (apiKey.trim()) payload.api_key = apiKey.trim();
    if (baseUrl.trim()) payload.base_url = baseUrl.trim();
    if (scope === "personal") {
      await api.upsertPersonalModelConfig(payload);
    } else {
      await api.upsertTeamModelConfig(activeTeam.id, payload);
    }
    setApiKey("");
    await refreshAll();
  };

  // QA P2-10: lightweight connectivity probe (server never echoes the key).
  const testConnection = async () => {
    if (!activeTeam) return;
    setTesting(true);
    setTestResult(null);
    setTestError(null);
    try {
      const payload: Record<string, unknown> = {
        provider,
        model_name: modelName,
        team_id: activeTeam.id,
      };
      if (apiKey.trim()) payload.api_key = apiKey.trim();
      if (baseUrl.trim()) payload.base_url = baseUrl.trim();
      const result = await api.testModelConfig(payload);
      setTestResult(result);
    } catch (err) {
      setTestError(err instanceof Error ? err.message : String(err));
    } finally {
      setTesting(false);
    }
  };

  const createToken = async () => {
    // QA P1-5: keep the plaintext for ONE display; the list only ever shows
    // metadata afterwards.
    const created = await api.createToken(`pat-${Date.now()}`);
    setCreatedToken(created.token);
    setTokenCopied(false);
    await refreshAll();
  };

  const copyCreatedToken = async () => {
    if (!createdToken) return;
    try {
      await navigator.clipboard.writeText(createdToken);
      setTokenCopied(true);
    } catch {
      // Clipboard unavailable (e.g. insecure context): select-and-copy fallback.
      const textarea = document.createElement("textarea");
      textarea.value = createdToken;
      document.body.appendChild(textarea);
      textarea.select();
      document.execCommand("copy");
      document.body.removeChild(textarea);
      setTokenCopied(true);
    }
  };

  const updateTeamField = async (field: string, value: unknown) => {
    if (!activeTeam) return;
    await api.updateTeam(activeTeam.id, { [field]: value });
    await refreshAll();
    await refreshTeams();
  };

  const createInvite = async () => {
    if (!activeTeam) return;
    await api.createInvite(activeTeam.id, { role: "member" });
    await refreshAll();
  };

  const applyPreset = (presetId: string) => {
    setProvider(presetId === "custom" ? "" : presetId);
    const preset = PROVIDER_PRESETS.find((item) => item.id === presetId);
    if (preset && preset.baseUrl) {
      setBaseUrl(preset.baseUrl);
      return;
    }
    // Fall back to the catalog's own default base URL when known.
    const catalogEntry = catalogProviders.find((item) => item.id === presetId);
    if (catalogEntry?.default_base_url) setBaseUrl(catalogEntry.default_base_url);
  };

  const ownerCount = members.filter((member) => member.role === "owner").length;
  const soleOwner = ownerCount <= 1;

  const catalogProviderForForm = catalogProviders.find((item) => item.id === provider);

  const jumpTargets = [
    { id: "preferences", labelKey: "settings.jump.preferences" },
    { id: "organization", labelKey: "settings.jump.organization" },
    { id: "models", labelKey: "settings.jump.models" },
    { id: "channels", labelKey: "settings.jump.channels" },
    { id: "tokens", labelKey: "settings.jump.tokens" },
  ];

  return (
    <div className="h-full overflow-auto" data-testid="settings-page">
      <div className="mx-auto w-full max-w-4xl px-4 py-5">
        <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-base font-semibold" style={{ color: "var(--ink-primary)" }}>
            {t("nav.settings")}
          </h2>
          <nav aria-label={t("nav.settings")} className="flex flex-wrap gap-1">
            {jumpTargets.map((target) => (
              <button
                key={target.id}
                type="button"
                data-testid={`settings-jump-${target.id}`}
                onClick={() =>
                  document
                    .getElementById(`settings-section-${target.id}`)
                    ?.scrollIntoView({ behavior: "smooth", block: "start" })
                }
                className="ovo-btn-ghost text-xs"
                style={{ padding: "0.2rem 0.55rem" }}
              >
                {t(target.labelKey)}
              </button>
            ))}
          </nav>
        </div>

        {error && (
          <div className="mb-2 text-sm" style={{ color: "var(--danger)" }}>
            {error}
          </div>
        )}
        {!activeTeam && (
          <div className="text-sm" style={{ color: "var(--ink-muted)" }}>
            {t("common.loading")}
          </div>
        )}

        {/* -- Preferences ------------------------------------------------------ */}
        <section
          id="settings-section-preferences"
          data-testid="settings-section-preferences"
          className="ovo-panel mb-4 p-4"
        >
          <SectionTitle>{t("settings.preferences")}</SectionTitle>
          <div className="grid gap-3 sm:grid-cols-2">
            <div>
              <label htmlFor="pref-theme" className="ovo-label">
                {t("settings.theme")}
              </label>
              <select
                id="pref-theme"
                data-testid="pref-theme"
                value={theme}
                onChange={(event) => setTheme(event.target.value === "light" ? "light" : "dark")}
                className="ovo-input"
              >
                <option value="dark">{t("settings.themeDark")}</option>
                <option value="light">{t("settings.themeLight")}</option>
              </select>
            </div>
            <div>
              <label htmlFor="pref-language" className="ovo-label">
                {t("settings.language")}
              </label>
              <select
                id="pref-language"
                data-testid="pref-language"
                value={locale}
                onChange={(event) => setLocale(event.target.value === "zh" ? "zh" : "en")}
                className="ovo-input"
              >
                <option value="zh">中文</option>
                <option value="en">English</option>
              </select>
            </div>
          </div>

          <label
            className="mt-3 flex items-center gap-2 text-sm"
            style={{ color: "var(--ink-secondary)" }}
          >
            <input
              type="checkbox"
              data-testid="pref-native-search"
              checked={Boolean(user?.enable_native_search)}
              onChange={async (event) => {
                const next = event.target.checked;
                await api.updateMyPreferences({ enable_native_search: next });
                await refreshMe().catch(() => undefined);
              }}
            />
            {t("settings.nativeSearch")}
          </label>
          <p className="ovo-hint">{t("settings.nativeSearchHint")}</p>

          <div className="mt-4" style={{ borderTop: "1px solid var(--border)", paddingTop: "0.9rem" }}>
            <div className="text-xs font-semibold" style={{ color: "var(--ink-secondary)" }}>
              {t("settings.account")}
            </div>
            <p className="ovo-hint" style={{ marginBottom: "0.5rem" }}>
              {t("settings.deleteAccountHint")}
            </p>
            <AccountDeletionFlow
              onDone={() => {
                logout();
                window.location.hash = "#/login";
              }}
            />
          </div>
        </section>

        {activeTeam && team && (
          <>
            {/* -- Organization ---------------------------------------------------- */}
            <section
              id="settings-section-organization"
              data-testid="settings-section-organization"
              className="ovo-panel mb-4 p-4"
            >
              <SectionTitle>
                {t("teams.settings")} — {team.name}
                <span
                  className="ovo-badge ml-2"
                  data-testid="members-scope-badge"
                >
                  {team.is_personal ? t("settings.membersScope.personal") : t("settings.membersScope.org")}
                </span>
              </SectionTitle>

              <div className="mb-1 text-xs font-semibold" style={{ color: "var(--ink-secondary)" }}>
                {t("teams.permissionMode")}
              </div>
              <div className="grid gap-2 sm:grid-cols-3">
                {PERMISSION_MODES.map((mode) => {
                  const active = team.permission_mode === mode.value;
                  return (
                    <button
                      key={mode.value}
                      type="button"
                      data-testid={`perm-card-${mode.value}`}
                      aria-pressed={active}
                      onClick={() => void updateTeamField("permission_mode", mode.value)}
                      className="ovo-panel px-3 py-2.5 text-left"
                      style={
                        active
                          ? { borderColor: "var(--accent)", boxShadow: "0 0 0 1px var(--accent)" }
                          : undefined
                      }
                    >
                      <div className="text-xs font-semibold" style={{ color: "var(--ink-primary)" }}>
                        {t(mode.titleKey)}
                      </div>
                      <div className="mt-0.5 text-[11px]" style={{ color: "var(--ink-muted)" }}>
                        {t(mode.descKey)}
                      </div>
                    </button>
                  );
                })}
              </div>
              <div className="mt-2">
                <label htmlFor="team-permission-mode" className="ovo-label">
                  {t("teams.permissionMode")}
                </label>
                <select
                  id="team-permission-mode"
                  data-testid="team-permission-mode"
                  value={team.permission_mode}
                  onChange={(event) => void updateTeamField("permission_mode", event.target.value)}
                  className="ovo-input"
                  style={{ width: "auto" }}
                >
                  <option value="read_only">read_only</option>
                  <option value="request_review">request_review</option>
                  <option value="turbo">turbo</option>
                </select>
              </div>

              <div className="mt-3">
                <label
                  className="flex items-center gap-2 text-sm"
                  style={{ color: "var(--ink-secondary)" }}
                >
                  <input
                    type="checkbox"
                    data-testid="team-allow-byok"
                    checked={team.allow_member_byok}
                    onChange={(event) => void updateTeamField("allow_member_byok", event.target.checked)}
                  />
                  {t("teams.allowByok")}
                </label>
                <p className="ovo-hint">{t("settings.byokHint")}</p>
              </div>

              <div className="mt-3 grid gap-2 sm:grid-cols-2">
                <label
                  className="flex items-center gap-2 text-sm"
                  style={{ color: "var(--ink-secondary)" }}
                >
                  <input
                    type="checkbox"
                    data-testid="org-native-search"
                    checked={Boolean(team.enable_native_search)}
                    onChange={(event) => void updateTeamField("enable_native_search", event.target.checked)}
                  />
                  {t("settings.orgNativeSearch")}
                </label>
                <div>
                  <label htmlFor="org-searxng-url" className="ovo-label">
                    {t("settings.searxngUrl")}
                  </label>
                  <input
                    id="org-searxng-url"
                    data-testid="org-searxng-url"
                    value={searxngUrl}
                    onChange={(event) => setSearxngUrl(event.target.value)}
                    onBlur={() => {
                      if ((team.searxng_url ?? "") !== searxngUrl) {
                        void updateTeamField("searxng_url", searxngUrl || null);
                      }
                    }}
                    onKeyDown={(event) => {
                      if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                        event.preventDefault();
                        void updateTeamField("searxng_url", searxngUrl || null);
                      }
                    }}
                    aria-describedby="org-searxng-hint"
                    className="ovo-input"
                  />
                  <p id="org-searxng-hint" className="ovo-hint">
                    {t("settings.searxngHint")}
                  </p>
                </div>
              </div>

              {/* -- Members ------------------------------------------------------- */}
              <div className="mt-4" style={{ borderTop: "1px solid var(--border)", paddingTop: "0.9rem" }}>
                <div className="mb-2 text-xs font-semibold" style={{ color: "var(--ink-secondary)" }}>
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
                        await api.setMemberRole(activeTeam.id, member.user_id, event.target.value);
                        await refreshAll();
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
                          await api.removeMember(activeTeam.id, member.user_id);
                          await refreshAll();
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
              </div>

              {/* -- Invites --------------------------------------------------------- */}
              <div className="mt-4" style={{ borderTop: "1px solid var(--border)", paddingTop: "0.9rem" }}>
                <div className="mb-2 flex items-center justify-between">
                  <span className="text-xs font-semibold" style={{ color: "var(--ink-secondary)" }}>
                    {t("teams.invites")}
                  </span>
                  <button
                    type="button"
                    data-testid="invite-create"
                    onClick={() => void createInvite()}
                    className="ovo-btn-primary text-xs"
                    style={{ padding: "0.2rem 0.6rem" }}
                  >
                    {t("teams.generateInvite")}
                  </button>
                </div>
                {invites.map((invite) => (
                  <div key={invite.id} className="mb-1 flex flex-wrap items-center gap-2 text-xs">
                    <code className="font-mono" data-testid={`invite-code-${invite.id}`}>
                      {invite.code}
                    </code>
                    <span style={{ color: "var(--ink-muted)" }}>
                      {invite.role} · {invite.uses_count}
                      {invite.max_uses ? `/${invite.max_uses}` : ""} uses
                    </span>
                    <button
                      type="button"
                      onClick={async () => {
                        await api.revokeInvite(activeTeam.id, invite.id);
                        await refreshAll();
                      }}
                      className="ml-auto ovo-btn-ghost ovo-btn-danger text-xs"
                      style={{ padding: "0.1rem 0.45rem" }}
                    >
                      {t("common.delete")}
                    </button>
                  </div>
                ))}
              </div>
            </section>

            {/* -- Models ----------------------------------------------------------- */}
            <section
              id="settings-section-models"
              data-testid="settings-section-models"
              className="ovo-panel mb-4 p-4"
            >
              <SectionTitle>{t("settings.models")}</SectionTitle>
              <p className="ovo-hint" style={{ marginTop: 0, marginBottom: "0.6rem" }}>
                {t("settings.modelHint")}
              </p>
              {resolve && (
                <div className="mb-3 text-xs" style={{ color: "var(--ink-secondary)" }}>
                  {t("settings.currentResolve")}:{" "}
                  <span className="font-mono" data-testid="model-resolve" style={{ color: "var(--accent-ink)" }}>
                    {resolve.provider}/{resolve.model_name} ({resolve.source})
                  </span>
                </div>
              )}

              {/* Provider presets */}
              <div className="mb-1 text-xs font-semibold" style={{ color: "var(--ink-secondary)" }}>
                {t("settings.presets")}
              </div>
              <div className="mb-3 flex flex-wrap gap-1.5">
                {PROVIDER_PRESETS.map((preset) => (
                  <button
                    key={preset.id}
                    type="button"
                    data-testid={`preset-${preset.id}`}
                    aria-pressed={provider === preset.id}
                    onClick={() => applyPreset(preset.id)}
                    className="ovo-btn text-xs"
                    style={
                      provider === preset.id
                        ? { borderColor: "var(--accent)", color: "var(--accent-ink)", backgroundColor: "var(--accent-soft)" }
                        : undefined
                    }
                  >
                    {preset.id === "custom" ? t("settings.presetCustom") : preset.id}
                  </button>
                ))}
              </div>

              <div className="grid gap-2.5 sm:grid-cols-2">
                <div>
                  <label htmlFor="model-provider" className="ovo-label">
                    {t("settings.provider")}
                  </label>
                  <input
                    id="model-provider"
                    data-testid="model-provider"
                    value={provider}
                    onChange={(event) => setProvider(event.target.value)}
                    className="ovo-input"
                  />
                </div>
                <div>
                  <label htmlFor="model-name" className="ovo-label">
                    {t("settings.modelName")}
                  </label>
                  {catalogProviderForForm && catalogProviderForForm.models.length > 0 ? (
                    <select
                      id="model-name"
                      data-testid="model-name"
                      value={modelName}
                      onChange={(event) => setModelName(event.target.value)}
                      className="ovo-input"
                    >
                      {!modelName && <option value="" />}
                      {catalogProviderForForm.models.map((model) => (
                        <option key={model.id} value={model.id}>
                          {model.name}
                        </option>
                      ))}
                    </select>
                  ) : (
                    <input
                      id="model-name"
                      data-testid="model-name"
                      value={modelName}
                      onChange={(event) => setModelName(event.target.value)}
                      className="ovo-input"
                    />
                  )}
                </div>
                <div>
                  <label htmlFor="model-api-key" className="ovo-label">
                    {t("settings.apiKey")}
                  </label>
                  <input
                    id="model-api-key"
                    data-testid="model-api-key"
                    type="password"
                    value={apiKey}
                    onChange={(event) => setApiKey(event.target.value)}
                    autoComplete="off"
                    className="ovo-input"
                  />
                </div>
                <div>
                  <label htmlFor="model-base-url" className="ovo-label">
                    {t("settings.baseUrl")}
                  </label>
                  <input
                    id="model-base-url"
                    data-testid="model-base-url"
                    value={baseUrl}
                    onChange={(event) => setBaseUrl(event.target.value)}
                    className="ovo-input"
                  />
                </div>
              </div>

              <div className="mt-2.5 flex flex-wrap gap-2">
                <button
                  type="button"
                  data-testid="model-save-personal"
                  onClick={() => void saveModelConfig("personal")}
                  className="ovo-btn-primary text-xs"
                >
                  {t("settings.save")} → {t("settings.personalByok")}
                </button>
                <button
                  type="button"
                  data-testid="model-save-team"
                  onClick={() => void saveModelConfig("team")}
                  className="ovo-btn text-xs"
                >
                  {t("settings.save")} → {t("settings.teamModel")}
                </button>
                <button
                  type="button"
                  data-testid="model-test-connection"
                  disabled={testing}
                  onClick={() => void testConnection()}
                  className="ovo-btn text-xs"
                >
                  {testing ? t("settings.testing") : t("settings.testConnection")}
                </button>
              </div>
              {testResult && (
                <div
                  data-testid="model-test-result"
                  className="ovo-panel mt-2 px-2.5 py-1.5 text-xs"
                  style={{ borderLeft: "3px solid var(--ok)", color: "var(--ink-secondary)" }}
                >
                  {t("settings.testOk")}: {testResult.provider}/{testResult.model_name}
                  {testResult.latency_ms !== null && ` · ${testResult.latency_ms}ms`}
                  {testResult.reply_preview && (
                    <span className="ml-1" style={{ color: "var(--ink-muted)" }}>
                      — {testResult.reply_preview}
                    </span>
                  )}
                </div>
              )}
              {testError && (
                <div
                  data-testid="model-test-error"
                  className="ovo-panel mt-2 px-2.5 py-1.5 text-xs"
                  style={{ borderLeft: "3px solid var(--danger)", color: "var(--ink-secondary)" }}
                >
                  {t("settings.testFailed")}: {testError}
                </div>
              )}

              {/* Existing three-tier configs */}
              <div className="mt-4 grid gap-4 md:grid-cols-2">
                <div>
                  <div className="mb-1 text-xs font-semibold" style={{ color: "var(--ink-secondary)" }}>
                    {t("settings.personalByok")}
                  </div>
                  {personalConfigs.map((config) => (
                    <div key={config.id} className="mb-1 flex flex-wrap items-center gap-2 text-xs">
                      <span className="font-mono" style={{ color: "var(--ink-primary)" }}>
                        {config.provider}/{config.model_name}
                      </span>
                      <span style={{ color: "var(--ink-muted)" }}>{config.api_key_masked}</span>
                      {config.is_default && (
                        <span className="ovo-badge ovo-badge-accent">default</span>
                      )}
                      <button
                        type="button"
                        onClick={async () => {
                          await api.deletePersonalModelConfig(config.id);
                          await refreshAll();
                        }}
                        className="ml-auto ovo-btn-ghost ovo-btn-danger text-xs"
                        style={{ padding: "0.1rem 0.4rem" }}
                      >
                        {t("common.delete")}
                      </button>
                    </div>
                  ))}
                </div>
                <div>
                  <div className="mb-1 text-xs font-semibold" style={{ color: "var(--ink-secondary)" }}>
                    {t("settings.teamModel")}
                  </div>
                  {teamConfigs.map((config) => (
                    <div key={config.id} className="mb-1 flex flex-wrap items-center gap-2 text-xs">
                      <span className="font-mono" style={{ color: "var(--ink-primary)" }}>
                        {config.provider}/{config.model_name}
                      </span>
                      <span style={{ color: "var(--ink-muted)" }}>{config.api_key_masked}</span>
                      {config.is_default && (
                        <span className="ovo-badge ovo-badge-accent">default</span>
                      )}
                    </div>
                  ))}
                  {trial && (
                    <div className="mt-2 text-xs" style={{ color: "var(--ink-muted)" }}>
                      {t("settings.trialPool")}:{" "}
                      {trial.enabled ? `${trial.provider}/${trial.model_name}` : "disabled"}
                      {" · "}
                      {trial.max_rounds_per_user_per_day} rounds/day ·{" "}
                      {trial.max_cost_usd_per_user_per_day} USD/day
                    </div>
                  )}
                </div>
              </div>

              {/* My / Org provider connections (Step 4 model_connections) */}
              <div className="mt-4 grid gap-4 md:grid-cols-2">
                <ConnectionList
                  title={t("settings.myProviders")}
                  connections={myConnections}
                  scope="user"
                  teamId={activeTeam.id}
                  onChanged={refreshConnections}
                />
                <ConnectionList
                  title={t("settings.orgProviders")}
                  connections={orgConnections}
                  scope="org"
                  teamId={activeTeam.id}
                  onChanged={refreshConnections}
                />
              </div>
            </section>

            {/* -- IM Channels -------------------------------------------------------- */}
            <section
              id="settings-section-channels"
              data-testid="settings-section-channels"
              className="ovo-panel mb-4 p-4"
            >
              <SectionTitle>{t("channels.title")}</SectionTitle>
              <ChannelManager
                teamId={activeTeam.id}
                channels={channels}
                onChanged={refreshAll}
              />
            </section>

            {/* -- PAT tokens ---------------------------------------------------------- */}
            <section
              id="settings-section-tokens"
              data-testid="settings-section-tokens"
              className="ovo-panel p-4"
            >
              <SectionTitle>{t("tokens.pat")}</SectionTitle>
              <p className="ovo-hint" style={{ marginTop: 0, marginBottom: "0.6rem" }}>
                {t("tokens.hint")}
              </p>
              <div className="mb-2 flex items-center justify-end">
                <button
                  type="button"
                  data-testid="token-create"
                  onClick={() => void createToken()}
                  className="ovo-btn-primary text-xs"
                  style={{ padding: "0.2rem 0.6rem" }}
                >
                  {t("tokens.new")}
                </button>
              </div>
              {createdToken && (
                <div
                  data-testid="token-created-banner"
                  className="ovo-panel mb-3 p-2.5 text-xs"
                  style={{ borderLeft: "3px solid var(--warn)" }}
                >
                  <div style={{ color: "var(--ink-secondary)" }}>
                    {t("tokens.plaintextOnce")}
                  </div>
                  <div className="mt-1 flex items-center gap-2">
                    <code
                      className="min-w-0 flex-1 break-all font-mono"
                      data-testid="token-plaintext"
                      style={{ color: "var(--ink-primary)" }}
                    >
                      {createdToken}
                    </code>
                    <button
                      type="button"
                      data-testid="token-copy"
                      onClick={() => void copyCreatedToken()}
                      className="ovo-btn-primary text-xs"
                      style={{ padding: "0.15rem 0.5rem" }}
                    >
                      {tokenCopied ? <IconCheck size={12} /> : <IconCopy size={12} />}
                      {tokenCopied ? t("tokens.copied") : t("tokens.copy")}
                    </button>
                    <button
                      type="button"
                      data-testid="token-dismiss"
                      aria-label={t("common.close")}
                      onClick={() => setCreatedToken(null)}
                      className="ovo-btn-ghost text-xs"
                      style={{ padding: "0.15rem 0.4rem" }}
                    >
                      ✕
                    </button>
                  </div>
                </div>
              )}
              {tokens.map((token) => (
                <div key={token.id} className="mb-1 flex flex-wrap items-center gap-2 text-xs">
                  <span style={{ color: "var(--ink-primary)" }}>{token.name}</span>
                  <span style={{ color: "var(--ink-muted)" }}>
                    {new Date(token.created_at).toLocaleDateString()}
                  </span>
                  <button
                    type="button"
                    onClick={async () => {
                      await api.deleteToken(token.id);
                      await refreshAll();
                    }}
                    className="ml-auto ovo-btn-ghost ovo-btn-danger text-xs"
                    style={{ padding: "0.1rem 0.45rem" }}
                  >
                    {t("common.delete")}
                  </button>
                </div>
              ))}
            </section>
          </>
        )}
      </div>
    </div>
  );
}

function SectionTitle({ children }: { children: React.ReactNode }) {
  return (
    <div className="mb-3 text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
      {children}
    </div>
  );
}

// -- account deletion (native <dialog>, zero-orphan flow) --------------------------

function AccountDeletionFlow({ onDone }: { onDone: () => void }) {
  const { t } = useI18n();
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const [open, setOpen] = useState(false);
  const [resources, setResources] = useState<OwnedResources | null>(null);
  const [password, setPassword] = useState("");
  const [dispositions, setDispositions] = useState<Record<string, ResourceDisposition>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (open && !dialog.open) dialog.showModal();
    if (!open && dialog.open) dialog.close();
  }, [open]);

  const loadResources = async () => {
    setError(null);
    try {
      const list = await api.listOwnedResources();
      setResources(list);
      const next: Record<string, ResourceDisposition> = {};
      for (const device of list.devices ?? []) {
        next[device.id] = { id: device.id, action: "delete" };
      }
      for (const workspace of list.workspaces ?? []) {
        next[workspace.id] = { id: workspace.id, action: "delete" };
      }
      setDispositions(next);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setResources({ devices: [], workspaces: [] });
    }
  };

  const openDialog = () => {
    setOpen(true);
    void loadResources();
  };

  const setDisposition = (id: string, patch: Partial<ResourceDisposition>) => {
    setDispositions((current) => ({
      ...current,
      [id]: { ...(current[id] ?? { id, action: "delete" }), ...patch },
    }));
  };

  const confirm = async () => {
    setBusy(true);
    setError(null);
    try {
      const deviceIds = new Set((resources?.devices ?? []).map((item) => item.id));
      const device_dispositions = Object.values(dispositions).filter((item) =>
        deviceIds.has(item.id),
      );
      const workspace_dispositions = Object.values(dispositions).filter((item) =>
        !deviceIds.has(item.id),
      );
      await api.deleteMyAccount({
        password,
        device_dispositions,
        workspace_dispositions,
      });
      setOpen(false);
      onDone();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const hasResources =
    resources !== null &&
    ((resources.devices ?? []).length > 0 || (resources.workspaces ?? []).length > 0);

  return (
    <>
      <button
        type="button"
        data-testid="account-delete-open"
        onClick={openDialog}
        className="ovo-btn ovo-btn-danger text-xs"
      >
        {t("settings.deleteAccount")}
      </button>
      <dialog
        ref={dialogRef}
        data-testid="account-delete-dialog"
        onClose={() => setOpen(false)}
      >
        <div className="p-5">
          <div className="text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
            {t("settings.deleteDialogTitle")}
          </div>
          <p className="mt-1 text-xs" style={{ color: "var(--ink-secondary)" }}>
            {t("settings.deleteDialogBody")}
          </p>

          {resources === null ? (
            <div className="mt-3 text-xs" style={{ color: "var(--ink-muted)" }}>
              {t("common.loading")}
            </div>
          ) : !hasResources ? (
            <p className="mt-3 text-xs" style={{ color: "var(--ink-muted)" }} data-testid="account-no-resources">
              {t("settings.noResources")}
            </p>
          ) : (
            <div className="mt-3 space-y-2">
              {(resources.devices ?? []).map((device) => (
                <div key={device.id} className="ovo-inset p-2.5" data-testid={`owned-resource-${device.id}`}>
                  <div className="text-xs font-medium" style={{ color: "var(--ink-primary)" }}>
                    {device.name} <span className="ovo-badge ml-1">{device.platform}</span>
                  </div>
                  <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                    <select
                      aria-label={`${device.name} disposition`}
                      data-testid={`disposition-${device.id}`}
                      value={dispositions[device.id]?.action ?? "delete"}
                      onChange={(event) =>
                        setDisposition(device.id, {
                          action: event.target.value === "transfer" ? "transfer" : "delete",
                        })
                      }
                      className="ovo-input text-xs"
                      style={{ width: "auto", padding: "0.15rem 0.4rem" }}
                    >
                      <option value="delete">{t("common.delete")}</option>
                      <option value="transfer">transfer</option>
                    </select>
                    {(dispositions[device.id]?.action ?? "delete") === "transfer" && (
                      <input
                        aria-label={`${device.name} transfer target`}
                        data-testid={`disposition-target-${device.id}`}
                        value={dispositions[device.id]?.target_user_id ?? ""}
                        onChange={(event) =>
                          setDisposition(device.id, { target_user_id: event.target.value })
                        }
                        placeholder="user id"
                        className="ovo-input text-xs"
                        style={{ width: "auto", padding: "0.15rem 0.4rem" }}
                      />
                    )}
                  </div>
                </div>
              ))}
              {(resources.workspaces ?? []).map((workspace) => (
                <div key={workspace.id} className="ovo-inset p-2.5" data-testid={`owned-resource-${workspace.id}`}>
                  <div className="text-xs font-medium" style={{ color: "var(--ink-primary)" }}>
                    {workspace.name}
                  </div>
                  <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                    <select
                      aria-label={`${workspace.name} disposition`}
                      data-testid={`disposition-${workspace.id}`}
                      value={dispositions[workspace.id]?.action ?? "delete"}
                      onChange={(event) =>
                        setDisposition(workspace.id, {
                          action: event.target.value === "transfer" ? "transfer" : "delete",
                        })
                      }
                      className="ovo-input text-xs"
                      style={{ width: "auto", padding: "0.15rem 0.4rem" }}
                    >
                      <option value="delete">{t("common.delete")}</option>
                      <option value="transfer">transfer</option>
                    </select>
                    {(dispositions[workspace.id]?.action ?? "delete") === "transfer" && (
                      <input
                        aria-label={`${workspace.name} transfer target`}
                        data-testid={`disposition-target-${workspace.id}`}
                        value={dispositions[workspace.id]?.target_user_id ?? ""}
                        onChange={(event) =>
                          setDisposition(workspace.id, { target_user_id: event.target.value })
                        }
                        placeholder="user id"
                        className="ovo-input text-xs"
                        style={{ width: "auto", padding: "0.15rem 0.4rem" }}
                      />
                    )}
                  </div>
                </div>
              ))}
            </div>
          )}

          <div className="mt-3">
            <label htmlFor="account-delete-password" className="ovo-label">
              {t("settings.deletePassword")}
            </label>
            <input
              id="account-delete-password"
              data-testid="account-delete-password"
              type="password"
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              autoComplete="current-password"
              className="ovo-input"
            />
          </div>

          {error && (
            <div className="mt-2 text-xs" style={{ color: "var(--danger)" }}>
              {error}
            </div>
          )}

          <div className="mt-4 flex justify-end gap-2">
            <button
              type="button"
              data-testid="account-delete-cancel"
              onClick={() => setOpen(false)}
              className="ovo-btn text-xs"
            >
              {t("common.cancel")}
            </button>
            <button
              type="button"
              data-testid="account-delete-confirm"
              disabled={busy}
              onClick={() => void confirm()}
              className="ovo-btn-primary text-xs"
            >
              {t("settings.deleteConfirm")}
            </button>
          </div>
        </div>
      </dialog>
    </>
  );
}

// -- model connections (My / Org providers) -----------------------------------------

function ConnectionList({
  title,
  connections,
  scope,
  teamId,
  onChanged,
}: {
  title: string;
  connections: ModelConnection[];
  scope: "user" | "org";
  teamId: string;
  onChanged: () => Promise<void>;
}) {
  const { t } = useI18n();
  const remove = async (connectionId: string) => {
    if (scope === "user") {
      await api.deleteMyModelConnection(connectionId);
    } else {
      await api.deleteOrgModelConnection(teamId, connectionId);
    }
    await onChanged();
  };

  return (
    <div>
      <div className="mb-1 text-xs font-semibold" style={{ color: "var(--ink-secondary)" }}>
        {title}
      </div>
      {connections.length === 0 && (
        <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
          {t("settings.noConnections")}
        </div>
      )}
      {connections.map((connection) => (
        <div
          key={connection.id}
          data-testid={`${scope}-connection-${connection.id}`}
          className="mb-1 flex flex-wrap items-center gap-2 text-xs"
        >
          <span className="font-medium" style={{ color: "var(--ink-primary)" }}>
            {connection.name}
          </span>
          <span style={{ color: "var(--ink-muted)" }}>
            {connection.provider}
            {connection.default_model ? `/${connection.default_model}` : ""}
          </span>
          {connection.is_default && (
            <span className="ovo-badge ovo-badge-accent">default</span>
          )}
          {!connection.enabled && (
            <span className="ovo-badge">{t("channels.disabled")}</span>
          )}
          <button
            type="button"
            data-testid={`${scope}-connection-delete-${connection.id}`}
            onClick={() => void remove(connection.id)}
            className="ml-auto ovo-btn-ghost ovo-btn-danger text-xs"
            style={{ padding: "0.1rem 0.4rem" }}
          >
            {t("common.delete")}
          </button>
        </div>
      ))}
    </div>
  );
}

// -- IM channels manager -------------------------------------------------------------

function ChannelManager({
  teamId,
  channels,
  onChanged,
}: {
  teamId: string;
  channels: ChannelConnection[];
  onChanged: () => Promise<void>;
}) {
  const { t } = useI18n();
  const origin = typeof window !== "undefined" ? window.location.origin : "";

  // creation form state
  const [kind, setKind] = useState<ChannelKind>("discord");
  const [name, setName] = useState("");
  const [groupPolicy, setGroupPolicy] = useState("mention");
  const [credentials, setCredentials] = useState<Record<string, string>>({});
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState<string | null>(null);
  const [inviteLink, setInviteLink] = useState<string | null>(null);

  const setCredential = (key: string, value: string) =>
    setCredentials((current) => ({ ...current, [key]: value }));

  const buildInviteLink = () => {
    const appId = (credentials["application_id"] ?? "").trim();
    if (!appId) return;
    setInviteLink(
      `https://discord.com/oauth2/authorize?client_id=${encodeURIComponent(appId)}&scope=bot%20applications.commands&permissions=2770`,
    );
  };

  const create = async () => {
    if (!name.trim()) return;
    setCreating(true);
    setCreateError(null);
    try {
      const cleanCredentials: Record<string, string> = {};
      for (const [key, value] of Object.entries(credentials)) {
        if (value.trim()) cleanCredentials[key] = value.trim();
      }
      await api.createChannel(teamId, {
        kind,
        name: name.trim(),
        group_policy: groupPolicy,
        credentials: cleanCredentials,
      });
      setName("");
      setCredentials({});
      setInviteLink(null);
      await onChanged();
    } catch (err) {
      setCreateError(err instanceof Error ? err.message : String(err));
    } finally {
      setCreating(false);
    }
  };

  const credentialField = (
    testid: string,
    labelKey: string,
    credentialKey: string,
    hintKey?: string,
    type = "text",
  ) => (
    <div>
      <label htmlFor={`field-${testid}`} className="ovo-label">
        {t(labelKey)}
      </label>
      <input
        id={`field-${testid}`}
        data-testid={testid}
        type={type}
        value={credentials[credentialKey] ?? ""}
        onChange={(event) => setCredential(credentialKey, event.target.value)}
        autoComplete="off"
        aria-describedby={hintKey ? `hint-${testid}` : undefined}
        className="ovo-input"
      />
      {hintKey && (
        <p id={`hint-${testid}`} className="ovo-hint">
          {t(hintKey)}
        </p>
      )}
    </div>
  );

  return (
    <>
      {channels.length === 0 && (
        <div className="mb-3 text-xs" style={{ color: "var(--ink-muted)" }} data-testid="channels-empty">
          {t("channels.noChannels")}
        </div>
      )}

      {/* existing connections */}
      <div className="space-y-2" data-testid="channels-list">
        {channels.map((channel) => (
          <ChannelRow key={channel.id} channel={channel} teamId={teamId} onChanged={onChanged} />
        ))}
      </div>

      {/* visual configuration form */}
      <div
        className="ovo-inset mt-4 p-3.5"
        data-testid="channels-create-form"
      >
        <div className="mb-2 text-xs font-semibold" style={{ color: "var(--ink-primary)" }}>
          {t("channels.create")}
        </div>
        <div className="grid gap-2.5 sm:grid-cols-2">
          <div>
            <label htmlFor="channels-kind-select" className="ovo-label">
              {t("channels.kind")}
            </label>
            <select
              id="channels-kind-select"
              data-testid="channels-kind-select"
              value={kind}
              onChange={(event) => {
                setKind(event.target.value as ChannelKind);
                setCredentials({});
                setInviteLink(null);
              }}
              className="ovo-input"
            >
              {CHANNEL_KINDS.map((value) => (
                <option key={value} value={value}>
                  {value}
                </option>
              ))}
            </select>
          </div>
          <div>
            <label htmlFor="channels-name" className="ovo-label">
              {t("channels.name")}
            </label>
            <input
              id="channels-name"
              data-testid="channels-name"
              value={name}
              onChange={(event) => setName(event.target.value)}
              aria-describedby="channels-name-hint"
              className="ovo-input"
            />
            <p id="channels-name-hint" className="ovo-hint">
              {t("channels.nameHint")}
            </p>
          </div>
          <div>
            <label htmlFor="channels-group-policy" className="ovo-label">
              {t("channels.groupPolicy")}
            </label>
            <select
              id="channels-group-policy"
              data-testid="channels-group-policy"
              value={groupPolicy}
              onChange={(event) => setGroupPolicy(event.target.value)}
              className="ovo-input"
            >
              <option value="mention">{t("channels.policy.mention")}</option>
              <option value="all">{t("channels.policy.all")}</option>
              <option value="ai_decides">{t("channels.policy.aiDecides")}</option>
            </select>
          </div>
          {kind === "discord" && (
            <>
              {credentialField("channels-discord-bot-token", "channels.discord.botToken", "bot_token", "channels.discord.hint", "password")}
              {credentialField("channels-discord-app-id", "channels.discord.appId", "application_id")}
              {credentialField("channels-discord-public-key", "channels.discord.publicKey", "public_key")}
            </>
          )}
          {kind === "telegram" && (
            <>
              {credentialField("channels-telegram-bot-token", "channels.telegram.botToken", "bot_token", "channels.telegram.hint", "password")}
              {credentialField("channels-telegram-secret-token", "channels.telegram.secretToken", "secret_token", undefined, "password")}
            </>
          )}
          {kind === "slack" && (
            <>
              {credentialField("channels-slack-bot-token", "channels.slack.botToken", "bot_token", "channels.slack.hint", "password")}
              {credentialField("channels-slack-signing-secret", "channels.slack.signingSecret", "signing_secret", undefined, "password")}
            </>
          )}
          {kind === "wecom" && (
            <>
              {credentialField("channels-wecom-corp-id", "channels.wecom.corpId", "corp_id", "channels.wecom.hint")}
              {credentialField("channels-wecom-agent-id", "channels.wecom.agentId", "agent_id")}
              {credentialField("channels-wecom-secret", "channels.wecom.secret", "secret", undefined, "password")}
              {credentialField("channels-wecom-token", "channels.wecom.token", "callback_token", undefined, "password")}
              {credentialField("channels-wecom-aes-key", "channels.wecom.encodingAesKey", "encoding_aeskey", undefined, "password")}
            </>
          )}
          {kind === "wechat" && (
            <>
              {credentialField("channels-wechat-token", "channels.wechat.token", "callback_token", "channels.wechat.hint", "password")}
              {credentialField("channels-wechat-secret", "channels.wechat.secret", "secret", undefined, "password")}
              {credentialField("channels-wechat-gateway-url", "channels.wechat.gateway", "gateway_url")}
            </>
          )}
        </div>

        {/* callback URL + platform-specific guidance */}
        <div className="mt-3 flex flex-wrap items-center gap-2 text-xs">
          <span style={{ color: "var(--ink-muted)" }}>{t("channels.webhookUrl")}:</span>
          <code
            className="break-all rounded-md px-1.5 py-0.5"
            style={{ backgroundColor: "var(--bg-subtle)", border: "1px solid var(--border)", color: "var(--ink-secondary)" }}
            data-testid="channels-webhook-url"
          >
            {origin}/api/v2/channels/in/&lt;connection-id&gt;/webhook
          </code>
          <button
            type="button"
            data-testid="channels-webhook-url-copy"
            onClick={() => {
              const url = `${origin}/api/v2/channels/in/<connection-id>/webhook`;
              void navigator.clipboard?.writeText(url).catch(() => undefined);
            }}
            className="ovo-btn text-xs"
            style={{ padding: "0.1rem 0.45rem" }}
          >
            {t("automations.copyUrl")}
          </button>
        </div>
        <p className="ovo-hint">{t("channels.dmGuidance")}</p>

        {kind === "discord" && (
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <button
              type="button"
              data-testid="channels-build-invite"
              onClick={buildInviteLink}
              className="ovo-btn text-xs"
            >
              {t("channels.buildInvite")}
            </button>
            {inviteLink && (
              <code
                className="min-w-0 flex-1 break-all rounded-md px-1.5 py-0.5"
                style={{ backgroundColor: "var(--bg-subtle)", border: "1px solid var(--border)", color: "var(--accent-ink)" }}
                data-testid="channels-invite-link"
              >
                {inviteLink}
              </code>
            )}
          </div>
        )}

        {createError && (
          <div className="mt-2 text-xs" style={{ color: "var(--danger)" }}>
            {createError}
          </div>
        )}

        <button
          type="button"
          data-testid="channels-create"
          disabled={creating || !name.trim()}
          onClick={() => void create()}
          className="ovo-btn-primary mt-3 text-xs"
        >
          {t("channels.create")}
        </button>
      </div>
    </>
  );
}

function ChannelRow({
  channel,
  teamId,
  onChanged,
}: {
  channel: ChannelConnection;
  teamId: string;
  onChanged: () => Promise<void>;
}) {
  const { t } = useI18n();
  const [chatId, setChatId] = useState("");
  const [messageText, setMessageText] = useState("");
  const [sendState, setSendState] = useState<"idle" | "busy" | "sent" | "failed">("idle");
  const [identities, setIdentities] = useState<ChannelIdentity[] | null>(null);
  const [identitiesOpen, setIdentitiesOpen] = useState(false);

  const toggleEnabled = async () => {
    await api.updateChannel(teamId, channel.id, { enabled: !channel.enabled });
    await onChanged();
  };

  const changePolicy = async (policy: string) => {
    await api.updateChannel(teamId, channel.id, { group_policy: policy });
    await onChanged();
  };

  const testSend = async () => {
    if (!chatId.trim() || !messageText.trim()) return;
    setSendState("busy");
    try {
      await api.sendChannelOutbound(teamId, channel.id, chatId.trim(), messageText.trim());
      setSendState("sent");
      setMessageText("");
    } catch {
      setSendState("failed");
    }
  };

  const remove = async () => {
    await api.deleteChannel(teamId, channel.id);
    await onChanged();
  };

  const loadIdentities = async () => {
    const next = !identitiesOpen;
    setIdentitiesOpen(next);
    if (next && identities === null) {
      try {
        const list = await api.listChannelIdentities(teamId, channel.id);
        setIdentities(Array.isArray(list) ? list : []);
      } catch {
        setIdentities([]);
      }
    }
  };

  return (
    <div
      data-testid={`channel-${channel.id}`}
      className="ovo-inset p-3"
    >
      <div className="flex flex-wrap items-center gap-2 text-xs">
        <span className="ovo-badge ovo-badge-accent">{channel.kind}</span>
        <span className="font-medium" style={{ color: "var(--ink-primary)" }}>
          {channel.name}
        </span>
        <span
          className="ovo-badge"
          data-testid={`channel-status-${channel.id}`}
          style={
            channel.enabled
              ? { backgroundColor: "var(--ok-soft)", color: "var(--ok)" }
              : { backgroundColor: "var(--warn-soft)", color: "var(--warn)" }
          }
        >
          {channel.enabled ? t("channels.enable") : t("channels.disabled")}
        </span>
        {!channel.credentials_set && (
          <span className="ovo-badge" style={{ backgroundColor: "var(--danger-soft)", color: "var(--danger)" }}>
            {t("channels.credentialsMissing")}
          </span>
        )}
        <span style={{ color: "var(--ink-muted)" }}>
          {channel.last_inbound_at
            ? `${t("channels.lastInbound")}: ${new Date(channel.last_inbound_at).toLocaleString()}`
            : t("channels.noInbound")}
        </span>

        <label className="ml-auto flex items-center gap-1.5" style={{ color: "var(--ink-secondary)" }}>
          <input
            type="checkbox"
            data-testid={`channel-enabled-${channel.id}`}
            checked={channel.enabled}
            onChange={() => void toggleEnabled()}
          />
          {t("automations.enabled")}
        </label>
        <select
          aria-label={`${channel.name} ${t("channels.groupPolicy")}`}
          data-testid={`channel-policy-${channel.id}`}
          value={channel.group_policy}
          onChange={(event) => void changePolicy(event.target.value)}
          className="ovo-input text-xs"
          style={{ width: "auto", padding: "0.15rem 0.4rem" }}
        >
          <option value="mention">{t("channels.policy.mention")}</option>
          <option value="all">{t("channels.policy.all")}</option>
          <option value="ai_decides">{t("channels.policy.aiDecides")}</option>
        </select>
        <button
          type="button"
          data-testid={`channel-delete-${channel.id}`}
          onClick={() => void remove()}
          className="ovo-btn-ghost ovo-btn-danger text-xs"
          style={{ padding: "0.15rem 0.5rem" }}
        >
          {t("common.delete")}
        </button>
      </div>

      <div
        className="mt-1.5 flex flex-wrap items-center gap-1.5 text-xs"
        style={{ color: "var(--ink-muted)" }}
      >
        <span>{t("channels.webhookUrl")}:</span>
        <code
          className="min-w-0 break-all rounded-md px-1.5 py-0.5"
          style={{
            backgroundColor: "var(--bg-surface)",
            border: "1px solid var(--border)",
            color: "var(--ink-secondary)",
          }}
          data-testid={`channel-webhook-url-${channel.id}`}
        >
          {`${typeof window !== "undefined" ? window.location.origin : ""}/api/v2/channels/in/${channel.id}/webhook`}
        </code>
        <button
          type="button"
          data-testid={`channel-webhook-url-copy-${channel.id}`}
          onClick={() => {
            const url = `${window.location.origin}/api/v2/channels/in/${channel.id}/webhook`;
            void navigator.clipboard?.writeText(url).catch(() => undefined);
          }}
          className="ovo-btn text-xs"
          style={{ padding: "0.1rem 0.45rem" }}
        >
          {t("automations.copyUrl")}
        </button>
      </div>

      <div className="mt-2 flex flex-wrap items-center gap-2">
        <button
          type="button"
          data-testid={`channel-test-send-toggle-${channel.id}`}
          onClick={() => setSendState("idle")}
          className="ovo-btn text-xs"
          style={{ padding: "0.15rem 0.55rem" }}
        >
          {t("channels.testSend")}
        </button>
        {identitiesOpen === false && sendState === "idle" && (
          <button
            type="button"
            data-testid={`channel-identities-${channel.id}`}
            onClick={() => void loadIdentities()}
            className="ovo-btn-ghost text-xs"
            style={{ padding: "0.15rem 0.55rem" }}
          >
            {t("channels.identities")}
          </button>
        )}
      </div>

      {identitiesOpen && identities !== null && (
        <div className="mt-1.5 space-y-1" data-testid={`channel-identity-list-${channel.id}`}>
          {identities.length === 0 ? (
            <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
              {t("channels.noIdentities")}
            </div>
          ) : (
            identities.map((identity) => (
              <div key={identity.id} className="text-xs" style={{ color: "var(--ink-secondary)" }}>
                <span className="font-medium" style={{ color: "var(--ink-primary)" }}>
                  {identity.display_name}
                </span>{" "}
                <span className="font-mono">{identity.external_id}</span>
                {identity.is_group && <span className="ml-1 ovo-badge">group</span>}
              </div>
            ))
          )}
        </div>
      )}

      {sendState !== "idle" && (
        <div className="mt-2 flex flex-wrap items-center gap-1.5">
          <input
            aria-label={t("channels.chatId")}
            data-testid={`channel-chat-id-${channel.id}`}
            value={chatId}
            onChange={(event) => setChatId(event.target.value)}
            placeholder={t("channels.chatId")}
            className="ovo-input text-xs"
            style={{ width: "9rem", padding: "0.2rem 0.5rem" }}
          />
          <input
            aria-label={t("channels.messageText")}
            data-testid={`channel-text-${channel.id}`}
            value={messageText}
            onChange={(event) => setMessageText(event.target.value)}
            placeholder={t("channels.messageText")}
            className="ovo-input text-xs"
            style={{ flex: 1, minWidth: "8rem", padding: "0.2rem 0.5rem" }}
          />
          <button
            type="button"
            data-testid={`channel-send-${channel.id}`}
            disabled={sendState === "busy" || !chatId.trim() || !messageText.trim()}
            onClick={() => void testSend()}
            className="ovo-btn-primary text-xs"
            style={{ padding: "0.2rem 0.6rem" }}
          >
            {t("channels.send")}
          </button>
          {sendState === "sent" && (
            <span data-testid={`channel-send-status-${channel.id}`} style={{ color: "var(--ok)" }}>
              {t("channels.sent")}
            </span>
          )}
          {sendState === "failed" && (
            <span data-testid={`channel-send-status-${channel.id}`} style={{ color: "var(--danger)" }}>
              {t("channels.sendFailed")}
            </span>
          )}
        </div>
      )}
    </div>
  );
}