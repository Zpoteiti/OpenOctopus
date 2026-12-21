/**
 * Application shell (v2.1 unified collapsible sidebar + quiet topbar).
 *
 * - ONE sidebar across all pages: grouped navigation with inline SVG icons,
 *   a working desktop collapse/expand toggle (persisted in localStorage),
 *   and the user card pinned to the bottom (avatar + name -> Personal
 *   Settings, plus Sign out).
 * - The topbar carries the mobile hamburger, a clean page title, the
 *   co-browser strip and the Connected Devices popover pill (no TeamSwitcher).
 *
 * QA P1-6 (mobile): below the `md` breakpoint the navigation collapses into a
 * 390px-safe drawer opened by a hamburger button; the main column keeps
 * `min-w-0` so narrow viewports never overflow horizontally.
 */

import { useEffect, useState } from "react";
import { NavLink, useLocation, useNavigate } from "react-router-dom";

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
  IconMenu,
  IconMcp,
  IconMemory,
  IconOrganizations,
  IconUsage,
  IconWarning,
  IconWorkspace,
} from "./Icons";

const SIDEBAR_COLLAPSED_KEY = "ovo-sidebar-collapsed";

const NAV_PRIMARY: Array<{ to: string; labelKey: string; end?: boolean; icon: typeof IconChat }> = [
  { to: "/chat", labelKey: "nav.chat", end: true, icon: IconChat },
  { to: "/devices", labelKey: "nav.devices", icon: IconDevices },
  { to: "/workspace", labelKey: "nav.workspace", icon: IconWorkspace },
  { to: "/memory", labelKey: "nav.memory", icon: IconMemory },
];

const NAV_PLATFORM: Array<{ to: string; labelKey: string; end?: boolean; icon: typeof IconChat }> = [
  { to: "/mcp", labelKey: "nav.mcp", icon: IconMcp },
  { to: "/organizations", labelKey: "nav.organizations", icon: IconOrganizations },
  { to: "/automations", labelKey: "nav.automations", icon: IconAutomations },
  { to: "/observability", labelKey: "nav.observability", icon: IconUsage },
];

function navLinkClass(isActive: boolean): string {
  return [
    "flex items-center gap-2.5 rounded-lg px-3 py-2 text-[13px] font-medium no-underline transition-colors",
    isActive
      ? "text-[var(--ink-primary)]"
      : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]",
  ].join(" ");
}

/** Clean page title derived from the current route (topbar left side). */
function pageTitle(pathname: string, t: (key: string) => string): string {
  const map: Record<string, string> = {
    "/chat": t("nav.chat"),
    "/devices": t("nav.devices"),
    "/workspace": t("nav.workspace"),
    "/memory": t("nav.memory"),
    "/mcp": t("nav.mcp"),
    "/organizations": t("nav.organizations"),
    "/automations": t("nav.automations"),
    "/observability": t("nav.observability"),
    "/settings": t("nav.personalSettings"),
  };
  return map[pathname] ?? t("app.name");
}

