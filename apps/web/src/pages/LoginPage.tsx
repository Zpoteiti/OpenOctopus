/**
 * Login / register page (bilingual, brand-marked).
 *
 * Step 7: semantic labels + helper text + autocomplete on every field, a
 * show/hide password toggle (aria-pressed), a Forgot-password link, and
 * dynamic Google/Discord OAuth buttons (gracefully hidden when the server
 * exposes no providers). Stale errors clear when switching modes.
 */

import { useEffect, useState } from "react";

import { api } from "../lib/api";
import {
  useDesktop,
  type DeviceProbeServerResultOut,
  type DeviceServerInfoOut,
} from "../lib/desktop";
import { useI18n } from "../lib/i18n";
import { useAuth } from "../state/auth";
import type { OAuthProviderInfo } from "../lib/types";
import { IconEye, IconEyeOff } from "../components/Icons";
import { TurnstileWidget } from "../components/TurnstileWidget";

export function LoginPage() {
  const { t } = useI18n();
  const { login, register } = useAuth();
  const desktop = useDesktop();
  const [mode, setMode] = useState<"login" | "register">("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [inviteCode, setInviteCode] = useState("");
  const [inviteCodeRequired, setInviteCodeRequired] = useState(false);
  const [turnstileSiteKey, setTurnstileSiteKey] = useState("");
  const [turnstileToken, setTurnstileToken] = useState<string | null>(null);
  const [turnstileResetSignal, setTurnstileResetSignal] = useState(0);
  const [verificationCode, setVerificationCode] = useState("");
  const [sendingCode, setSendingCode] = useState(false);
  const [codeSent, setCodeSent] = useState(false);
  const [cooldown, setCooldown] = useState(0);
  const [emailVerificationRequired, setEmailVerificationRequired] = useState(false);
  const [showPassword, setShowPassword] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [oauthProviders, setOauthProviders] = useState<OAuthProviderInfo[]>([]);
  const [oauthBusy, setOauthBusy] = useState<string | null>(null);
  const [capabilitiesNonce, setCapabilitiesNonce] = useState(0);
  const [serverInfo, setServerInfo] = useState<DeviceServerInfoOut | null>(null);
  const [serverSwitcherOpen, setServerSwitcherOpen] = useState(false);
  const [serverInput, setServerInput] = useState("");
  const [serverProbing, setServerProbing] = useState(false);
  const [serverProbeResult, setServerProbeResult] = useState<DeviceProbeServerResultOut | null>(null);
  const [serverProbeError, setServerProbeError] = useState<string | null>(null);
  const [serverSwitching, setServerSwitching] = useState(false);
  const [serverSwitchError, setServerSwitchError] = useState<string | null>(null);

  // Dynamic OAuth providers + whether email OTP verification is enforced.
  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      try {
        const raw = (await api.getAuthCapabilities()) as
          | { providers?: string[]; email_enabled?: boolean }
          | OAuthProviderInfo[];
        if (cancelled) return;
        if (Array.isArray(raw)) {
          setOauthProviders(raw);
          setEmailVerificationRequired(false);
        } else {
          const list = (raw?.providers ?? []).map((id) => ({
            id,
            name: id.charAt(0).toUpperCase() + id.slice(1),
          }));
          setOauthProviders(list);
          setEmailVerificationRequired(Boolean(raw?.email_enabled));
        }
      } catch {
        // Non-fatal: the OAuth strip stays hidden and OTP falls back to server validation.
      }
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, [capabilitiesNonce]);

  // Invite-only signup gate + optional Turnstile site key on the register view.
  useEffect(() => {
    if (mode !== "register") return undefined;
    let cancelled = false;
    void api
      .getAuthConfig()
      .then((config) => {
        if (!cancelled) {
          setInviteCodeRequired(Boolean(config?.invite_code_required));
          setTurnstileSiteKey(config?.turnstile_site_key ?? "");
        }
      })
      .catch(() => {
        if (!cancelled) {
          setInviteCodeRequired(false);
          setTurnstileSiteKey("");
        }
      });
    return () => {
      cancelled = true;
    };
  }, [mode, capabilitiesNonce]);

  // Desktop: current server host + lock state for the footer bar.
  useEffect(() => {
    const getInfo = desktop.api?.deviceGetServerInfo;
    if (!getInfo) return undefined;
    let cancelled = false;
    void getInfo()
      .then((info) => {
        if (!cancelled && info) setServerInfo(info);
      })
      .catch(() => {
        // Non-fatal: the server footer simply stays hidden.
      });
    return () => {
      cancelled = true;
    };
  }, [desktop.api]);

  useEffect(() => {
    if (cooldown <= 0) return;
    const timer = window.setInterval(() => {
      setCooldown((current) => (current > 1 ? current - 1 : 0));
    }, 1000);
    return () => window.clearInterval(timer);
  }, [cooldown]);

  const sendCode = async () => {
    const trimmedEmail = email.trim();
    if (!trimmedEmail) {
      setError(t("auth.enterEmailFirst"));
      return;
    }
    setSendingCode(true);
    setError(null);
    try {
      const trimmedInviteCode = inviteCode.trim();
      const res = await api.sendRegisterCode(
        trimmedEmail,
        trimmedInviteCode || undefined,
        turnstileToken || undefined,
      );
      if (res.sent) {
        setCodeSent(true);
        setCooldown(res.cooldown_seconds || 60);
      } else {
        setEmailVerificationRequired(false);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSendingCode(false);
      setTurnstileToken(null);
      setTurnstileResetSignal((current) => current + 1);
    }
  };

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      if (mode === "login") {
        await login(email, password);
      } else {
        const trimmedInviteCode = inviteCode.trim();
        await register(
          email,
          password,
          displayName || email.split("@")[0],
          emailVerificationRequired ? verificationCode.trim() : undefined,
          trimmedInviteCode || undefined,
          turnstileToken || undefined,
        );
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
      if (mode === "register") {
        setTurnstileToken(null);
        setTurnstileResetSignal((current) => current + 1);
      }
    }
  };

  const toggleMode = () => {
    // Clear any stale error and OTP state when switching Login <-> Register.
    setMode((current) => (current === "login" ? "register" : "login"));
    setError(null);
    setVerificationCode("");
    setCodeSent(false);
    setTurnstileToken(null);
    setTurnstileResetSignal((current) => current + 1);
  };

  const turnstileAction =
    mode === "register"
      ? emailVerificationRequired && !codeSent
        ? "send_register_code"
        : "register"
      : "";
  const turnstilePending = Boolean(turnstileSiteKey) && !turnstileToken;

  const startOAuth = async (providerId: string) => {
    setOauthBusy(providerId);
    setError(null);
    try {
      const result = await api.startOAuth(providerId);
      const url = result?.authorization_url;
      if (url) window.location.assign(url);
      else setError(t("common.error"));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setOauthBusy(null);
    }
  };

  const verifyServer = async () => {
    const probe = desktop.api?.deviceProbeServer;
    const raw = serverInput.trim();
    if (!probe || !raw) return;
    setServerProbing(true);
    setServerProbeError(null);
    setServerSwitchError(null);
    setServerProbeResult(null);
    try {
      const result = await probe({ serverUrl: raw });
      if (!result) {
        setServerProbeError(t("server.probeFailed"));
        return;
      }
      if (!result.ok) {
        setServerProbeError(result.error || t("server.probeFailed"));
        return;
      }
      setServerProbeResult(result);
    } catch (err) {
      setServerProbeError(err instanceof Error ? err.message : t("server.probeFailed"));
    } finally {
      setServerProbing(false);
    }
  };

  const trustAndSwitchServer = async () => {
    const setServerUrl = desktop.api?.deviceSetServerUrl;
    if (!setServerUrl || !serverProbeResult) return;
    setServerSwitching(true);
    setServerSwitchError(null);
    try {
      const updated = await setServerUrl({ serverUrl: serverProbeResult.normalizedUrl });
      if (updated) setServerInfo(updated);
      setServerProbeResult(null);
      setServerProbeError(null);
      setServerSwitcherOpen(false);
      setServerInput("");
      setCapabilitiesNonce((current) => current + 1);
    } catch (err) {
      setServerSwitchError(
        err instanceof Error ? err.message : t("server.switchFailed"),
      );
    } finally {
      setServerSwitching(false);
    }
  };

  const serverDisplayUrl =
    serverInfo?.lockedServerUrl || serverInfo?.serverUrl || "";
  let serverDisplayHost = serverDisplayUrl;
  if (serverDisplayUrl) {
    try {
      serverDisplayHost = new URL(serverDisplayUrl).host;
    } catch {
      serverDisplayHost = serverDisplayUrl;
    }
  }

  return (
    <div
      className="flex h-full items-center justify-center px-4"
      style={{ backgroundColor: "var(--bg-canvas)" }}
    >
      <div
        className="w-full max-w-sm rounded-2xl p-6"
        style={{
          backgroundColor: "var(--bg-surface)",
          border: "1px solid var(--border)",
          boxShadow: "0 12px 40px rgba(0,0,0,0.18)",
        }}
      >
        <div className="mb-5 flex items-center gap-3">
          <img src="./ovo-mark.png" alt="OpenOctopus" className="h-10 w-10 rounded-xl" />
          <div>
            <h1 className="text-base font-semibold" style={{ color: "var(--ink-primary)" }}>
              {mode === "login" ? t("auth.loginTitle") : t("auth.registerTitle")}
            </h1>
            <p className="text-xs" style={{ color: "var(--ink-muted)" }}>
              {t("app.tagline")}
            </p>
          </div>
        </div>

        <form
          className="space-y-3"
          onSubmit={(event) => {
            event.preventDefault();
            void submit();
          }}
        >
          <div>
            <label htmlFor="login-email" className="ovo-label">
              {t("auth.email")}
            </label>
            <input
              id="login-email"
              data-testid="login-email"
              type="email"
              value={email}
              onChange={(event) => {
                setEmail(event.target.value);
                setCodeSent(false);
                setTurnstileToken(null);
              }}
              autoComplete="email"
              aria-describedby="login-email-hint"
              className="ovo-input"
              required
            />
            <p id="login-email-hint" className="ovo-hint">
              {t("auth.emailHint")}
            </p>
          </div>

          {mode === "register" && inviteCodeRequired && (
            <div>
              <label htmlFor="login-invite-code" className="ovo-label">
                {t("auth.inviteCode")}
              </label>
              <input
                id="login-invite-code"
                data-testid="login-invite-code"
                type="text"
                autoComplete="off"
                value={inviteCode}
                onChange={(event) => setInviteCode(event.target.value)}
                placeholder={t("auth.inviteCodePlaceholder")}
                aria-describedby="login-invite-code-hint"
                className="ovo-input"
                required
              />
              <p id="login-invite-code-hint" className="ovo-hint">
                {t("auth.inviteCodeHint")}
              </p>
            </div>
          )}

          {mode === "register" && emailVerificationRequired && (
            <div>
              <label htmlFor="login-verification-code" className="ovo-label">
                {t("auth.verificationCode")}
              </label>
              <div className="flex gap-2">
                <input
                  id="login-verification-code"
                  data-testid="login-verification-code"
                  type="text"
                  inputMode="numeric"
                  autoComplete="one-time-code"
                  maxLength={6}
                  pattern="[0-9]{6}"
                  placeholder={t("auth.verificationCodePlaceholder")}
                  value={verificationCode}
                  onChange={(event) =>
                    setVerificationCode(event.target.value.replace(/\D/g, "").slice(0, 6))
                  }
                  aria-describedby="login-verification-code-hint"
                  className="ovo-input min-w-0 flex-1"
                  required
                />
                <button
                  type="button"
                  data-testid="login-send-code"
                  disabled={
                    sendingCode || cooldown > 0 || !email.trim() || turnstilePending
                  }
                  onClick={() => {
                    if (codeSent && turnstileSiteKey) {
                      // Resend uses the send_register_code action: switch the
                      // widget back and make the user solve the fresh challenge.
                      setCodeSent(false);
                      setTurnstileToken(null);
                      setTurnstileResetSignal((current) => current + 1);
                      return;
                    }
                    void sendCode();
                  }}
                  className="ovo-btn shrink-0"
                >
                  {sendingCode
                    ? t("auth.sendingCode")
                    : cooldown > 0
                      ? `${cooldown}s`
                      : codeSent
                        ? t("auth.resendCode")
                        : t("auth.sendCode")}
                </button>
              </div>
              <p id="login-verification-code-hint" className="ovo-hint">
                {t("auth.verificationCodeHint")}
              </p>
              {codeSent && (
                <p
                  data-testid="login-code-sent"
                  className="mt-1 text-xs"
                  style={{ color: "var(--accent-ink)" }}
                >
                  {t("auth.codeSent")}
                </p>
              )}
            </div>
          )}

          <div>
            <label htmlFor="login-password" className="ovo-label">
              {t("auth.password")}
            </label>
            <div className="relative">
              <input
                id="login-password"
                data-testid="login-password"
                type={showPassword ? "text" : "password"}
                value={password}
                onChange={(event) => setPassword(event.target.value)}
                autoComplete={mode === "login" ? "current-password" : "new-password"}
                aria-describedby="login-password-hint"
                className="ovo-input"
                style={{ paddingRight: "2.4rem" }}
                required
              />
              <button
                type="button"
                data-testid="login-password-toggle"
                aria-pressed={showPassword}
                aria-label={showPassword ? t("auth.hidePassword") : t("auth.showPassword")}
                title={showPassword ? t("auth.hidePassword") : t("auth.showPassword")}
                onClick={() => setShowPassword((current) => !current)}
                className="absolute right-2 top-1/2 -translate-y-1/2 cursor-pointer"
                style={{
                  background: "transparent",
                  border: "none",
                  color: "var(--ink-muted)",
                  padding: "0.15rem",
                  display: "flex",
                }}
              >
                {showPassword ? <IconEyeOff size={16} /> : <IconEye size={16} />}
              </button>
            </div>
            <p id="login-password-hint" className="ovo-hint">
              {t("auth.passwordHint")}
            </p>
          </div>

          {mode === "register" && (
            <div>
              <label htmlFor="login-display-name" className="ovo-label">
                {t("auth.displayName")}
              </label>
              <input
                id="login-display-name"
                data-testid="login-display-name"
                value={displayName}
                onChange={(event) => setDisplayName(event.target.value)}
                autoComplete="name"
                aria-describedby="login-display-name-hint"
                className="ovo-input"
              />
              <p id="login-display-name-hint" className="ovo-hint">
                {t("auth.displayNameHint")}
              </p>
            </div>
          )}

          {mode === "register" && turnstileSiteKey && (
            <div className="space-y-1">
              <TurnstileWidget
                siteKey={turnstileSiteKey}
                action={turnstileAction}
                resetSignal={turnstileResetSignal}
                onToken={setTurnstileToken}
                testId="turnstile-widget"
              />
              {turnstilePending && (
                <p
                  data-testid="turnstile-required-hint"
                  className="ovo-hint"
                >
                  {t("auth.turnstileRequired")}
                </p>
              )}
            </div>
          )}

          {error && (
            <div role="alert" className="text-xs" style={{ color: "var(--danger)" }}>
              {error}
            </div>
          )}

          <button
            type="submit"
            data-testid="login-submit"
            disabled={busy || (mode === "register" && turnstilePending)}
            className="ovo-btn-primary w-full"
          >
            {mode === "login" ? t("auth.login") : t("auth.register")}
          </button>
        </form>

        {mode === "login" && (
          <div className="mt-2 text-center">
            <a
              href="#/forgot-password"
              data-testid="login-forgot-link"
              className="text-xs no-underline"
              style={{ color: "var(--accent-ink)" }}
            >
              {t("auth.forgotPassword")}
            </a>
          </div>
        )}

        {oauthProviders.length > 0 && (
          <>
            <div className="mt-4 flex items-center gap-3">
              <span className="h-px flex-1" style={{ backgroundColor: "var(--border)" }} />
              <span className="text-[11px]" style={{ color: "var(--ink-muted)" }}>
                {t("auth.orContinue")}
              </span>
              <span className="h-px flex-1" style={{ backgroundColor: "var(--border)" }} />
            </div>
            <div className="mt-3 space-y-2">
              {oauthProviders.map((provider) => (
                <button
                  key={provider.id}
                  type="button"
                  data-testid={`oauth-provider-${provider.id}`}
                  disabled={oauthBusy !== null}
                  onClick={() => void startOAuth(provider.id)}
                  className="ovo-btn w-full"
                >
                  {provider.name}
                </button>
              ))}
            </div>
          </>
        )}

        <button
          type="button"
          data-testid="login-mode-toggle"
          onClick={toggleMode}
          className="mt-4 w-full text-center text-xs"
          style={{
            background: "transparent",
            border: "none",
            cursor: "pointer",
            color: "var(--accent-ink)",
          }}
        >
          {mode === "login" ? t("auth.noAccount") : t("auth.hasAccount")}
        </button>

        {desktop.available && serverInfo && (
          <div
            data-testid="login-server-bar"
            className="mt-4 pt-3 text-[11px]"
            style={{ borderTop: "1px solid var(--border)", color: "var(--ink-muted)" }}
          >
            <div className="flex items-center justify-between gap-2">
              <div className="min-w-0">
                <span>{t("server.current")}: </span>
                <span
                  data-testid="login-server-host"
                  className="truncate font-medium"
                  style={{ color: "var(--ink-secondary)" }}
                >
                  {serverDisplayHost}
                </span>
              </div>
              {serverInfo.lockedServerUrl ? (
                <span data-testid="login-server-managed" className="ovo-badge shrink-0">
                  {t("server.managed")}
                </span>
              ) : (
                <button
                  type="button"
                  data-testid="login-server-change"
                  onClick={() => {
                    setServerSwitcherOpen((current) => !current);
                    setServerProbeResult(null);
                    setServerProbeError(null);
                    setServerSwitchError(null);
                  }}
                  className="ovo-btn-ghost shrink-0 text-[11px]"
                  style={{ padding: "0.1rem 0.45rem" }}
                >
                  {t("server.change")}
                </button>
              )}
            </div>

            {!serverInfo.lockedServerUrl && serverSwitcherOpen && (
              <div className="mt-2 space-y-2">
                <div className="flex gap-1.5">
                  <input
                    type="url"
                    data-testid="login-server-input"
                    aria-label={t("server.current")}
                    value={serverInput}
                    onChange={(event) => {
                      setServerInput(event.target.value);
                      setServerProbeResult(null);
                      setServerProbeError(null);
                      setServerSwitchError(null);
                    }}
                    onKeyDown={(event) => {
                      if (event.key === "Enter") {
                        event.preventDefault();
                        void verifyServer();
                      }
                    }}
                    placeholder={t("server.inputPlaceholder")}
                    className="ovo-input ovo-input-sm min-w-0 flex-1 text-xs"
                  />
                  <button
                    type="button"
                    data-testid="login-server-verify"
                    disabled={serverProbing || !serverInput.trim()}
                    onClick={() => void verifyServer()}
                    className="ovo-btn shrink-0 text-xs"
                  >
                    {serverProbing ? t("server.verifying") : t("server.verify")}
                  </button>
                </div>

                {serverProbeError && (
                  <div
                    role="alert"
                    data-testid="login-server-probe-error"
                    className="break-words text-[11px]"
                    style={{ color: "var(--danger)" }}
                  >
                    {serverProbeError}
                  </div>
                )}

                {serverProbeResult && (
                  <div
                    data-testid="login-server-trust-card"
                    className="rounded-lg p-2.5 text-xs"
                    style={{
                      backgroundColor: "var(--bg-subtle)",
                      border: "1px solid var(--border-strong)",
                      color: "var(--ink-primary)",
                    }}
                  >
                    <div className="font-semibold">{t("server.trustTitle")}</div>
                    <div
                      className="mt-1.5 text-[11px]"
                      style={{ color: "var(--ink-muted)" }}
                    >
                      {t("server.trustHost")}
                    </div>
                    <div
                      data-testid="login-server-trust-host"
                      className="break-all text-sm font-bold"
                    >
                      {serverProbeResult.host || serverProbeResult.normalizedUrl}
                    </div>
                    {serverProbeResult.identitySupported && serverProbeResult.fingerprint ? (
                      <>
                        <div
                          className="mt-2 text-[11px]"
                          style={{ color: "var(--ink-muted)" }}
                        >
                          {t("server.trustFingerprint")}
                        </div>
                        <div
                          data-testid="login-server-fingerprint"
                          className="break-all font-mono text-[11px]"
                          style={{ color: "var(--ink-secondary)" }}
                        >
                          {serverProbeResult.fingerprint}
                        </div>
                      </>
                    ) : (
                      <div
                        data-testid="login-server-identity-unavailable"
                        className="mt-2 text-[11px]"
                        style={{ color: "var(--warn)" }}
                      >
                        {t("server.identityUnavailable")}
                      </div>
                    )}
                    {serverSwitchError && (
                      <div
                        role="alert"
                        data-testid="login-server-switch-error"
                        className="mt-2 break-words text-[11px]"
                        style={{ color: "var(--danger)" }}
                      >
                        {serverSwitchError}
                      </div>
                    )}
                    <button
                      type="button"
                      data-testid="login-server-trust-switch"
                      disabled={serverSwitching}
                      onClick={() => void trustAndSwitchServer()}
                      className="ovo-btn-primary mt-2.5 w-full text-xs"
                    >
                      {serverSwitching ? t("server.switching") : t("server.trustSwitch")}
                    </button>
                  </div>
                )}
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}