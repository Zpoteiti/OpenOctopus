/**
 * Public OAuth completion page (Step 7): `/oauth/complete`.
 *
 * Three query-driven modes:
 * - `?code=...`        — exchange the provider code for a session
 *                        (`api.exchangeOAuthCode`), adopt the token via
 *                        `setSessionToken` (+ `refreshMe`), go to /chat.
 * - `?pending=...`     — the provider identity has no email yet: show the
 *                        email-completion form (`api.completeOAuthEmail`)
 *                        with the verification-link notice.
 * - `?link_token=...`  — verify a previously-sent linking token
 *                        (`api.verifyOAuthLink`), authenticate, go to /chat.
 *
 * Everything happens WITHOUT a full reload — the auth state updates in place.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";

import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import {
  PENDING_BIND_TOKEN_KEY,
  POST_SIGNUP_SETUP_KEY,
} from "../lib/sessionKeys";
import { useAuth } from "../state/auth";
import { IconCheck, IconWarning } from "../components/Icons";

export function OAuthCompletePage() {
  const { t } = useI18n();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const { setSessionToken, refreshMe } = useAuth();

  const code = searchParams.get("code");
  const pending = searchParams.get("pending");
  const linkToken = searchParams.get("link_token");

  const [state, setState] = useState<"working" | "email-form" | "done" | "error">(
    code || linkToken ? "working" : pending ? "email-form" : "error",
  );
  const [email, setEmail] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [resultMessage, setResultMessage] = useState<string | null>(null);
  const startedRef = useRef(false);

  const routeAfterAuth = useCallback(
    (isNewUser?: boolean) => {
      let pendingBind: string | null = null;
      try {
        pendingBind = sessionStorage.getItem(PENDING_BIND_TOKEN_KEY);
      } catch {
        pendingBind = null;
      }
      if (pendingBind) {
        navigate(`/channels/bind?token=${encodeURIComponent(pendingBind)}`, {
          replace: true,
        });
        return;
      }
      if (isNewUser) {
        try {
          sessionStorage.setItem(POST_SIGNUP_SETUP_KEY, "1");
        } catch {
          // Ignore storage failures.
        }
        navigate("/setup", { replace: true });
        return;
      }
      navigate("/chat", { replace: true });
    },
    [navigate],
  );

  // -- mode: exchange the authorization code ------------------------------------
  useEffect(() => {
    if (!code || startedRef.current) return;
    startedRef.current = true;
    let cancelled = false;
    const run = async () => {
      try {
        const result = await api.exchangeOAuthCode(code);
        if (cancelled) return;
        await setSessionToken(result.access_token, result.user ?? null);
        // Refresh the profile so the banner/state reflect the server truth.
        void refreshMe().catch(() => undefined);
        setState("done");
        routeAfterAuth(result.is_new_user);
      } catch {
        if (!cancelled) setState("error");
      }
    };
    void run();
    return () => {
      cancelled = true;
    };
  }, [code, refreshMe, routeAfterAuth, setSessionToken]);

  // -- mode: verify a link token --------------------------------------------------
  useEffect(() => {
    if (!linkToken || startedRef.current) return;
    startedRef.current = true;
    let cancelled = false;
    const run = async () => {
      try {
        const result = await api.verifyOAuthLink(linkToken);
        if (cancelled) return;
        await setSessionToken(result.access_token, result.user ?? null);
        void refreshMe().catch(() => undefined);
        setState("done");
        routeAfterAuth(result.is_new_user);
      } catch {
        if (!cancelled) setState("error");
      }
    };
    void run();
    return () => {
      cancelled = true;
    };
  }, [linkToken, refreshMe, routeAfterAuth, setSessionToken]);

  // -- mode: complete the email linking ------------------------------------------
  const submitEmail = async () => {
    if (!pending || !email.trim()) return;
    try {
      const result = await api.completeOAuthEmail(
        pending,
        email.trim(),
        displayName.trim() || undefined,
      );
      if (result?.access_token) {
        await setSessionToken(result.access_token, result.user ?? null);
        void refreshMe().catch(() => undefined);
        setState("done");
        routeAfterAuth(result.is_new_user);
        return;
      }
      setResultMessage(
        result?.status === "verification_sent" || result?.status === "sent"
          ? t("oauth.verificationSent").replace("{email}", email.trim())
          : (result?.detail ?? t("oauth.linked")),
      );
      setState("done");
    } catch {
      setResultMessage(t("common.error"));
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
        <div className="mb-4 flex items-center gap-3">
          <img src="./ovo-mark.png" alt="OpenOctopus" className="h-10 w-10 rounded-xl" />
          <h1 className="text-base font-semibold" style={{ color: "var(--ink-primary)" }}>
            OpenOctopus
          </h1>
        </div>

        {state === "working" && (
          <p data-testid="oauth-working" className="text-sm" style={{ color: "var(--ink-secondary)" }}>
            {t("oauth.completing")}
          </p>
        )}

        {state === "email-form" && (
          <form
            className="space-y-3"
            onSubmit={(event) => {
              event.preventDefault();
              void submitEmail();
            }}
          >
            <h2 className="text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
              {t("oauth.linkTitle")}
            </h2>
            <p className="text-xs" style={{ color: "var(--ink-secondary)" }} data-testid="oauth-email-note">
              {t("oauth.linkNote")}
            </p>
            <div>
              <label htmlFor="oauth-email" className="ovo-label">
                {t("auth.email")}
              </label>
              <input
                id="oauth-email"
                data-testid="oauth-email"
                type="email"
                value={email}
                onChange={(event) => setEmail(event.target.value)}
                autoComplete="email"
                aria-describedby="oauth-email-hint"
                className="ovo-input"
                required
              />
              <p id="oauth-email-hint" className="ovo-hint">
                {t("oauth.linkHint")}
              </p>
            </div>
            <div>
              <label htmlFor="oauth-display-name" className="ovo-label">
                {t("auth.displayName")} ({t("common.optional")})
              </label>
              <input
                id="oauth-display-name"
                data-testid="oauth-display-name"
                value={displayName}
                onChange={(event) => setDisplayName(event.target.value)}
                autoComplete="name"
                className="ovo-input"
              />
            </div>
            <button
              type="submit"
              data-testid="oauth-email-submit"
              disabled={email.trim().length === 0}
              className="ovo-btn-primary w-full"
            >
              {t("oauth.linkSubmit")}
            </button>
          </form>
        )}

        {state === "done" && (
          <div data-testid="oauth-done">
            <IconCheck size={22} style={{ color: "var(--ok)" }} />
            <p className="mt-2 text-sm" style={{ color: "var(--ink-secondary)" }}>
              {resultMessage ?? t("oauth.linked")}
            </p>
            <a href="#/chat" className="ovo-btn-primary mt-4 no-underline">
              {t("verify.back")}
            </a>
          </div>
        )}

        {state === "error" && (
          <div data-testid="oauth-error">
            <IconWarning size={22} style={{ color: "var(--warn)" }} />
            <p className="mt-2 text-sm" style={{ color: "var(--ink-secondary)" }}>
              {t("oauth.noParams")}
            </p>
            <a href="#/login" className="ovo-btn mt-4 no-underline">
              {t("auth.backToLogin")}
            </a>
          </div>
        )}
      </div>
    </div>
  );
}