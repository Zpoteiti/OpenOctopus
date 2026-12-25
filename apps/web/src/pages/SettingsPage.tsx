/**
 * Personal Settings page (v2.1) — clean, personal-only.
 *
 * Organization settings moved to the dedicated /organizations page (a
 * helpful link is shown here instead).
 *
 * Sections:
 *  - General & defaults: theme, language, ONE single Default Permission
 *    Mode 3-card radio group (no duplicate <select>) and ONE single
 *    Built-in Web Search (SearXNG) toggle — both persisted through
 *    `api.updateMyPreferences`.
 *  - My Model Providers (BYOK): the shared ModelProviderPanel — catalog
 *    providers ask for an API key only; `custom` OpenAI-compatible
 *    providers progressively disclose label / base URL / model / metadata.
 *  - My Personal Channels: 1-to-1 private channels only (WeChat iLink);
 *    group bots live in Organizations.
 *  - API Tokens (PATs) — plaintext shown exactly once (QA P1-5).
 *  - Account — deletion modal with owned-resource dispositions.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { MemoryRouter, useInRouterContext, useSearchParams } from "react-router-dom";

import { ChannelManager } from "../components/ChannelManager";
import { IconCheck, IconCopy } from "../components/Icons";
import { ModelProviderPanel } from "../components/ModelProviderPanel";
import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import { useTheme } from "../lib/theme";
import type {
  ApiToken,
  ChannelConnection,
  ModelCapability,
  OwnedResources,
  PermissionMode,
  ResourceDisposition,
  Team,
} from "../lib/types";
import { useAuth } from "../state/auth";
import { useTeams } from "../state/teams";

const TIMEZONE_PRESETS = [
  "Asia/Shanghai",
  "Asia/Hong_Kong",
  "Asia/Tokyo",
  "Asia/Singapore",
  "UTC",
  "America/Los_Angeles",
  "America/Chicago",
  "America/New_York",
  "Europe/London",
  "Europe/Berlin",
  "Europe/Paris",
  "Australia/Sydney",
] as const;

function detectBrowserTimezone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  } catch {
    return "";
  }
}

const PERMISSION_MODES = [
  { value: "read_only", titleKey: "settings.perm.readOnly", descKey: "settings.perm.readOnlyDesc" },
  { value: "request_review", titleKey: "settings.perm.requestReview", descKey: "settings.perm.requestReviewDesc" },
  { value: "turbo", titleKey: "settings.perm.turbo", descKey: "settings.perm.turboDesc" },
] as const;

type SettingsSection = "preferences" | "models" | "channels" | "memory" | "tokens" | "account";

const SETTINGS_SECTIONS: readonly SettingsSection[] = [
  "preferences",
  "models",
  "channels",
  "memory",
  "tokens",
  "account",
];

function normalizeSettingsSection(raw: string | null): SettingsSection | null {
  const value = (raw ?? "").trim().toLowerCase();
  if (value === "general") return "preferences";
  return (SETTINGS_SECTIONS as readonly string[]).includes(value)
    ? (value as SettingsSection)
    : null;
}

function currentHashEntry(): string {
  if (typeof window === "undefined") return "/settings";
  const hash = window.location.hash.replace(/^#/, "");
  return hash.startsWith("/") ? hash : "/settings";
}

const MODEL_CATEGORY_VALUES: readonly ModelCapability[] = [
  "chat",
  "voice_realtime",
  "stt",
  "tts",
  "fast_decision",
];

function normalizeModelCategory(raw: string | null | undefined): ModelCapability | null {
  const value = (raw ?? "").trim().toLowerCase();
  return (MODEL_CATEGORY_VALUES as readonly string[]).includes(value)
    ? (value as ModelCapability)
    : null;
}

/** Reads `?modelCategory=...` from the hash query (e.g. `#/settings?modelCategory=stt`). */
function readHashModelCategory(): ModelCapability | null {
  try {
    const hash = typeof window !== "undefined" ? window.location.hash ?? "" : "";
    const queryIndex = hash.indexOf("?");
    if (queryIndex === -1) return null;
    const params = new URLSearchParams(hash.slice(queryIndex + 1));
    return normalizeModelCategory(params.get("modelCategory"));
  } catch {
    return null;
  }
}

