/**
 * Post-signup 2-step setup wizard (`/#/setup`).
 *
 * Step 1: Join an organization via invite code? (checks whether the org has
 * shared models available right after joining).
 * Step 2: Configure your first AI model via the chat-only ModelProviderPanel.
 *
 * Calm, centered card layout without the app sidebar. The wizard marker in
 * `sessionStorage` is set synchronously by `AuthProvider.register` so
 * `LoginGate` routes newly registered users here on first render.
 */

import { useCallback, useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";

import { ModelProviderPanel } from "../components/ModelProviderPanel";
import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import { POST_SIGNUP_SETUP_KEY } from "../lib/sessionKeys";
import type { Team } from "../lib/types";
import { useAuth } from "../state/auth";
import { useTeams } from "../state/teams";

export { POST_SIGNUP_SETUP_KEY };

export function SetupWizardPage() {
  const { t } = useI18n();
  const { user } = useAuth();
  const { joinTeam } = useTeams();
  const navigate = useNavigate();

  const [step, setStep] = useState<1 | 2>(1);
  const [inviteCode, setInviteCode] = useState("");
  const [joining, setJoining] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [joinedOrg, setJoinedOrg] = useState<Team | null>(null);
  const [orgHasModels, setOrgHasModels] = useState<boolean | null>(null);
  const [modelReady, setModelReady] = useState(false);

  const clearSetupAndGoChat = useCallback(() => {
    try {
      sessionStorage.removeItem(POST_SIGNUP_SETUP_KEY);
    } catch {
      // Ignore storage failures.
    }
    navigate("/chat", { replace: true });
  }, [navigate]);

  const checkModelReady = useCallback(async () => {
    try {
      const list = await api.listMyModelConnections();
      setModelReady(Array.isArray(list) && list.length > 0);
    } catch {
      // Non-fatal: keep the current readiness state.
    }
  }, []);

  useEffect(() => {
    if (step !== 2) return;
    void checkModelReady();
  }, [step, checkModelReady]);

  const handleJoin = async () => {
    const code = inviteCode.trim();
    if (!code) return;
    setJoining(true);
    setError(null);
    setJoinedOrg(null);
    setOrgHasModels(null);
    try {
      const joined = await joinTeam(code);
      let hasModels = false;
      try {
        const res = await api.getAvailableModels(joined.id);
        const supportsChat = (c: { model_capabilities?: string[] | null }) =>
          !Array.isArray(c.model_capabilities) ||
          c.model_capabilities.length === 0 ||
          c.model_capabilities.includes("chat");
        hasModels =
          (res?.org?.filter(supportsChat).length ?? 0) > 0 ||
          (res?.personal?.filter(supportsChat).length ?? 0) > 0;
      } catch {
        hasModels = false;
      }
      setJoinedOrg(joined);
      setOrgHasModels(hasModels);
    } catch (err) {
      setError(err instanceof Error ? err.message : t("setup.errorFallback"));
    } finally {
      setJoining(false);
    }
  };

  const handleModelChanged = async () => {
    await checkModelReady();
  };

  const displayName = (user?.display_name ?? "").trim();
  const greeting = displayName
    ? t("setup.greeting").replace("{name}", displayName)
    : t("setup.greetingFallback");

  return (
    <div
      className="flex min-h-full items-center justify-center px-4 py-10"
      style={{ backgroundColor: "var(--bg-canvas)" }}
      data-testid="setup-wizard"
    >
      <div
        className="w-full max-w-xl rounded-2xl p-6 sm:p-8"
        style={{
          backgroundColor: "var(--bg-surface)",
          border: "1px solid var(--border)",
          boxShadow: "0 12px 40px rgba(0,0,0,0.14)",
        }}
      >
        <div className="mb-5 flex items-center gap-3">
          <img src="./ovo-mark.png" alt="OpenOctopus" className="h-10 w-10 rounded-xl" />
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2">
              <h1
                className="truncate text-base font-semibold"
                style={{ color: "var(--ink-primary)" }}
              >
                {t("setup.title")}
              </h1>
              <span
                data-testid="setup-step-pill"
                className="ovo-badge shrink-0"
                style={{ fontSize: "10px", padding: "0.05rem 0.4rem" }}
              >
                {step === 1 ? t("setup.step1Pill") : t("setup.step2Pill")}
              </span>
            </div>
            <p className="mt-0.5 text-xs" style={{ color: "var(--ink-muted)" }}>
              {t("setup.subtitle")}
            </p>
          </div>
        </div>

        <p
          data-testid="setup-greeting"
          className="mb-5 text-sm"
          style={{ color: "var(--ink-secondary)" }}
        >
          {greeting}
        </p>

        {step === 1 && (
          <div data-testid="setup-step1" className="space-y-4">
            <div>
              <h2
                className="text-sm font-semibold"
                style={{ color: "var(--ink-primary)" }}
              >
                {t("setup.step1Title")}
              </h2>
              <p
                className="mt-1 text-xs leading-relaxed"
                style={{ color: "var(--ink-secondary)" }}
              >
                {t("setup.step1Body")}
              </p>
            </div>

            <form
              className="space-y-2"
              onSubmit={(event) => {
                event.preventDefault();
                void handleJoin();
              }}
            >
              <label htmlFor="setup-invite-code" className="ovo-label">
                {t("setup.inviteLabel")}
              </label>
              <div className="flex flex-wrap items-center gap-2">
                <input
                  id="setup-invite-code"
                  data-testid="setup-invite-code"
                  value={inviteCode}
                  onChange={(event) => setInviteCode(event.target.value)}
                  placeholder={t("setup.invitePlaceholder")}
                  autoComplete="off"
                  className="ovo-input min-w-0 flex-1"
                />
                <button
                  type="submit"
                  data-testid="setup-join-org"
                  disabled={joining || inviteCode.trim().length === 0}
                  className="ovo-btn-primary shrink-0 text-xs"
                >
                  {joining ? t("setup.joining") : t("setup.joinButton")}
                </button>
              </div>
            </form>

            {error && (
              <div
                role="alert"
                data-testid="setup-error"
                className="rounded-lg px-3 py-2 text-xs"
                style={{
                  backgroundColor: "var(--danger-soft)",
                  color: "var(--danger)",
                }}
              >
                {error}
              </div>
            )}

            {joinedOrg && orgHasModels === true && (
              <div
                data-testid="setup-org-ready"
                className="ovo-inset space-y-3 p-4"
              >
                <div>
                  <h3
                    className="text-sm font-semibold"
                    style={{ color: "var(--ink-primary)" }}
                  >
                    {t("setup.orgReadyTitle").replace("{name}", joinedOrg.name)}
                  </h3>
                  <p
                    className="mt-1 text-xs"
                    style={{ color: "var(--ink-secondary)" }}
                  >
                    {t("setup.orgReadyBody")}
                  </p>
                </div>
                <button
                  type="button"
                  data-testid="setup-enter-chat"
                  onClick={clearSetupAndGoChat}
                  className="ovo-btn-primary text-xs"
                >
                  {t("setup.orgReadyCta")}
                </button>
              </div>
            )}

            {joinedOrg && orgHasModels === false && (
              <div
                data-testid="setup-org-no-models"
                className="ovo-inset space-y-3 p-4"
              >
                <div>
                  <h3
                    className="text-sm font-semibold"
                    style={{ color: "var(--ink-primary)" }}
                  >
                    {t("setup.orgNoModelsTitle").replace("{name}", joinedOrg.name)}
                  </h3>
                  <p
                    className="mt-1 text-xs"
                    style={{ color: "var(--ink-secondary)" }}
                  >
                    {t("setup.orgNoModelsBody")}
                  </p>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <button
                    type="button"
                    data-testid="setup-org-go-step2"
                    onClick={() => setStep(2)}
                    className="ovo-btn-primary text-xs"
                  >
                    {t("setup.orgNoModelsGoStep2")}
                  </button>
                  <button
                    type="button"
                    data-testid="setup-org-enter-chat"
                    onClick={clearSetupAndGoChat}
                    className="ovo-btn text-xs"
                  >
                    {t("setup.orgNoModelsEnterChat")}
                  </button>
                </div>
              </div>
            )}

            <div className="flex flex-wrap items-center justify-between gap-2 pt-2">
              <button
                type="button"
                data-testid="setup-no-org"
                onClick={() => setStep(2)}
                className="ovo-btn text-xs"
              >
                {t("setup.noOrg")}
              </button>
              <button
                type="button"
                data-testid="setup-skip"
                onClick={clearSetupAndGoChat}
                className="ovo-btn-ghost text-xs"
              >
                {t("setup.skip")}
              </button>
            </div>
          </div>
        )}

        {step === 2 && (
          <div data-testid="setup-step2" className="space-y-4">
            <div>
              <h2
                className="text-sm font-semibold"
                style={{ color: "var(--ink-primary)" }}
              >
                {t("setup.step2Title")}
              </h2>
              <p
                className="mt-1 text-xs leading-relaxed"
                style={{ color: "var(--ink-secondary)" }}
              >
                {t("setup.step2Body")}
              </p>
            </div>

            <ModelProviderPanel
              scope="user"
              base="setup-personal"
              saveTestid="setup-model-save"
              chatOnly
              onChanged={handleModelChanged}
            />

            <div className="flex flex-wrap items-center gap-2 pt-2">
              <button
                type="button"
                data-testid="setup-back"
                onClick={() => setStep(1)}
                className="ovo-btn text-xs"
              >
                {t("setup.back")}
              </button>
              {modelReady && (
                <button
                  type="button"
                  data-testid="setup-finish"
                  onClick={clearSetupAndGoChat}
                  className="ovo-btn-primary text-xs"
                >
                  {t("setup.finish")}
                </button>
              )}
              <button
                type="button"
                data-testid="setup-skip-model"
                onClick={clearSetupAndGoChat}
                className="ovo-btn-ghost text-xs"
              >
                {t("setup.skipModel")}
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
