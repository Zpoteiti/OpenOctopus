/**
 * Settings page: team switcher companion — team settings, the three-tier
 * model configuration (personal BYOK > team unified > trial pool), members,
 * invites, PAT tokens and IM channels.
 *
 * QA P1-1: `resolveModel` 404 (a brand-new team with NO model yet) is caught
 * per-call and rendered as `null` — it never rejects the whole `Promise.all`,
 * so every settings block (model form, invites, members, PATs, channels)
 * renders on a fresh team. The chicken-and-egg deadlock is gone.
 *
 * QA P1-5: a freshly created PAT shows its plaintext EXACTLY ONCE with a
 * one-click copy button; after navigation/reload only metadata remains.
 *
 * QA P2-10: a "Test Connection" button probes the form values through the
 * server's lightweight connectivity endpoint (the key is never echoed back).
 */

import { useCallback, useEffect, useState } from "react";

import { api, ApiError } from "../lib/api";
import { useI18n } from "../lib/i18n";
import type {
  ApiToken,
  ChannelConnection,
  Invite,
  ModelConfig,
  ModelConfigTest,
  ModelResolve,
  Team,
  TeamMember,
  TrialPolicy,
} from "../lib/types";
import { useTeams } from "../state/teams";

export function SettingsPage() {
  const { t } = useI18n();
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
  const [error, setError] = useState<string | null>(null);

  // Model form state (shared by personal + team tiers).
  const [provider, setProvider] = useState("openai");
  const [modelName, setModelName] = useState("gpt-4o");
  const [apiKey, setApiKey] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  // QA P2-10: connectivity probe state.
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<ModelConfigTest | null>(null);
  const [testError, setTestError] = useState<string | null>(null);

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
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [activeTeam]);

  useEffect(() => {
    void refreshAll();
  }, [refreshAll]);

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

  return (
    <div className="h-full overflow-auto p-4" data-testid="settings-page">
      <h2 className="mb-3 text-lg font-semibold text-slate-800 dark:text-slate-100">
        {t("nav.settings")}
      </h2>
      {error && <div className="mb-2 text-sm text-rose-600">{error}</div>}
      {!activeTeam && <div className="text-sm text-slate-400">{t("common.loading")}</div>}

      {activeTeam && team && (
        <div className="space-y-4">
          {/* -- team settings ---------------------------------------------------- */}
          <section className="rounded-xl bg-white p-4 shadow-sm dark:bg-slate-900">
            <div className="mb-2 text-sm font-semibold text-slate-700 dark:text-slate-200">
              {t("teams.settings")} — {team.name}
            </div>
            <div className="flex flex-wrap items-center gap-4 text-sm">
              <label className="flex items-center gap-2 text-slate-600 dark:text-slate-300">
                {t("teams.permissionMode")}
                <select
                  data-testid="team-permission-mode"
                  value={team.permission_mode}
                  onChange={(event) => void updateTeamField("permission_mode", event.target.value)}
                  className="rounded border border-slate-300 p-1.5 text-sm dark:border-slate-600 dark:bg-slate-800"
                >
                  <option value="read_only">read_only</option>
                  <option value="request_review">request_review</option>
                  <option value="turbo">turbo</option>
                </select>
              </label>
              <label className="flex items-center gap-2 text-slate-600 dark:text-slate-300">
                <input
                  type="checkbox"
                  data-testid="team-allow-byok"
                  checked={team.allow_member_byok}
                  onChange={(event) => void updateTeamField("allow_member_byok", event.target.checked)}
                />
                {t("teams.allowByok")}
              </label>
            </div>
          </section>

          {/* -- three-tier model configuration ------------------------------------ */}
          <section className="rounded-xl bg-white p-4 shadow-sm dark:bg-slate-900">
            <div className="mb-2 text-sm font-semibold text-slate-700 dark:text-slate-200">
              {t("settings.models")}
            </div>
            {resolve && (
              <div className="mb-3 text-xs text-slate-500">
                {t("settings.currentResolve")}:{" "}
                <span className="font-mono" data-testid="model-resolve">
                  {resolve.provider}/{resolve.model_name} ({resolve.source})
                </span>
              </div>
            )}
            <div className="grid gap-4 md:grid-cols-2">
              <div>
                <div className="mb-1 text-xs font-semibold text-slate-500">
                  {t("settings.personalByok")}
                </div>
                {personalConfigs.map((config) => (
                  <div key={config.id} className="mb-1 flex flex-wrap items-center gap-2 text-xs">
                    <span className="font-mono">
                      {config.provider}/{config.model_name}
                    </span>
                    <span className="text-slate-400">{config.api_key_masked}</span>
                    {config.is_default && (
                      <span className="rounded bg-brand-100 px-1 text-brand-700">default</span>
                    )}
                    <button
                      type="button"
                      onClick={async () => {
                        await api.deletePersonalModelConfig(config.id);
                        await refreshAll();
                      }}
                      className="ml-auto text-rose-600 hover:underline"
                    >
                      {t("common.delete")}
                    </button>
                  </div>
                ))}
              </div>
              <div>
                <div className="mb-1 text-xs font-semibold text-slate-500">
                  {t("settings.teamModel")}
                </div>
                {teamConfigs.map((config) => (
                  <div key={config.id} className="mb-1 flex flex-wrap items-center gap-2 text-xs">
                    <span className="font-mono">
                      {config.provider}/{config.model_name}
                    </span>
                    <span className="text-slate-400">{config.api_key_masked}</span>
                    {config.is_default && (
                      <span className="rounded bg-brand-100 px-1 text-brand-700">default</span>
                    )}
                  </div>
                ))}
                {trial && (
                  <div className="mt-2 text-xs text-slate-500">
                    {t("settings.trialPool")}: {trial.enabled ? `${trial.provider}/${trial.model_name}` : "disabled"}
                    {" · "}
                    {trial.max_rounds_per_user_per_day} rounds/day ·{" "}
                    {trial.max_cost_usd_per_user_per_day} USD/day
                  </div>
                )}
              </div>
            </div>

            <div className="mt-3 grid gap-2 md:grid-cols-4">
              <input
                data-testid="model-provider"
                value={provider}
                onChange={(event) => setProvider(event.target.value)}
                placeholder={t("settings.provider")}
                className="rounded border border-slate-300 p-2 text-sm dark:border-slate-600 dark:bg-slate-800"
              />
              <input
                data-testid="model-name"
                value={modelName}
                onChange={(event) => setModelName(event.target.value)}
                placeholder={t("settings.modelName")}
                className="rounded border border-slate-300 p-2 text-sm dark:border-slate-600 dark:bg-slate-800"
              />
              <input
                data-testid="model-api-key"
                type="password"
                value={apiKey}
                onChange={(event) => setApiKey(event.target.value)}
                placeholder={t("settings.apiKey")}
                className="rounded border border-slate-300 p-2 text-sm dark:border-slate-600 dark:bg-slate-800"
              />
              <input
                data-testid="model-base-url"
                value={baseUrl}
                onChange={(event) => setBaseUrl(event.target.value)}
                placeholder={t("settings.baseUrl")}
                className="rounded border border-slate-300 p-2 text-sm dark:border-slate-600 dark:bg-slate-800"
              />
            </div>
            <div className="mt-2 flex flex-wrap gap-2">
              <button
                type="button"
                data-testid="model-save-personal"
                onClick={() => void saveModelConfig("personal")}
                className="rounded bg-brand-600 px-3 py-1.5 text-sm text-white"
              >
                {t("settings.save")} → {t("settings.personalByok")}
              </button>
              <button
                type="button"
                data-testid="model-save-team"
                onClick={() => void saveModelConfig("team")}
                className="rounded bg-brand-700 px-3 py-1.5 text-sm text-white"
              >
                {t("settings.save")} → {t("settings.teamModel")}
              </button>
              <button
                type="button"
                data-testid="model-test-connection"
                disabled={testing}
                onClick={() => void testConnection()}
                className="rounded bg-slate-200 px-3 py-1.5 text-sm text-slate-700 disabled:opacity-50 dark:bg-slate-700 dark:text-slate-200"
              >
                {testing ? t("settings.testing") : t("settings.testConnection")}
              </button>
            </div>
            {testResult && (
              <div
                data-testid="model-test-result"
                className="mt-2 rounded border border-emerald-300 bg-emerald-50 px-2 py-1.5 text-xs text-emerald-700 dark:border-emerald-700 dark:bg-emerald-950 dark:text-emerald-200"
              >
                {t("settings.testOk")}: {testResult.provider}/{testResult.model_name}
                {testResult.latency_ms !== null && ` · ${testResult.latency_ms}ms`}
                {testResult.reply_preview && (
                  <span className="ml-1 text-slate-500 dark:text-slate-400">
                    — {testResult.reply_preview}
                  </span>
                )}
              </div>
            )}
            {testError && (
              <div
                data-testid="model-test-error"
                className="mt-2 rounded border border-rose-300 bg-rose-50 px-2 py-1.5 text-xs text-rose-700 dark:border-rose-700 dark:bg-rose-950 dark:text-rose-200"
              >
                {t("settings.testFailed")}: {testError}
              </div>
            )}
          </section>

          {/* -- members ----------------------------------------------------------- */}
          <section className="rounded-xl bg-white p-4 shadow-sm dark:bg-slate-900">
            <div className="mb-2 text-sm font-semibold text-slate-700 dark:text-slate-200">
              {t("teams.members")}
            </div>
            {members.map((member) => (
              <div
                key={member.user_id}
                data-testid={`member-${member.user_id}`}
                className="mb-1 flex flex-wrap items-center gap-2 text-sm"
              >
                <span className="text-slate-700 dark:text-slate-200">{member.display_name}</span>
                <span className="text-xs text-slate-400">{member.email}</span>
                <select
                  value={member.role}
                  onChange={async (event) => {
                    await api.setMemberRole(activeTeam.id, member.user_id, event.target.value);
                    await refreshAll();
                  }}
                  className="rounded border border-slate-300 p-1 text-xs dark:border-slate-600 dark:bg-slate-800"
                >
                  <option value="owner">owner</option>
                  <option value="admin">admin</option>
                  <option value="member">member</option>
                </select>
                <button
                  type="button"
                  onClick={async () => {
                    await api.removeMember(activeTeam.id, member.user_id);
                    await refreshAll();
                  }}
                  className="ml-auto text-xs text-rose-600 hover:underline"
                >
                  {t("common.delete")}
                </button>
              </div>
            ))}
          </section>

          {/* -- invites ------------------------------------------------------------- */}
          <section className="rounded-xl bg-white p-4 shadow-sm dark:bg-slate-900">
            <div className="mb-2 flex items-center justify-between">
              <span className="text-sm font-semibold text-slate-700 dark:text-slate-200">
                {t("teams.invites")}
              </span>
              <button
                type="button"
                data-testid="invite-create"
                onClick={() => void createInvite()}
                className="rounded bg-brand-600 px-2 py-1 text-xs text-white"
              >
                {t("teams.generateInvite")}
              </button>
            </div>
            {invites.map((invite) => (
              <div key={invite.id} className="mb-1 flex flex-wrap items-center gap-2 text-xs">
                <code className="font-mono" data-testid={`invite-code-${invite.id}`}>
                  {invite.code}
                </code>
                <span className="text-slate-400">
                  {invite.role} · {invite.uses_count}
                  {invite.max_uses ? `/${invite.max_uses}` : ""} uses
                </span>
                <button
                  type="button"
                  onClick={async () => {
                    await api.revokeInvite(activeTeam.id, invite.id);
                    await refreshAll();
                  }}
                  className="ml-auto text-rose-600 hover:underline"
                >
                  {t("common.delete")}
                </button>
              </div>
            ))}
          </section>

          {/* -- PAT tokens ------------------------------------------------------------- */}
          <section className="rounded-xl bg-white p-4 shadow-sm dark:bg-slate-900">
            <div className="mb-2 flex items-center justify-between">
              <span className="text-sm font-semibold text-slate-700 dark:text-slate-200">
                {t("tokens.pat")}
              </span>
              <button
                type="button"
                data-testid="token-create"
                onClick={() => void createToken()}
                className="rounded bg-brand-600 px-2 py-1 text-xs text-white"
              >
                {t("tokens.new")}
              </button>
            </div>
            {createdToken && (
              <div
                data-testid="token-created-banner"
                className="mb-3 rounded border border-amber-300 bg-amber-50 p-2 text-xs dark:border-amber-700 dark:bg-amber-950"
              >
                <div className="text-slate-600 dark:text-slate-300">
                  {t("tokens.plaintextOnce")}
                </div>
                <div className="mt-1 flex items-center gap-2">
                  <code
                    className="min-w-0 flex-1 break-all font-mono text-slate-800 dark:text-slate-100"
                    data-testid="token-plaintext"
                  >
                    {createdToken}
                  </code>
                  <button
                    type="button"
                    data-testid="token-copy"
                    onClick={() => void copyCreatedToken()}
                    className="shrink-0 rounded bg-brand-600 px-2 py-1 text-white"
                  >
                    {tokenCopied ? t("tokens.copied") : t("tokens.copy")}
                  </button>
                  <button
                    type="button"
                    data-testid="token-dismiss"
                    aria-label={t("common.close")}
                    onClick={() => setCreatedToken(null)}
                    className="shrink-0 rounded px-1 text-slate-500 hover:bg-amber-100 dark:text-slate-300 dark:hover:bg-amber-900"
                  >
                    ✕
                  </button>
                </div>
              </div>
            )}
            {tokens.map((token) => (
              <div key={token.id} className="mb-1 flex flex-wrap items-center gap-2 text-xs">
                <span className="text-slate-700 dark:text-slate-200">{token.name}</span>
                <span className="text-slate-400">
                  {new Date(token.created_at).toLocaleDateString()}
                </span>
                <button
                  type="button"
                  onClick={async () => {
                    await api.deleteToken(token.id);
                    await refreshAll();
                  }}
                  className="ml-auto text-rose-600 hover:underline"
                >
                  {t("common.delete")}
                </button>
              </div>
            ))}
          </section>

          {/* -- IM channels ---------------------------------------------------------------- */}
          <section className="rounded-xl bg-white p-4 shadow-sm dark:bg-slate-900">
            <div className="mb-2 text-sm font-semibold text-slate-700 dark:text-slate-200">
              {t("channels.title")}
            </div>
            {channels.length === 0 && (
              <div className="text-xs text-slate-400">
                No channels connected — configure Discord / Telegram / Slack / WeCom / WeChat via
                the API.
              </div>
            )}
            {channels.map((channel) => (
              <div key={channel.id} className="mb-1 flex flex-wrap items-center gap-2 text-xs">
                <span className="rounded bg-slate-100 px-1.5 py-0.5 dark:bg-slate-800">
                  {channel.kind}
                </span>
                <span className="text-slate-700 dark:text-slate-200">{channel.name}</span>
                <span className="text-slate-400">{channel.group_policy}</span>
                <span
                  className={
                    channel.enabled ? "text-emerald-600" : "text-slate-400"
                  }
                >
                  {channel.enabled ? "enabled" : "disabled"}
                </span>
              </div>
            ))}
          </section>
        </div>
      )}
    </div>
  );
}