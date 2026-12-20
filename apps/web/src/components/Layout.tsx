/**
 * Application shell: left navigation, top bar with the Team Switcher, the
 * live device indicator, theme + language toggles and sign-out. The octopus
 * mark (assets/ovo-mark.png) is the single brand asset everywhere.
 */

import { NavLink, useNavigate } from "react-router-dom";

import { CoBrowserControls } from "./CoBrowserControls";
import { useI18n } from "../lib/i18n";
import { useTheme } from "../lib/theme";
import { useAuth } from "../state/auth";
import { useChat } from "../state/chat";
import { DeviceStatus } from "./DeviceStatus";
import { TeamSwitcher } from "./TeamSwitcher";

const NAV_ITEMS: Array<{ to: string; labelKey: string; end?: boolean }> = [
  { to: "/chat", labelKey: "nav.chat", end: true },
  { to: "/devices", labelKey: "nav.devices" },
  { to: "/workspace", labelKey: "nav.workspace" },
  { to: "/mcp", labelKey: "nav.mcp" },
  { to: "/automations", labelKey: "nav.automations" },
  { to: "/memory", labelKey: "nav.memory" },
  { to: "/observability", labelKey: "nav.observability" },
  { to: "/settings", labelKey: "nav.settings" },
];

export function Layout({ children }: { children: React.ReactNode }) {
  const { t, locale, setLocale } = useI18n();
  const { theme, toggleTheme } = useTheme();
  const { user, logout } = useAuth();
  const { devices } = useChat();
  const navigate = useNavigate();

  return (
    <div className="flex h-full" data-testid="app-layout">
      <aside className="flex w-56 flex-col border-r border-slate-200 bg-white dark:border-slate-700 dark:bg-slate-900">
        <div className="flex items-center gap-2 px-4 py-4">
          <img src="./ovo-mark.png" alt="OpenOctopus" className="h-8 w-8" />
          <div>
            <div className="text-sm font-bold text-slate-800 dark:text-slate-100">
              {t("app.name")}
            </div>
            <div className="text-[10px] text-slate-400">{t("app.tagline")}</div>
          </div>
        </div>
        <nav className="flex-1 space-y-1 px-2">
          {NAV_ITEMS.map((item) => (
            <NavLink
              key={item.to}
              to={item.to}
              end={item.end}
              className={({ isActive }) =>
                isActive
                  ? "block rounded-lg bg-brand-600 px-3 py-2 text-sm font-medium text-white"
                  : "block rounded-lg px-3 py-2 text-sm text-slate-600 hover:bg-slate-100 dark:text-slate-300 dark:hover:bg-slate-800"
              }
            >
              {t(item.labelKey)}
            </NavLink>
          ))}
        </nav>
        <div className="border-t border-slate-200 p-3 dark:border-slate-700">
          <div className="truncate text-xs text-slate-500" data-testid="current-user">
            {user?.display_name ?? user?.email}
          </div>
          <button
            type="button"
            data-testid="logout-button"
            onClick={() => {
              logout();
              navigate("/login");
            }}
            className="mt-1 text-xs text-rose-600 hover:underline"
          >
            {t("auth.logout")}
          </button>
        </div>
      </aside>

      <div className="flex min-w-0 flex-1 flex-col">
        <header className="flex items-center gap-3 border-b border-slate-200 bg-white px-4 py-2 dark:border-slate-700 dark:bg-slate-900">
          <TeamSwitcher />
          <div className="ml-auto flex items-center gap-2">
            <CoBrowserControls />
            <DeviceStatus devices={devices} />
            <button
              type="button"
              data-testid="theme-toggle"
              onClick={toggleTheme}
              className="rounded-lg bg-slate-100 px-2 py-1 text-xs text-slate-600 dark:bg-slate-800 dark:text-slate-300"
            >
              {theme === "dark" ? "☀️" : "🌙"}
            </button>
            <button
              type="button"
              data-testid="locale-toggle"
              onClick={() => setLocale(locale === "zh" ? "en" : "zh")}
              className="rounded-lg bg-slate-100 px-2 py-1 text-xs text-slate-600 dark:bg-slate-800 dark:text-slate-300"
            >
              {locale === "zh" ? "EN" : "中文"}
            </button>
          </div>
        </header>
        <main className="min-h-0 flex-1 overflow-hidden bg-brand-50 dark:bg-slate-950">
          {children}
        </main>
      </div>
    </div>
  );
}