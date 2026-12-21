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
import { useI18n } from "../lib/i18n";
import { useAuth } from "../state/auth";
import type { OAuthProviderInfo } from "../lib/types";
import { IconEye, IconEyeOff } from "../components/Icons";

export function LoginPage() {
  const { t } = useI18n();
  const { login, register } = useAuth();
  const [mode, setMode] = useState<"login" | "register">("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [oauthProviders, setOauthProviders] = useState<OAuthProviderInfo[]>([]);
  const [oauthBusy, setOauthBusy] = useState<string | null>(null);

  // Dynamic OAuth providers: hidden entirely when unavailable/empty.
  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      if (typeof api.listOAuthProviders !== "function") return;
      try {
        const providers = await api.listOAuthProviders();
        if (!cancelled && Array.isArray(providers) && providers.length > 0) {
          setOauthProviders(providers);
        }
      } catch {
        // Non-fatal: the OAuth strip simply stays hidden.
      }
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, []);

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      if (mode === "login") {
        await login(email, password);
      } else {
        await register(email, password, displayName || email.split("@")[0]);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const toggleMode = () => {
    // Clear any stale error when switching Login <-> Register.
    setMode((current) => (current === "login" ? "register" : "login"));
    setError(null);
  };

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
              onChange={(event) => setEmail(event.target.value)}
              autoComplete="email"
              aria-describedby="login-email-hint"
              className="ovo-input"
              required
            />
            <p id="login-email-hint" className="ovo-hint">
              {t("auth.emailHint")}
            </p>
          </div>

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

          {error && (
            <div role="alert" className="text-xs" style={{ color: "var(--danger)" }}>
              {error}
            </div>
          )}

          <button
            type="submit"
            data-testid="login-submit"
            disabled={busy}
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
      </div>
    </div>
  );
}