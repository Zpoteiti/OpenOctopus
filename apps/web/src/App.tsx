/**
 * App root: providers + routing.
 *
 * HashRouter (not BrowserRouter): the SAME build output must run both under
 * static hosting (ovo-server) and inside the Electron shell loaded from
 * `file://` — hash routing works identically in both worlds.
 *
 * Step 7 adds PUBLIC routes (no auth required): /forgot-password,
 * /reset-password, /verify-email and /oauth/complete.
 */

import { Suspense, lazy } from "react";
import { HashRouter, Navigate, Route, Routes } from "react-router-dom";

import { Layout } from "./components/Layout";
import { I18nProvider } from "./lib/i18n";
import { ThemeProvider } from "./lib/theme";
import { ChannelBindPage, PENDING_BIND_TOKEN_KEY } from "./pages/ChannelBindPage";
import { ChatPage } from "./pages/ChatPage";
import { LoginPage } from "./pages/LoginPage";
import { OAuthCompletePage } from "./pages/OAuthCompletePage";
import { ResetPasswordPage } from "./pages/ResetPasswordPage";
import { SetupWizardPage, POST_SIGNUP_SETUP_KEY } from "./pages/SetupWizardPage";
import { VerifyEmailPage } from "./pages/VerifyEmailPage";

const AutomationsPage = lazy(() =>
  import("./pages/AutomationsPage").then((m) => ({ default: m.AutomationsPage })),
);
const DevicesPage = lazy(() =>
  import("./pages/DevicesPage").then((m) => ({ default: m.DevicesPage })),
);
const McpPage = lazy(() => import("./pages/McpPage").then((m) => ({ default: m.McpPage })));
const MemoryPage = lazy(() =>
  import("./pages/MemoryPage").then((m) => ({ default: m.MemoryPage })),
);
const ObservabilityPage = lazy(() =>
  import("./pages/ObservabilityPage").then((m) => ({ default: m.ObservabilityPage })),
);
const OrganizationsPage = lazy(() =>
  import("./pages/OrganizationsPage").then((m) => ({ default: m.OrganizationsPage })),
);
const SettingsPage = lazy(() =>
  import("./pages/SettingsPage").then((m) => ({ default: m.SettingsPage })),
);
const WorkspacePage = lazy(() =>
  import("./pages/WorkspacePage").then((m) => ({ default: m.WorkspacePage })),
);
import { AuthProvider, useAuth } from "./state/auth";
import { ChatProvider } from "./state/chat";
import { TeamsProvider, useTeams } from "./state/teams";

function LoadingShell() {
  return (
    <div
      className="flex h-full items-center justify-center text-sm"
      style={{ backgroundColor: "var(--bg-canvas)", color: "var(--ink-muted)" }}
    >
      …
    </div>
  );
}

function ProtectedShell() {
  const { user, loading } = useAuth();
  const { activeTeam } = useTeams();

  if (loading) return <LoadingShell />;
  if (!user) return <Navigate to="/login" replace />;

  return (
    <ChatProvider teamId={activeTeam?.id ?? null}>
      <Layout>
        <Suspense fallback={<LoadingShell />}>
          <Routes>
            <Route path="/chat" element={<ChatPage />} />
            <Route path="/devices" element={<DevicesPage />} />
            <Route path="/workspace" element={<WorkspacePage />} />
            <Route path="/mcp" element={<McpPage />} />
            <Route path="/organizations" element={<OrganizationsPage />} />
            <Route path="/automations" element={<AutomationsPage />} />
            <Route path="/memory" element={<MemoryPage />} />
            <Route path="/observability" element={<ObservabilityPage />} />
            <Route path="/settings" element={<SettingsPage />} />
            <Route path="*" element={<Navigate to="/chat" replace />} />
          </Routes>
        </Suspense>
      </Layout>
    </ChatProvider>
  );
}

function SetupGate() {
  const { user, loading } = useAuth();
  if (loading) return <LoadingShell />;
  if (!user) return <Navigate to="/login" replace />;
  return <SetupWizardPage />;
}

function LoginGate() {
  const { user, loading } = useAuth();
  if (loading) return <LoadingShell />;
  if (user) {
    try {
      const pending = sessionStorage.getItem(PENDING_BIND_TOKEN_KEY);
      if (pending) {
        return <Navigate to={`/channels/bind?token=${encodeURIComponent(pending)}`} replace />;
      }
      if (sessionStorage.getItem(POST_SIGNUP_SETUP_KEY)) {
        return <Navigate to="/setup" replace />;
      }
    } catch {
      // Ignore storage access failures.
    }
    return <Navigate to="/chat" replace />;
  }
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
                <Route path="/forgot-password" element={<ResetPasswordPage />} />
                <Route path="/reset-password" element={<ResetPasswordPage />} />
                <Route path="/verify-email" element={<VerifyEmailPage />} />
                <Route path="/oauth/complete" element={<OAuthCompletePage />} />
                <Route path="/channels/bind" element={<ChannelBindPage />} />
                <Route path="/setup" element={<SetupGate />} />
                <Route path="/*" element={<ProtectedShell />} />
              </Routes>
            </HashRouter>
          </TeamsProvider>
        </AuthProvider>
      </I18nProvider>
    </ThemeProvider>
  );
}