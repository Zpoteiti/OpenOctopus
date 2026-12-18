import type { ReactNode } from 'react'
import { Navigate, Route, Routes } from 'react-router-dom'

import { AccountPage } from '../account/Account'
import { AdminSettingsPage, AdminUsersPage } from '../admin/Admin'
import { AutomationsPage } from '../automations/Automations'
import { AuthPage, RequireAdmin, RequireAuth } from '../auth/auth'
import { ForgotPasswordPage, ResetPasswordPage, VerifyEmailPage } from '../auth/EmailPages'
import { LinkPage } from '../auth/LinkPage'
import { OAuthCompletePage } from '../auth/OAuthCompletePage'
import { useAuthenticatedUser } from '../auth/context'
import { DeviceDetailPage, DeviceListPage } from '../devices/Devices'
import { ConnectionsPage } from '../connections/Connections'
import { ChatPage } from '../chat'
import { AdminChannelsPage, ChannelsPage } from '../channels/Channels'
import { AppShell } from '../layout/AppShell'
import { MemoryPage } from '../memory/MemoryPage'
import { ThemeProvider } from '../theme/ThemeToggle'
import { AdminUserUsagePage, MyUsagePage } from '../usage/UsagePage'
import { WorkspacePage } from '../workspace/WorkspacePage'

export function AppRoutes(): ReactNode {
  return (
    <ThemeProvider>
      <Routes>
        <Route path="/login" element={<AuthPage mode="login" />} />
        <Route path="/register" element={<AuthPage mode="register" />} />
        <Route path="/forgot-password" element={<ForgotPasswordPage />} />
        <Route path="/reset-password" element={<ResetPasswordPage />} />
        <Route path="/verify-email" element={<VerifyEmailPage />} />
        <Route path="/link" element={<LinkPage />} />
        <Route path="/oauth/complete" element={<OAuthCompletePage />} />
        <Route element={<RequireAuth />}>
          <Route element={<AppShell />}>
            <Route index element={<Navigate to="/chat" replace />} />
            <Route path="/chat" element={<ChatPage />} />
            <Route path="/chat/:sessionId" element={<ChatPage />} />
            <Route path="/workspace" element={<WorkspacePage />} />
            <Route path="/memory" element={<MemoryPage />} />
            <Route path="/usage" element={<MyUsagePage />} />
            <Route path="/workspace/:workspaceRef" element={<WorkspacePage />} />
            <Route path="/devices" element={<DeviceListPage />} />
            <Route path="/devices/:name" element={<DeviceDetailPage />} />
            <Route path="/connections" element={<ConnectionsPage />} />
            <Route path="/plugins" element={<ConnectionsPage />} />
            <Route path="/devices/:name/mcp" element={<ConnectionsPage initialSite="device" />} />
            <Route path="/automations" element={<AutomationsRoute />} />
            <Route path="/channels" element={<ChannelsPage />} />
            <Route path="/account" element={<AccountRoute />} />
            <Route element={<RequireAdmin />}>
              <Route path="/admin/settings" element={<AdminSettingsPage />} />
              <Route path="/admin/users" element={<AdminUsersPage />} />
              <Route path="/admin/users/:userId/usage" element={<AdminUserUsagePage />} />
              <Route path="/admin/mcp" element={<ConnectionsPage initialSite="server" />} />
              <Route path="/admin/channels" element={<AdminChannelsPage />} />
            </Route>
          </Route>
        </Route>
        <Route path="*" element={<Navigate to="/chat" replace />} />
      </Routes>
    </ThemeProvider>
  )
}

function AccountRoute(): ReactNode {
  return <AccountPage user={useAuthenticatedUser()} />
}

function AutomationsRoute(): ReactNode {
  return <AutomationsPage user={useAuthenticatedUser()} />
}