export function SettingsPage() {
  const inRouter = useInRouterContext();
  if (!inRouter) {
    return (
      <MemoryRouter initialEntries={[currentHashEntry()]}>
        <SettingsPageInner />
      </MemoryRouter>
    );
  }
  return <SettingsPageInner />;
}

function SettingsPageInner() {
  const { t, locale, setLocale } = useI18n();
  const { theme, setTheme } = useTheme();
  const { user, logout, refreshMe, setSessionToken } = useAuth();
  const { teams } = useTeams();
  const [searchParams] = useSearchParams();
  const requestedSection = normalizeSettingsSection(
    searchParams.get("section") ?? searchParams.get("tab"),
  );
  const initialModelCategory = normalizeModelCategory(
    readHashModelCategory() ?? searchParams.get("modelCategory"),
  );

  const personalTeam: Team | null =
    teams.find((team) => team.is_personal) ?? null;

  const [tokens, setTokens] = useState<ApiToken[]>([]);
  const [channels, setChannels] = useState<ChannelConnection[]>([]);
  const [memorySections, setMemorySections] = useState<Array<{ title: string; preview: string }>>([]);
  const [memoryQuickInput, setMemoryQuickInput] = useState("");
  const [memoryStatus, setMemoryStatus] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  // QA P1-5: PAT plaintext shown exactly once at creation.
  const [createdToken, setCreatedToken] = useState<string | null>(null);
  const [tokenCopied, setTokenCopied] = useState(false);
  const [accountForm, setAccountForm] = useState<"email" | "password" | null>(null);

  const userDefaultMode =
    user?.default_permission_mode === "read_only" ||
    user?.default_permission_mode === "request_review" ||
    user?.default_permission_mode === "turbo"
      ? user.default_permission_mode
      : null;
  // Optimistic local selection: the radio group reflects clicks immediately
  // and syncs with the server default until the user changes it here.
  const [permissionModeChoice, setPermissionModeChoice] = useState<PermissionMode | null>(null);
  const permissionMode: PermissionMode = permissionModeChoice ?? userDefaultMode ?? "request_review";

  // PR #152: optimistic timezone selection synced through PATCH /auth/me.
  const [timezoneChoice, setTimezoneChoice] = useState<string | null>(null);
  const timezone = timezoneChoice ?? user?.timezone ?? "";
  const browserTimezone = detectBrowserTimezone();
  const timezoneOptions = Array.from(
    new Set(
      [...TIMEZONE_PRESETS, user?.timezone ?? "", browserTimezone].filter(
        (zone) => Boolean(zone),
      ),
    ),
  );
  const saveTimezone = async (next: string) => {
    setTimezoneChoice(next);
    setError(null);
    try {
      await api.updateMe({ timezone: next });
      await refreshMe().catch(() => undefined);
    } catch (err) {
      setTimezoneChoice(null);
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const refreshTokens = useCallback(async () => {
    try {
      const list = await api.listTokens();
      setTokens(Array.isArray(list) ? list : []);
    } catch {
      // Non-fatal.
    }
  }, []);

  const refreshChannels = useCallback(async () => {
    if (!personalTeam) return;
    try {
      const list = await api.listChannels(personalTeam.id);
      setChannels(Array.isArray(list) ? list : []);
    } catch {
      // Non-fatal.
    }
  }, [personalTeam]);

  const refreshMemoryPreview = useCallback(async () => {
    if (!personalTeam) return;
    try {
      const doc = await api.getMemoryDocument(personalTeam.id, "MEMORY.md");
      const raw = doc?.content ?? "";
      const sections: Array<{ title: string; preview: string }> = [];
      let currentTitle = "General";
      let currentLines: string[] = [];
      for (const line of raw.split(/\r?\n/)) {
        const heading = line.match(/^#{1,3}\s+(.+)$/);
        if (heading) {
          if (currentLines.length > 0) {
            sections.push({ title: currentTitle, preview: currentLines.join(" ").slice(0, 120) });
          }
          currentTitle = heading[1].trim();
          currentLines = [];
        } else if (line.trim()) {
          currentLines.push(line.replace(/^[-*]\s+/, "").trim());
        }
      }
      if (currentLines.length > 0) {
        sections.push({ title: currentTitle, preview: currentLines.join(" ").slice(0, 120) });
      }
      setMemorySections(sections.slice(0, 8));
    } catch {
      // Non-fatal: Memory preview degrades silently when unmocked or empty.
    }
  }, [personalTeam]);

  const submitQuickMemory = async () => {
    const text = memoryQuickInput.trim();
    if (!text || !personalTeam) return;
    try {
      await api.addMemoryNote(personalTeam.id, text);
      setMemoryQuickInput("");
      setMemoryStatus("Saved to memory.");
      window.setTimeout(() => setMemoryStatus(null), 2500);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  useEffect(() => {
    void refreshTokens();
    void refreshChannels();
    void refreshMemoryPreview();
  }, [refreshTokens, refreshChannels, refreshMemoryPreview]);

  useEffect(() => {
    if (!requestedSection) return;
    const target = document.getElementById(`settings-section-${requestedSection}`);
    if (target && typeof target.scrollIntoView === "function") {
      target.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }, [requestedSection]);

  useEffect(() => {
    if (!initialModelCategory) return;
    const target = document.getElementById("settings-section-models");
    target?.scrollIntoView?.({ behavior: "smooth", block: "start" });
  }, [initialModelCategory]);

  const savePreference = async (payload: Record<string, unknown>) => {
    setError(null);
    try {
      await api.updateMyPreferences(payload);
      await refreshMe().catch(() => undefined);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const createToken = async () => {
    // QA P1-5: keep the plaintext for ONE display; the list only ever shows
    // metadata afterwards.
    const created = await api.createToken(`pat-${Date.now()}`);
    setCreatedToken(created.token);
    setTokenCopied(false);
    await refreshTokens();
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

  return (
    <div
      className="h-full overflow-auto"
      data-testid="settings-page"
      data-active-section={requestedSection ?? undefined}
    >
      <div className="mx-auto w-full max-w-4xl px-4 py-5">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-base font-semibold" style={{ color: "var(--ink-primary)" }}>
            {t("nav.personalSettings")}
          </h2>
        </div>

        {error && (
          <div className="mb-2 text-sm" style={{ color: "var(--danger)" }}>
            {error}
          </div>
        )}

        {/* -- General & defaults -------------------------------------------------- */}
        <section
          id="settings-section-preferences"
          data-testid="settings-section-preferences"
          className="ovo-panel mb-4 p-4"
        >
          <SectionTitle>{t("settings.generalDefaults")}</SectionTitle>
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

          <div className="mt-4">
            <label htmlFor="pref-timezone" className="ovo-label">
              {t("settings.timezone")}
            </label>
            <div className="flex flex-wrap items-center gap-2">
              <select
                id="pref-timezone"
                data-testid="pref-timezone"
                value={timezone}
                onChange={(event) => void saveTimezone(event.target.value)}
                className="ovo-input min-w-0 flex-1"
              >
                <option value="">{t("settings.timezoneNotSet")}</option>
                {timezoneOptions.map((zone) => (
                  <option key={zone} value={zone}>
                    {zone}
                  </option>
                ))}
              </select>
              <button
                type="button"
                data-testid="pref-timezone-detect"
                className="ovo-btn shrink-0 text-xs"
                onClick={() => {
                  const detected = detectBrowserTimezone();
                  if (detected) void saveTimezone(detected);
                }}
              >
                {t("settings.timezoneDetect")}
              </button>
            </div>
            <p className="ovo-hint">{t("settings.timezoneHint")}</p>
          </div>

          {/* ONE single permission-mode control: a 3-card radio group. */}
          <fieldset className="mt-4" style={{ border: "none", padding: 0, margin: 0 }}>
            <legend className="ovo-label">{t("settings.defaultPermissionMode")}</legend>
            <div className="grid gap-2 sm:grid-cols-3">
              {PERMISSION_MODES.map((mode) => {
                const active = permissionMode === mode.value;
                return (
                  <label
                    key={mode.value}
                    className="ovo-panel cursor-pointer px-3 py-2.5"
                    style={
                      active
                        ? { borderColor: "var(--accent)", boxShadow: "0 0 0 1px var(--accent)" }
                        : undefined
                    }
                  >
                    <span
                      className="flex items-center gap-2 text-xs font-semibold"
                      style={{ color: "var(--ink-primary)" }}
                    >
                      <input
                        type="radio"
                        name="default-permission-mode"
                        data-testid={`perm-card-${mode.value}`}
                        checked={permissionMode === mode.value}
                        onChange={() => {
                          setPermissionModeChoice(mode.value);
                          void savePreference({ default_permission_mode: mode.value });
                        }}
                      />
                      {t(mode.titleKey)}
                    </span>
                    <span className="mt-0.5 block text-[11px]" style={{ color: "var(--ink-muted)" }}>
                      {t(mode.descKey)}
                    </span>
                  </label>
                );
              })}
            </div>
            <p className="ovo-hint">{t("settings.defaultPermissionModeHint")}</p>
          </fieldset>

          {/* ONE single SearXNG toggle. */}
          <div className="mt-4">
            <label
              className="flex items-center gap-2 text-sm"
              style={{ color: "var(--ink-secondary)" }}
            >
              <input
                type="checkbox"
                data-testid="pref-native-search"
                checked={Boolean(user?.enable_native_search)}
                onChange={(event) =>
                  void savePreference({ enable_native_search: event.target.checked })
                }
              />
              {t("settings.nativeSearch")}
            </label>
            <p className="ovo-hint">{t("settings.nativeSearchHint")}</p>
          </div>
        </section>

        {/* -- My Model Providers (BYOK) ------------------------------------------ */}
        <section
          id="settings-section-models"
          data-testid="settings-section-models"
          className="ovo-panel mb-4 p-4"
        >
          <SectionTitle>{t("settings.myProviders")}</SectionTitle>
          <p className="ovo-hint" style={{ marginTop: 0, marginBottom: "0.6rem" }}>
            {t("settings.myProvidersHint")}
          </p>
          <ModelProviderPanel
            scope="user"
            base="model"
            saveTestid="model-save-personal"
            initialCategory={initialModelCategory}
            defaultCollapsed
            onChanged={refreshTokens}
          />
        </section>

        {/* -- My Personal Channels ------------------------------------------------ */}
        <section
          id="settings-section-channels"
          data-testid="settings-section-channels"
          className="ovo-panel mb-4 p-4"
        >
          <SectionTitle>{t("settings.personalChannels")}</SectionTitle>
          <p className="ovo-hint" style={{ marginTop: 0, marginBottom: "0.6rem" }}>
            {t("settings.personalChannelsHint")}{" "}
            <a
              href="#/organizations"
              data-testid="settings-org-channels-link"
              style={{ color: "var(--accent-ink)" }}
            >
              {t("nav.organizations")}
            </a>
          </p>
          {personalTeam ? (
            <ChannelManager
              teamId={personalTeam.id}
              channels={channels}
              onChanged={refreshChannels}
              personalOnly
            />
          ) : (
            <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
              {t("common.loading")}
            </div>
          )}
        </section>

        {/* -- Memory (Claude-style structured overview & quick update) ------------ */}
        <section
          id="settings-section-memory"
          data-testid="settings-section-memory"
          className="ovo-panel mb-4 p-4"
        >
          <div className="mb-2 flex items-center justify-between gap-2">
            <div>
              <SectionTitle>{t("settings.memory.title")}</SectionTitle>
              <p className="ovo-hint" style={{ marginTop: 0, marginBottom: 0 }}>
                {t("settings.memory.hint")}
              </p>
            </div>
            <a
              href="#/memory"
              data-testid="settings-memory-open"
              className="ovo-btn text-xs"
              style={{ padding: "0.2rem 0.65rem", textDecoration: "none" }}
            >
              {t("settings.memory.open")}
            </a>
          </div>
          {memorySections.length > 0 && (
            <div className="ovo-inset mb-3 divide-y divide-[var(--border)] px-3 py-1">
              {memorySections.map((sec) => (
                <div key={sec.title} className="flex items-baseline gap-3 py-1.5 text-xs">
                  <span className="w-36 shrink-0 font-medium" style={{ color: "var(--ink-primary)" }}>
                    {sec.title}
                  </span>
                  <span className="min-w-0 flex-1 truncate" style={{ color: "var(--ink-muted)" }}>
                    {sec.preview}
                  </span>
                </div>
              ))}
            </div>
          )}
          <div className="flex items-center gap-2">
            <input
              type="text"
              value={memoryQuickInput}
              onChange={(event) => setMemoryQuickInput(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                  event.preventDefault();
                  void submitQuickMemory();
                }
              }}
              placeholder={t("settings.memory.placeholder")}
              data-testid="settings-memory-quick-input"
              className="ovo-input min-w-0 flex-1 text-xs"
            />
            <button
              type="button"
              disabled={!memoryQuickInput.trim() || !personalTeam}
              onClick={() => void submitQuickMemory()}
              data-testid="settings-memory-quick-save"
              className="ovo-btn-primary text-xs"
              style={{ padding: "0.25rem 0.65rem" }}
            >
              {t("memory.save")}
            </button>
          </div>
          {memoryStatus && (
            <p className="mt-1.5 text-xs" style={{ color: "var(--ok)" }} data-testid="settings-memory-status">
              {memoryStatus}
            </p>
          )}
        </section>

        {/* -- API Tokens (PATs) --------------------------------------------------- */}
        <section
          id="settings-section-tokens"
          data-testid="settings-section-tokens"
          className="ovo-panel mb-4 p-4"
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
                  await refreshTokens();
                }}
                className="ml-auto ovo-btn-ghost ovo-btn-danger text-xs"
                style={{ padding: "0.1rem 0.45rem" }}
              >
                {t("common.delete")}
              </button>
            </div>
          ))}
        </section>

        {/* -- Account ------------------------------------------------------------- */}
        <section
          id="settings-section-account"
          data-testid="settings-section-account"
          className="ovo-panel p-4"
        >
          <SectionTitle>{t("settings.account")}</SectionTitle>
          {user?.email && (
            <p className="mb-3 text-xs" style={{ color: "var(--ink-secondary)" }}>
              {t("settings.currentEmail")}:{" "}
              <span className="font-medium" style={{ color: "var(--ink-primary)" }}>
                {user.email}
              </span>
            </p>
          )}
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              data-testid="account-toggle-email"
              aria-expanded={accountForm === "email"}
              onClick={() => setAccountForm((prev) => (prev === "email" ? null : "email"))}
              className="ovo-btn text-xs"
            >
              {t("settings.changeEmail")}
            </button>
            <button
              type="button"
              data-testid="account-toggle-password"
              aria-expanded={accountForm === "password"}
              onClick={() => setAccountForm((prev) => (prev === "password" ? null : "password"))}
              className="ovo-btn text-xs"
            >
              {t("settings.changePassword")}
            </button>
          </div>
          {accountForm === "email" && (
            <div className="ovo-inset mt-3 max-w-md p-3">
              <ChangeEmailForm
                onCancel={() => setAccountForm(null)}
                onChanged={async () => {
                  await refreshMe();
                  setAccountForm(null);
                }}
              />
            </div>
          )}
          {accountForm === "password" && (
            <div className="ovo-inset mt-3 max-w-md p-3">
              <ChangePasswordForm
                onCancel={() => setAccountForm(null)}
                onChanged={async (token, nextUser) => {
                  await setSessionToken(token, nextUser);
                  setAccountForm(null);
                }}
              />
            </div>
          )}
          <hr className="my-4" style={{ borderColor: "var(--border)" }} />
          <p className="ovo-hint" style={{ marginTop: 0, marginBottom: "0.5rem" }}>
            {t("settings.deleteAccountHint")}
          </p>
          <AccountDeletionFlow
            onDone={() => {
              logout();
              window.location.hash = "#/login";
            }}
          />
        </section>
      </div>
    </div>
  );
}

function ChangeEmailForm({
  onChanged,
  onCancel,
}: {
  onChanged: () => Promise<void>;
  onCancel?: () => void;
}) {
  const { t } = useI18n();
  const [newEmail, setNewEmail] = useState("");
  const [currentPassword, setCurrentPassword] = useState("");
  const [code, setCode] = useState("");
  const [emailEnabled, setEmailEnabled] = useState(false);
  const [sending, setSending] = useState(false);
  const [busy, setBusy] = useState(false);
  const [cooldown, setCooldown] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    api
      .getAuthCapabilities()
      .then((caps) => {
        if (active) setEmailEnabled(Boolean(caps?.email_enabled));
      })
      .catch(() => {
        // Non-fatal: omit OTP row when capabilities endpoint is unreachable.
      });
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    if (cooldown <= 0) return;
    const id = window.setInterval(() => {
      setCooldown((prev) => (prev <= 1 ? 0 : prev - 1));
    }, 1000);
    return () => window.clearInterval(id);
  }, [cooldown]);

  const sendCode = async () => {
    if (!newEmail.trim() || !currentPassword) return;
    setSending(true);
    setError(null);
    setSuccess(null);
    try {
      const res = await api.sendChangeEmailCode(newEmail.trim(), currentPassword);
      setCooldown(res.cooldown_seconds || 60);
      setSuccess(t("settings.emailCodeSent"));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSending(false);
    }
  };

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    setSuccess(null);
    try {
      await api.changeEmail(
        newEmail.trim(),
        currentPassword,
        emailEnabled ? code.trim() : undefined,
      );
      setNewEmail("");
      setCurrentPassword("");
      setCode("");
      setSuccess(t("settings.emailUpdated"));
      await onChanged();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <form data-testid="account-change-email" onSubmit={(e) => void submit(e)} className="space-y-2.5">
      <div className="text-xs font-semibold" style={{ color: "var(--ink-primary)" }}>
        {t("settings.changeEmail")}
      </div>
      <div>
        <label htmlFor="account-new-email" className="ovo-label">
          {t("settings.newEmail")}
        </label>
        <input
          id="account-new-email"
          type="email"
          required
          value={newEmail}
          onChange={(e) => setNewEmail(e.target.value)}
          className="ovo-input"
        />
      </div>
      <div>
        <label htmlFor="account-email-password" className="ovo-label">
          {t("settings.currentPassword")}
        </label>
        <input
          id="account-email-password"
          type="password"
          required
          value={currentPassword}
          onChange={(e) => setCurrentPassword(e.target.value)}
          className="ovo-input"
        />
      </div>
      {emailEnabled && (
        <div>
          <label htmlFor="account-email-code" className="ovo-label">
            {t("settings.verificationCode")}
          </label>
          <div className="flex gap-2">
            <input
              id="account-email-code"
              inputMode="numeric"
              maxLength={6}
              required
              value={code}
              onChange={(e) => setCode(e.target.value)}
              className="ovo-input min-w-0 flex-1"
            />
            <button
              type="button"
              data-testid="account-email-send-code"
              disabled={sending || cooldown > 0 || !newEmail.trim() || !currentPassword}
              onClick={() => void sendCode()}
              className="ovo-btn shrink-0 text-xs"
            >
              {cooldown > 0 ? `${cooldown}s` : t("settings.sendCode")}
            </button>
          </div>
        </div>
      )}
      {error && (
        <div className="text-xs" style={{ color: "var(--danger)" }}>
          {error}
        </div>
      )}
      {success && (
        <div className="text-xs" style={{ color: "var(--ok)" }}>
          {success}
        </div>
      )}
      <div className="flex items-center gap-2">
        <button type="submit" disabled={busy} className="ovo-btn-primary text-xs">
          {t("settings.updateEmail")}
        </button>
        {onCancel && (
          <button type="button" onClick={onCancel} className="ovo-btn-ghost text-xs">
            {t("common.cancel")}
          </button>
        )}
      </div>
    </form>
  );
}

function ChangePasswordForm({
  onChanged,
  onCancel,
}: {
  onChanged: (token: string, nextUser: import("../lib/types").User) => Promise<void>;
  onCancel?: () => void;
}) {
  const { t } = useI18n();
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (newPassword !== confirmPassword) {
      setError(t("settings.passwordMismatch"));
      return;
    }
    setBusy(true);
    setError(null);
    setSuccess(null);
    try {
      const res = await api.changePassword(currentPassword, newPassword);
      setCurrentPassword("");
      setNewPassword("");
      setConfirmPassword("");
      setSuccess(t("settings.passwordUpdated"));
      await onChanged(res.access_token, res.user);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <form
      data-testid="account-change-password"
      onSubmit={(e) => void submit(e)}
      className="space-y-2.5"
    >
      <div className="text-xs font-semibold" style={{ color: "var(--ink-primary)" }}>
        {t("settings.changePassword")}
      </div>
      <div>
        <label htmlFor="account-current-password" className="ovo-label">
          {t("settings.currentPassword")}
        </label>
        <input
          id="account-current-password"
          type="password"
          required
          value={currentPassword}
          onChange={(e) => setCurrentPassword(e.target.value)}
          className="ovo-input"
        />
      </div>
      <div>
        <label htmlFor="account-new-password" className="ovo-label">
          {t("settings.newPassword")}
        </label>
        <input
          id="account-new-password"
          type="password"
          minLength={8}
          required
          value={newPassword}
          onChange={(e) => setNewPassword(e.target.value)}
          className="ovo-input"
        />
      </div>
      <div>
        <label htmlFor="account-confirm-password" className="ovo-label">
          {t("settings.confirmNewPassword")}
        </label>
        <input
          id="account-confirm-password"
          type="password"
          minLength={8}
          required
          value={confirmPassword}
          onChange={(e) => setConfirmPassword(e.target.value)}
          className="ovo-input"
        />
      </div>
      {error && (
        <div className="text-xs" style={{ color: "var(--danger)" }}>
          {error}
        </div>
      )}
      {success && (
        <div className="text-xs" style={{ color: "var(--ok)" }}>
          {success}
        </div>
      )}
      <div className="flex items-center gap-2">
        <button type="submit" disabled={busy} className="ovo-btn-primary text-xs">
          {t("settings.updatePassword")}
        </button>
        {onCancel && (
          <button type="button" onClick={onCancel} className="ovo-btn-ghost text-xs">
            {t("common.cancel")}
          </button>
        )}
      </div>
    </form>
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