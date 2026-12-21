/**
 * Public email verification page (Step 7): `/verify-email?token=...`.
 *
 * Verifies once on mount, then shows a clear success or error state with a
 * link back to the app. No auto-redirect on success — the reader decides.
 */

import { useEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";

import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import { IconCheck, IconWarning } from "../components/Icons";

export function VerifyEmailPage() {
  const { t } = useI18n();
  const [searchParams] = useSearchParams();
  const token = searchParams.get("token");
  const [state, setState] = useState<"verifying" | "ok" | "error">(
    token ? "verifying" : "error",
  );
  const startedRef = useRef(false);

  useEffect(() => {
    if (!token || startedRef.current) return;
    startedRef.current = true;
    let cancelled = false;
    const verify = async () => {
      try {
        await api.verifyEmail(token);
        if (!cancelled) setState("ok");
      } catch {
        if (!cancelled) setState("error");
      }
    };
    void verify();
    return () => {
      cancelled = true;
    };
  }, [token]);

  return (
    <div
      className="flex h-full items-center justify-center px-4"
      style={{ backgroundColor: "var(--bg-canvas)" }}
    >
      <div
        className="w-full max-w-sm rounded-2xl p-6 text-center"
        style={{
          backgroundColor: "var(--bg-surface)",
          border: "1px solid var(--border)",
          boxShadow: "0 12px 40px rgba(0,0,0,0.18)",
        }}
      >
        <img src="./ovo-mark.png" alt="OpenOctopus" className="mx-auto mb-4 h-10 w-10 rounded-xl" />

        {state === "verifying" && (
          <p data-testid="verify-email-verifying" className="text-sm" style={{ color: "var(--ink-secondary)" }}>
            {t("verify.title")}
          </p>
        )}

        {state === "ok" && (
          <div data-testid="verify-email-success">
            <IconCheck size={24} style={{ color: "var(--ok)" }} />
            <p className="mt-2 text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
              {t("verify.success")}
            </p>
          </div>
        )}

        {state === "error" && (
          <div data-testid="verify-email-error">
            <IconWarning size={24} style={{ color: "var(--warn)" }} />
            <p className="mt-2 text-sm" style={{ color: "var(--ink-secondary)" }}>
              {t("verify.error")}
            </p>
          </div>
        )}

        <a
          href="#/chat"
          data-testid="verify-email-back"
          className="ovo-btn-primary mt-5 no-underline"
        >
          {t("verify.back")}
        </a>
      </div>
    </div>
  );
}