/**
 * Application shell (Abyssal Slate sidebar + quiet topbar).
 *
 * - Grouped navigation with inline SVG icons (no emoji chrome).
 * - Theme & language live in Settings → Preferences, NOT the topbar.
 * - The device pill is a link to /devices; the email-verification banner
 *   sits right under the topbar while `user.email_verified === false`.
 *
 * QA P1-6 (mobile): below the `md` breakpoint the navigation collapses into a
 * 390px-safe drawer opened by a hamburger button; the main column keeps
 * `min-w-0` so narrow viewports never overflow horizontally.
 */

import { useState } from "react";
import { NavLink, useNavigate } from "react-router-dom";

import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import { useAuth } from "../state/auth";
import { useChat } from "../state/chat";
import { CoBrowserControls } from "./CoBrowserControls";
import { DeviceStatus } from "./DeviceStatus";
import {
  IconAutomations,
  IconChat,
  IconClose,
  IconDevices,
  IconMcp,
  IconMemory,
  IconMenu,
  IconSettings,
  IconUsage,
  IconWarning,
  IconWorkspace,
} from "./Icons";
import { TeamSwitcher } from "./TeamSwitcher";

const NAV_PRIMARY: Array<{ to: string; labelKey: string; end?: boolean; icon: typeof IconChat }> = [
  { to: "/chat", labelKey: "nav.chat", end: true, icon: IconChat },
  { to: "/devices", labelKey: "nav.devices", icon: IconDevices },
  { to: "/workspace", labelKey: "nav.workspace", icon: IconWorkspace },
  { to: "/memory", labelKey: "nav.memory", icon: IconMemory },
];

const NAV_PLATFORM: Array<{ to: string; labelKey: string; end?: boolean; icon: typeof IconChat }> = [
  { to: "/mcp", labelKey: "nav.mcp", icon: IconMcp },
  { to: "/automations", labelKey: "nav.automations", icon: IconAutomations },
  { to: "/observability", labelKey: "nav.observability", icon: IconUsage },
  { to: "/settings", labelKey: "nav.settings", icon: IconSettings },
];

function navLinkClass(isActive: boolean): string {
  return [
    "flex items-center gap-2.5 rounded-lg px-3 py-2 text-[13px] font-medium no-underline transition-colors",
    isActive
      ? "text-[var(--ink-primary)]"
      : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]",
  ].join(" ");
}

