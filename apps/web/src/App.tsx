/**
 * App root: providers + routing.
 *
 * HashRouter (not BrowserRouter): the SAME build output must run both under
 * static hosting (ovo-server) and inside the Electron shell loaded from
 * `file://` — hash routing works identically in both worlds.
 */

import { HashRouter, Navigate, Route, Routes } from "react-router-dom";

import { Layout } from "./components/Layout";
import { I18nProvider } from "./lib/i18n";
import { ThemeProvider } from "./lib/theme";
import { AutomationsPage } from "./pages/AutomationsPage";
import { ChatPage } from "./pages/ChatPage";
import { DevicesPage } from "./pages/DevicesPage";
import { LoginPage } from "./pages/LoginPage";
import { McpPage } from "./pages/McpPage";
import { MemoryPage } from "./pages/MemoryPage";
import { ObservabilityPage } from "./pages/ObservabilityPage";
import { SettingsPage } from "./pages/SettingsPage";
import { WorkspacePage } from "./pages/WorkspacePage";
import { AuthProvider, useAuth } from "./state/auth";
import { ChatProvider } from "./state/chat";
import { TeamsProvider, useTeams } from "./state/teams";

function ProtectedShell() {
  const { user, loading } = useAuth();
  const { activeTeam } = useTeams();

  if (loading) {
    return <div className="flex h-full items-center justify-center text-sm text-slate-400">…</div>;
  }
  if (!user) return <Navigate to="/login" replace />;

  return (
    <ChatProvider teamId={activeTeam?.id ?? null}>
      <Layout>
        <Routes>
          <Route path="/chat" element={<ChatPage />} />
          <Route path="/devices" element={<DevicesPage />} />
          <Route path="/workspace" element={<WorkspacePage />} />
          <Route path="/mcp" element={<McpPage />} />
          <Route path="/automations" element={<AutomationsPage />} />
          <Route path="/memory" element={<MemoryPage />} />
          <Route path="/observability" element={<ObservabilityPage />} />
          <Route path="/settings" element={<SettingsPage />} />
          <Route path="*" element={<Navigate to="/chat" replace />} />
        </Routes>
      </Layout>
    </ChatProvider>
  );
}

function LoginGate() {
  const { user, loading } = useAuth();
  if (loading) {
    return <div className="flex h-full items-center justify-center text-sm text-slate-400">…</div>;
  }
  if (user) return <Navigate to="/chat" replace />;
  return <LoginPage />;
}

export default function App() {
  return (
    <ThemeProvider>
      <I18nProvider>
        <AuthProvider>
          <TeamsProvider>
            <HashRouter>
              <Routes>
                <Route path="/login" element={<LoginGate />} />
                <Route path="/*" element={<ProtectedShell />} />
              </Routes>
            </HashRouter>
          </TeamsProvider>
        </AuthProvider>
      </I18nProvider>
    </ThemeProvider>
  );
}