/** Login / register page (bilingual, brand-marked). */

import { useState } from "react";

import { useI18n } from "../lib/i18n";
import { useAuth } from "../state/auth";

export function LoginPage() {
  const { t } = useI18n();
  const { login, register } = useAuth();
  const [mode, setMode] = useState<"login" | "register">("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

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

  return (
    <div className="flex h-full items-center justify-center bg-brand-50 px-4 dark:bg-slate-950">
      <div className="w-full max-w-96 rounded-2xl bg-white p-6 shadow-lg dark:bg-slate-900">
        <div className="mb-4 flex items-center gap-3">
          <img src="./ovo-mark.png" alt="OpenOctopus" className="h-10 w-10" />
          <div>
            <h1 className="text-lg font-bold text-slate-800 dark:text-slate-100">
              {mode === "login" ? t("auth.loginTitle") : t("auth.registerTitle")}
            </h1>
            <p className="text-xs text-slate-400">{t("app.tagline")}</p>
          </div>
        </div>

        <form
          className="space-y-3"
          onSubmit={(event) => {
            event.preventDefault();
            void submit();
          }}
        >
          <input
            data-testid="login-email"
            type="email"
            value={email}
            onChange={(event) => setEmail(event.target.value)}
            placeholder={t("auth.email")}
            className="w-full rounded-lg border border-slate-300 p-2 text-sm dark:border-slate-600 dark:bg-slate-800"
            required
          />
          <input
            data-testid="login-password"
            type="password"
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            placeholder={t("auth.password")}
            className="w-full rounded-lg border border-slate-300 p-2 text-sm dark:border-slate-600 dark:bg-slate-800"
            required
          />
          {mode === "register" && (
            <input
              data-testid="login-display-name"
              value={displayName}
              onChange={(event) => setDisplayName(event.target.value)}
              placeholder={t("auth.displayName")}
              className="w-full rounded-lg border border-slate-300 p-2 text-sm dark:border-slate-600 dark:bg-slate-800"
            />
          )}
          {error && <div className="text-xs text-rose-600">{error}</div>}
          <button
            type="submit"
            data-testid="login-submit"
            disabled={busy}
            className="w-full rounded-lg bg-brand-600 py-2 text-sm font-medium text-white hover:bg-brand-700 disabled:opacity-50"
          >
            {mode === "login" ? t("auth.login") : t("auth.register")}
          </button>
        </form>

        <button
          type="button"
          data-testid="login-mode-toggle"
          onClick={() => setMode(mode === "login" ? "register" : "login")}
          className="mt-3 w-full text-center text-xs text-brand-700 underline dark:text-brand-300"
        >
          {mode === "login" ? t("auth.noAccount") : t("auth.hasAccount")}
        </button>
      </div>
    </div>
  );
}