export function Layout({ children }: { children: React.ReactNode }) {
  const { t } = useI18n();
  const { user, logout } = useAuth();
  const { devices } = useChat();
  const navigate = useNavigate();
  const [navOpen, setNavOpen] = useState(false);
  const [bannerDismissed, setBannerDismissed] = useState(false);
  const [resendState, setResendState] = useState<"idle" | "busy" | "sent">("idle");
  const [resendError, setResendError] = useState<string | null>(null);

  const showUnverifiedBanner =
    Boolean(user) && user?.email_verified === false && !bannerDismissed;

  const resendVerification = async () => {
    setResendState("busy");
    setResendError(null);
    try {
      await api.resendVerification();
      setResendState("sent");
    } catch (err) {
      setResendState("idle");
      setResendError(err instanceof Error ? err.message : String(err));
    }
  };

  const initials = (user?.display_name ?? user?.email ?? "?")
    .trim()
    .slice(0, 1)
    .toUpperCase();

  return (
    <div className="flex h-full min-w-0" data-testid="app-layout">
      {/* Mobile drawer backdrop (QA P1-6) */}
      {navOpen && (
        <div
          className="fixed inset-0 z-30 bg-black/45 md:hidden"
          data-testid="nav-backdrop"
          onClick={() => setNavOpen(false)}
        />
      )}
      <aside
        className={
          "flex w-60 shrink-0 flex-col md:static " +
          (navOpen ? "fixed inset-y-0 left-0 z-40 w-64 shadow-2xl" : "hidden md:flex")
        }
        style={{
          backgroundColor: "var(--bg-sidebar)",
          borderRight: "1px solid var(--border)",
        }}
      >
        <div className="flex items-center gap-2.5 px-4 pb-3 pt-4">
          <img src="./ovo-mark.png" alt="OpenOctopus" className="h-8 w-8 rounded-lg" />
          <div className="min-w-0">
            <div className="truncate text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
              {t("app.name")}
            </div>
            <div className="truncate text-[10.5px]" style={{ color: "var(--ink-muted)" }}>
              {t("app.tagline")}
            </div>
          </div>
        </div>

        <nav
          aria-label={t("nav.primary")}
          className="flex-1 space-y-0.5 overflow-y-auto px-2.5"
        >
          <div
            className="px-2.5 pb-1 pt-2 text-[10.5px] font-semibold"
            style={{ color: "var(--ink-muted)" }}
          >
            {t("nav.group.daily")}
          </div>
          {NAV_PRIMARY.map((item) => (
            <NavLink
              key={item.to}
              to={item.to}
              end={item.end}
              onClick={() => setNavOpen(false)}
              className={({ isActive }) => navLinkClass(isActive)}
              style={({ isActive }) =>
                isActive
                  ? { backgroundColor: "var(--bg-subtle)", boxShadow: "inset 2px 0 0 var(--accent)" }
                  : undefined
              }
            >
              <item.icon />
              {t(item.labelKey)}
            </NavLink>
          ))}
          <div
            className="px-2.5 pb-1 pt-4 text-[10.5px] font-semibold"
            style={{ color: "var(--ink-muted)" }}
          >
            {t("nav.group.platform")}
          </div>
          {NAV_PLATFORM.map((item) => (
            <NavLink
              key={item.to}
              to={item.to}
              onClick={() => setNavOpen(false)}
              className={({ isActive }) => navLinkClass(isActive)}
              style={({ isActive }) =>
                isActive
                  ? { backgroundColor: "var(--bg-subtle)", boxShadow: "inset 2px 0 0 var(--accent)" }
                  : undefined
              }
            >
              <item.icon />
              {t(item.labelKey)}
            </NavLink>
          ))}
        </nav>

        {/* User profile card + sign-out */}
        <div className="p-3" style={{ borderTop: "1px solid var(--border)" }}>
          <div className="flex items-center gap-2.5">
            <span
              aria-hidden
              className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-xs font-semibold"
              style={{ backgroundColor: "var(--accent-soft)", color: "var(--accent-ink)" }}
            >
              {initials}
            </span>
            <div className="min-w-0">
              <div
                className="truncate text-xs font-medium"
                data-testid="current-user"
                style={{ color: "var(--ink-primary)" }}
              >
                {user?.display_name ?? user?.email}
              </div>
              <div className="truncate text-[10.5px]" style={{ color: "var(--ink-muted)" }}>
                {user?.email}
              </div>
            </div>
          </div>
          <button
            type="button"
            data-testid="logout-button"
            onClick={() => {
              logout();
              navigate("/login");
            }}
            className="ovo-btn-ghost mt-2 w-full text-xs"
            style={{ border: "1px solid var(--border)" }}
          >
            {t("auth.logout")}
          </button>
        </div>
      </aside>

      <div className="flex min-w-0 flex-1 flex-col">
        <header
          className="flex items-center gap-2 px-3 py-2 sm:gap-3 sm:px-4"
          style={{
            backgroundColor: "var(--bg-canvas)",
            borderBottom: "1px solid var(--border)",
          }}
        >
          {/* Hamburger (QA P1-6): opens the navigation drawer below md. */}
          <button
            type="button"
            data-testid="mobile-nav-toggle"
            aria-label={t("nav.menu")}
            onClick={() => setNavOpen((current) => !current)}
            className="ovo-btn-ghost md:hidden"
            style={{ border: "1px solid var(--border)" }}
          >
            <IconMenu />
          </button>
          <TeamSwitcher />
          <div className="ml-auto flex min-w-0 items-center gap-2">
            <CoBrowserControls />
            <div className="hidden sm:block">
              <DeviceStatus devices={devices} />
            </div>
          </div>
        </header>

        {showUnverifiedBanner && (
          <div
            role="status"
            data-testid="email-unverified-banner"
            className="flex flex-wrap items-center gap-2 px-4 py-2 text-xs"
            style={{
              backgroundColor: "var(--warn-soft)",
              borderBottom: "1px solid var(--border)",
              color: "var(--ink-secondary)",
            }}
          >
            <IconWarning size={15} style={{ color: "var(--warn)" }} />
            <span className="min-w-0 flex-1">{t("email.unverifiedBanner")}</span>
            {resendState !== "sent" && (
              <button
                type="button"
                data-testid="email-resend-button"
                disabled={resendState === "busy"}
                onClick={() => void resendVerification()}
                className="ovo-btn text-xs"
                style={{ padding: "0.2rem 0.6rem" }}
              >
                {t("email.resend")}
              </button>
            )}
            {resendState === "sent" && (
              <span data-testid="email-resend-status" style={{ color: "var(--ok)" }}>
                {t("email.resendSent")}
              </span>
            )}
            {resendError && (
              <span data-testid="email-resend-status" style={{ color: "var(--danger)" }}>
                {resendError}
              </span>
            )}
            <button
              type="button"
              data-testid="email-banner-dismiss"
              aria-label={t("common.close")}
              onClick={() => setBannerDismissed(true)}
              className="ovo-btn-ghost"
              style={{ padding: "0.2rem 0.4rem" }}
            >
              <IconClose size={14} />
            </button>
          </div>
        )}

        <main className="min-h-0 min-w-0 flex-1 overflow-hidden" style={{ backgroundColor: "var(--bg-canvas)" }}>
          {children}
        </main>
      </div>
    </div>
  );
}