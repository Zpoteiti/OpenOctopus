/**
 * Channel bind-token redemption landing page (`/#/channels/bind?token=...`).
 *
 * Reached when an unlinked IM user DMs an org bot, runs `/bind`, or @mentions
 * the bot in a group chat. When signed out, persists the pending token in
 * `sessionStorage` so `LoginGate` bounces back here immediately after login.
 */

import { useEffect, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";

import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import { PENDING_BIND_TOKEN_KEY } from "../lib/sessionKeys";
import type { ChannelIdentity } from "../lib/types";
import { useAuth } from "../state/auth";
import { useTeams } from "../state/teams";

export { PENDING_BIND_TOKEN_KEY };

export function ChannelBindPage() {
  const { t } = useI18n();
  const { user, loading } = useAuth();
  const { refresh: refreshTeams } = useTeams();
  const navigate = useNavigate();
  const [params] = useSearchParams();

  const tokenFromUrl = (params.get("token") ?? "").trim();
  const [status, setStatus] = useState<"idle" | "redeeming" | "success" | "error">("idle");
  const [identity, setIdentity] = useState<ChannelIdentity | null>(null);
  const [error, setError] = useState<string | null>(null);
  const redeemedTokenRef = useRef<string | null>(null);

  useEffect(() => {
    if (loading) return;
    if (!tokenFromUrl) {
      setStatus("error");
      setError(t("channelBind.missingToken"));
      return;
    }
    if (!user) {
      try {
        sessionStorage.setItem(PENDING_BIND_TOKEN_KEY, tokenFromUrl);
      } catch {
        // Ignore storage failures (private mode, sandboxed iframe).
      }
      return;
    }
    if (redeemedTokenRef.current === tokenFromUrl) return;
    redeemedTokenRef.current = tokenFromUrl;

    setStatus("redeeming");
    setError(null);
    void (async () => {
      try {
        const result = await api.redeemChannelBindToken(tokenFromUrl);
        try {
          sessionStorage.removeItem(PENDING_BIND_TOKEN_KEY);
        } catch {
          // Ignore storage failures.
        }
        setIdentity(result);
        setStatus("success");
        await refreshTeams();
      } catch (err) {
        setStatus("error");
        setError(err instanceof Error ? err.message : t("channelBind.error"));
      }
    })();
  }, [loading, user, tokenFromUrl, refreshTeams, t]);

  return (
    <div
      className="flex h-full items-center justify-center px-4"
      style={{ backgroundColor: "var(--bg-canvas)" }}
      data-testid="channel-bind-page"
    >
      <div
        className="w-full max-w-md rounded-2xl p-6"
        style={{
          backgroundColor: "var(--bg-surface)",
          border: "1px solid var(--border)",
          boxShadow: "0 12px 40px rgba(0,0,0,0.18)",
        }}
      >
        <div className="mb-4 flex items-center gap-3">
          <img src="./ovo-mark.png" alt="OpenOctopus" className="h-9 w-9 rounded-xl" />
          <div>
            <h1 className="text-base font-semibold" style={{ color: "var(--ink-primary)" }}>
              {t("channelBind.title")}
            </h1>
            <p className="text-xs" style={{ color: "var(--ink-muted)" }}>
              {t("app.tagline")}
            </p>
          </div>
        </div>

        {loading && (
          <p className="text-sm" style={{ color: "var(--ink-secondary)" }}>
            {t("common.loading")}
          </p>
        )}

        {!loading && !user && tokenFromUrl && (
          <div className="space-y-3" data-testid="channel-bind-auth-required">
            <p className="text-sm" style={{ color: "var(--ink-secondary)" }}>
              {t("channelBind.loginPrompt")}
            </p>
            <button
              type="button"
              data-testid="channel-bind-go-login"
              onClick={() => navigate("/login")}
              className="ovo-btn-primary w-full text-sm"
            >
              {t("channelBind.goLogin")}
            </button>
          </div>
        )}

        {!loading && user && status === "redeeming" && (
          <p className="text-sm" style={{ color: "var(--ink-secondary)" }} data-testid="channel-bind-loading">
            {t("channelBind.redeeming")}
          </p>
        )}

        {!loading && user && status === "success" && identity && (
          <div className="space-y-3" data-testid="channel-bind-success">
            <div
              className="ovo-panel p-3 text-sm"
              style={{ borderLeft: "3px solid var(--ok)", color: "var(--ink-primary)" }}
            >
              <div className="font-medium">{t("channelBind.successTitle")}</div>
              <div className="mt-1 text-xs" style={{ color: "var(--ink-secondary)" }}>
                {identity.display_name ? `${identity.display_name} · ` : ""}
                <span className="font-mono">{identity.external_id}</span>
              </div>
            </div>
            <button
              type="button"
              data-testid="channel-bind-go-chat"
              onClick={() => navigate("/chat")}
              className="ovo-btn-primary w-full text-sm"
            >
              {t("channelBind.goChat")}
            </button>
          </div>
        )}

        {!loading && status === "error" && (
          <div className="space-y-3" data-testid="channel-bind-error">
            <div
              className="ovo-panel p-3 text-sm"
              style={{ borderLeft: "3px solid var(--danger)", color: "var(--danger)" }}
            >
              {error ?? t("channelBind.error")}
            </div>
            <button
              type="button"
              onClick={() => navigate(user ? "/chat" : "/login")}
              className="ovo-btn w-full text-sm"
            >
              {user ? t("channelBind.goChat") : t("channelBind.goLogin")}
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
