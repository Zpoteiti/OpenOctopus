/**
 * Public auth page for BOTH flows (Step 7):
 *
 * - `/forgot-password` — request an email reset link. The success message is
 *   anti-enumeration ("if an account exists…") so the UI never reveals
 *   whether the address is registered.
 * - `/reset-password?token=...` — set a new password (with confirmation and
 *   client-side validation), then redirect to /login.
 */

import { useEffect, useState } from "react";
import { useLocation, useNavigate, useSearchParams } from "react-router-dom";

import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import { IconCheck } from "../components/Icons";
import { TurnstileWidget } from "../components/TurnstileWidget";

export function ResetPasswordPage() {
  const { t } = useI18n();
  const navigate = useNavigate();
  const location = useLocation();
  const [searchParams] = useSearchParams();
  const token = searchParams.get("token");
  const isResetRoute = location.pathname.startsWith("/reset-password");
  const isReset = isResetRoute && Boolean(token);
  const missingToken = isResetRoute && !token;

  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [sent, setSent] = useState(false);
  const [done, setDone] = useState(false);
  const [turnstileSiteKey, setTurnstileSiteKey] = useState("");
  const [turnstileToken, setTurnstileToken] = useState<string | null>(null);
  const [turnstileResetSignal, setTurnstileResetSignal] = useState(0);

  useEffect(() => {
    // Turnstile protects only the forgot-password request, never /reset-password.
    if (isResetRoute) return undefined;
    let cancelled = false;
    void api
      .getAuthConfig()
      .then((config) => {
        if (!cancelled) setTurnstileSiteKey(config?.turnstile_site_key ?? "");
      })
      .catch(() => {
        if (!cancelled) setTurnstileSiteKey("");
      });
    return () => {
      cancelled = true;
    };
  }, [isResetRoute]);

  const submitForgot = async () => {
    setBusy(true);
    setError(null);
    try {
      await api.forgotPassword(email.trim(), turnstileToken || undefined);
      setSent(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
      setTurnstileToken(null);
      setTurnstileResetSignal((current) => current + 1);
    }
  };

  const submitReset = async () => {
    if (!token) return;
    if (password.trim().length < 8) {
      setError(t("auth.resetHint"));
      return;
    }
    if (password !== confirm) {
      setError(t("auth.resetMismatch"));
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await api.resetPassword(token, password);
      setDone(true);
      window.setTimeout(() => navigate("/login", { replace: true }), 1200);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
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
          <h1 className="text-base font-semibold" style={{ color: "var(--ink-primary)" }}>
            {isReset ? t("auth.resetTitle") : t("auth.forgotTitle")}
          </h1>
        </div>

        {!isResetRoute && !sent && (
          <form
            className="space-y-3"
            onSubmit={(event) => {
              event.preventDefault();
              void submitForgot();
            }}
          >
            <div>
              <label htmlFor="forgot-email" className="ovo-label">
                {t("auth.email")}
              </label>
              <input
                id="forgot-email"
                data-testid="forgot-email"
                type="email"
                value={email}
                onChange={(event) => setEmail(event.target.value)}
                autoComplete="email"
                aria-describedby="forgot-email-hint"
                className="ovo-input"
                required
              />
              <p id="forgot-email-hint" className="ovo-hint">
                {t("auth.forgotHint")}
              </p>
            </div>
            {turnstileSiteKey && (
              <div className="space-y-1">
                <TurnstileWidget
                  siteKey={turnstileSiteKey}
                  action="forgot_password"
                  resetSignal={turnstileResetSignal}
                  onToken={setTurnstileToken}
                  testId="turnstile-widget"
                />
                {!turnstileToken && (
                  <p data-testid="turnstile-required-hint" className="ovo-hint">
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
              data-testid="forgot-submit"
              disabled={busy || !email.trim() || (Boolean(turnstileSiteKey) && !turnstileToken)}
              className="ovo-btn-primary w-full"
            >
              {t("auth.forgotSubmit")}
            </button>
          </form>
        )}

        {!isResetRoute && sent && (
          <div data-testid="forgot-success">
            <p className="text-sm" style={{ color: "var(--ink-secondary)" }}>
              {t("auth.forgotSuccess")}
            </p>
            <a
              href="#/login"
              data-testid="forgot-back"
              className="mt-3 inline-block text-xs no-underline"
              style={{ color: "var(--accent-ink)" }}
            >
              {t("auth.backToLogin")}
            </a>
          </div>
        )}

        {isReset && !done && (
          <form
            className="space-y-3"
            onSubmit={(event) => {
              event.preventDefault();
              void submitReset();
            }}
          >
            <div>
              <label htmlFor="reset-password" className="ovo-label">
                {t("auth.newPassword")}
              </label>
              <input
                id="reset-password"
                data-testid="reset-password"
                type="password"
                value={password}
                onChange={(event) => setPassword(event.target.value)}
                autoComplete="new-password"
                aria-describedby="reset-password-hint"
                className="ovo-input"
                required
              />
              <p id="reset-password-hint" className="ovo-hint">
                {t("auth.resetHint")}
              </p>
            </div>
            <div>
              <label htmlFor="reset-confirm" className="ovo-label">
                {t("auth.confirmPassword")}
              </label>
              <input
                id="reset-confirm"
                data-testid="reset-confirm"
                type="password"
                value={confirm}
                onChange={(event) => setConfirm(event.target.value)}
                autoComplete="new-password"
                aria-describedby="reset-confirm-hint"
                className="ovo-input"
                required
              />
              <p id="reset-confirm-hint" className="ovo-hint">
                {t("auth.resetMismatch")}
              </p>
            </div>
            {error && (
              <div role="alert" className="text-xs" style={{ color: "var(--danger)" }}>
                {error}
              </div>
            )}
            <button
              type="submit"
              data-testid="reset-submit"
              disabled={busy}
              className="ovo-btn-primary w-full"
            >
              {t("auth.resetSubmit")}
            </button>
          </form>
        )}

        {isReset && done && (
          <div data-testid="reset-success">
            <IconCheck size={20} style={{ color: "var(--ok)" }} />
            <p className="mt-2 text-sm" style={{ color: "var(--ink-secondary)" }}>
              {t("auth.resetSuccess")}
            </p>
          </div>
        )}

        {isResetRoute && missingToken && (
          <div data-testid="reset-missing-token" className="text-xs" style={{ color: "var(--danger)" }}>
            {t("auth.resetMissingToken")}
          </div>
        )}

        <a
          href="#/login"
          className="mt-4 block text-center text-xs no-underline"
          style={{ color: "var(--ink-muted)" }}
        >
          {t("auth.backToLogin")}
        </a>
      </div>
    </div>
  );
}