export function Layout({ children }: { children: React.ReactNode }) {
  const { t } = useI18n();
  const { user, logout } = useAuth();
  const { devices } = useChat();
  const navigate = useNavigate();
  const location = useLocation();
  const [navOpen, setNavOpen] = useState(false);
  const [collapsed, setCollapsed] = useState<boolean>(() => {
    try {
      return localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === "1";
    } catch {
      return false;
    }
  });
  const [bannerDismissed, setBannerDismissed] = useState(false);
  const [emailEnabled, setEmailEnabled] = useState(false);
  const [resendState, setResendState] = useState<"idle" | "busy" | "sent">("idle");
  const [resendError, setResendError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      if (typeof api.getAuthCapabilities !== "function") return;
      try {
        const result = await api.getAuthCapabilities();
        if (!cancelled) setEmailEnabled(Boolean(result?.email_enabled));
      } catch {
        if (!cancelled) setEmailEnabled(false);
      }
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, []);

  // Persist the desktop collapse choice.
  useEffect(() => {
    try {
      localStorage.setItem(SIDEBAR_COLLAPSED_KEY, collapsed ? "1" : "0");
    } catch {
      // Non-fatal: the choice simply won't survive a reload.
    }
  }, [collapsed]);

  const showUnverifiedBanner =
    emailEnabled && Boolean(user) && user?.email_verified === false && !bannerDismissed;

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

  const renderNavGroup = (items: typeof NAV_PRIMARY, groupLabel: string, showDivider = false) => (
    <>
      {collapsed ? (
        showDivider ? (
          <hr
            className="my-2 border-0 border-t"
            style={{ borderColor: "var(--border)" }}
            aria-hidden="true"
          />
        ) : null
      ) : (
        <div
          className="px-2.5 pb-1 pt-2 text-[10.5px] font-semibold"
          style={{ color: "var(--ink-muted)" }}
        >
          {groupLabel}
        </div>
      )}
      {items.map((item) => (
        <NavLink
          key={item.to}
          to={item.to}
          end={item.end}
          onClick={() => setNavOpen(false)}
          title={t(item.labelKey)}
          className={({ isActive }) =>
            navLinkClass(isActive) + (collapsed ? " justify-center px-0" : "")
          }
          style={({ isActive }) =>
            isActive
              ? { backgroundColor: "var(--bg-subtle)", boxShadow: "inset 2px 0 0 var(--accent)" }
              : undefined
          }
        >
          <item.icon />
          {!collapsed && <span className="truncate">{t(item.labelKey)}</span>}
        </NavLink>
      ))}
    </>
  );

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
          "flex shrink-0 flex-col overflow-x-hidden md:static " +
          (navOpen
            ? "fixed inset-y-0 left-0 z-40 w-64 shadow-2xl"
            : collapsed
              ? "hidden w-14 md:flex"
              : "hidden w-60 md:flex")
        }
        style={{
          backgroundColor: "var(--bg-sidebar)",
          borderRight: "1px solid var(--border)",
        }}
      >
        {/* Brand + desktop collapse/expand toggle */}
        <div
          className={
            "flex items-center " +
            (collapsed ? "flex-col justify-center gap-2 px-1 py-3" : "gap-2.5 px-4 pb-3 pt-4")
          }
        >
          <img src="./ovo-mark.png" alt="OpenOctopus" className="h-8 w-8 shrink-0 rounded-lg" />
          {!collapsed && (
            <div className="min-w-0">
              <div className="truncate text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
                {t("app.name")}
              </div>
              <div className="truncate text-[10.5px]" style={{ color: "var(--ink-muted)" }}>
                {t("app.tagline")}
              </div>
            </div>
          )}
          <button
            type="button"
            data-testid="sidebar-collapse-toggle"
            aria-label={collapsed ? t("nav.expand") : t("nav.collapse")}
            title={collapsed ? t("nav.expand") : t("nav.collapse")}
            aria-expanded={!collapsed}
            onClick={() => setCollapsed((current) => !current)}
            className={"ovo-btn-ghost hidden md:inline-flex" + (collapsed ? "" : " ml-auto")}
            style={{ padding: "0.25rem 0.4rem" }}
          >
            <svg
              width="15"
              height="15"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth={1.75}
              strokeLinecap="round"
              strokeLinejoin="round"
              aria-hidden="true"
            >
              <rect x="3" y="4" width="18" height="16" rx="2" />
              <path d="M9 4v16" />
              {collapsed ? <path d="m14 10 3 2-3 2" /> : <path d="m15 10-3 2 3 2" />}
            </svg>
          </button>
        </div>

        <nav
          aria-label={t("nav.primary")}
          className="flex-1 space-y-0.5 overflow-y-auto px-2.5"
        >
          {renderNavGroup(NAV_PRIMARY, t("nav.group.daily"), false)}
          {!collapsed && <div className="pt-3" />}
          {renderNavGroup(NAV_PLATFORM, t("nav.group.platform"), true)}
        </nav>

        {/* Bottom pinned: user card -> Personal Settings, plus Sign out */}
        <div className="p-3" style={{ borderTop: "1px solid var(--border)" }}>
          <NavLink
            to="/settings"
            onClick={() => setNavOpen(false)}
            title={t("nav.personalSettings")}
            className={
              "flex items-center gap-2.5 rounded-lg p-1.5 no-underline transition-colors hover:bg-[var(--bg-subtle)]" +
              (collapsed ? " justify-center" : "")
            }
          >
            <span
              aria-hidden
              className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-xs font-semibold"
              style={{ backgroundColor: "var(--accent-soft)", color: "var(--accent-ink)" }}
            >
              {initials}
            </span>
            {!collapsed && (
              <span className="min-w-0">
                <span
                  className="block truncate text-xs font-medium"
                  data-testid="current-user"
                  style={{ color: "var(--ink-primary)" }}
                >
                  {user?.display_name ?? user?.email}
                </span>
                <span className="block truncate text-[10.5px]" style={{ color: "var(--ink-muted)" }}>
                  {t("nav.personalSettings")}
                </span>
              </span>
            )}
          </NavLink>
          <button
            type="button"
            data-testid="logout-button"
            onClick={() => {
              logout();
              navigate("/login");
            }}
            title={t("auth.logout")}
            className="ovo-btn-ghost mt-2 w-full text-xs"
            style={{ border: "1px solid var(--border)" }}
          >
            {collapsed ? "⏻" : t("auth.logout")}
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
          <h1
            className="min-w-0 truncate text-sm font-semibold"
            data-testid="page-title"
            style={{ color: "var(--ink-primary)" }}
          >
            {pageTitle(location.pathname, t)}
          </h1>
          <div className="ml-auto flex min-w-0 items-center gap-2">
            <CoBrowserControls />
            <DeviceStatus devices={devices} />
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