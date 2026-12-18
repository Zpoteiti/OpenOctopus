import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import i18n from '../i18n'
import { ThemeProvider } from '../theme/ThemeToggle'
import { AuthPage } from './auth'
import { AuthenticatedUserContext } from './context'
import { EmailVerificationBanner } from './EmailVerificationBanner'
import { ForgotPasswordPage, ResetPasswordPage, VerifyEmailPage } from './EmailPages'

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

function wrap(element: React.ReactNode, path = '/') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/forgot-password" element={element} />
          <Route path="/reset-password" element={element} />
          <Route path="/verify-email" element={element} />
          <Route path="*" element={element} />
        </Routes>
      </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  )
}

beforeEach(async () => {
  await i18n.changeLanguage('en')
})
afterEach(() => vi.unstubAllGlobals())

describe('email account flows', () => {
  it('submits a forgot-password request and shows the enumeration-safe notice', async () => {
    const requests: { url: string; body: unknown }[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      requests.push({ url: String(input), body: JSON.parse(String(init?.body)) })
      return json({ accepted: true }, 202)
    }))
    const user = userEvent.setup()
    wrap(<ForgotPasswordPage />)
    await user.type(screen.getByLabelText('Email'), 'user@test.com')
    await user.click(screen.getByRole('button', { name: 'Send reset link' }))
    await waitFor(() => expect(requests).toHaveLength(1))
    expect(requests[0]).toEqual({
      url: '/api/auth/forgot-password',
      body: { email: 'user@test.com' },
    })
    expect(await screen.findByText(/reset link is on its way/)).toBeInTheDocument()
  })

  it('validates matching passwords before resetting', async () => {
    const requests: { url: string; body: unknown }[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      requests.push({ url: String(input), body: JSON.parse(String(init?.body)) })
      return new Response(null, { status: 204 })
    }))
    const user = userEvent.setup()
    wrap(<ResetPasswordPage />, '/reset-password?token=reset-token')
    await user.type(screen.getByLabelText('New password'), 'newpassword')
    await user.type(screen.getByLabelText('Confirm password'), 'different')
    await user.click(screen.getByRole('button', { name: 'Reset password' }))
    expect(screen.getByText('Passwords do not match.')).toBeInTheDocument()
    expect(requests).toHaveLength(0)

    await user.clear(screen.getByLabelText('Confirm password'))
    await user.type(screen.getByLabelText('Confirm password'), 'newpassword')
    await user.click(screen.getByRole('button', { name: 'Reset password' }))
    await waitFor(() => expect(requests).toHaveLength(1))
    expect(requests[0]).toEqual({
      url: '/api/auth/reset-password',
      body: { token: 'reset-token', new_password: 'newpassword' },
    })
    expect(await screen.findByText(/password has been updated/)).toBeInTheDocument()
  })

  it('verifies the email token once on mount', async () => {
    const requests: { url: string; body: unknown }[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      requests.push({ url: String(input), body: JSON.parse(String(init?.body)) })
      return json({ accepted: true })
    }))
    wrap(<VerifyEmailPage />, '/verify-email?token=verify-token')
    await waitFor(() => expect(requests).toHaveLength(1))
    expect(requests[0]).toEqual({
      url: '/api/auth/verify-email',
      body: { token: 'verify-token' },
    })
    expect(await screen.findByText('Your email is verified.')).toBeInTheDocument()
  })

  it('offers the forgot-password link on login only when email is enabled', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = String(input)
      if (url === '/api/me') return json({ code: 'auth_unauthorized', message: 'Sign in' }, 401)
      if (url === '/api/auth/oauth-providers') {
        return json({ discord: false, slack: false, email_enabled: true, require_email_verification: false })
      }
      return json({})
    }))
    wrap(<AuthPage mode="login" />)
    expect(await screen.findByRole('link', { name: 'Forgot password?' })).toBeInTheDocument()
  })

  it('offers anonymous resend when login is blocked by unverified email', async () => {
    const requests: { url: string; body: unknown }[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = String(input)
      if (url === '/api/me') return json({ code: 'auth_unauthorized', message: 'Sign in' }, 401)
      if (url === '/api/auth/oauth-providers') {
        return json({ discord: false, slack: false, email_enabled: true, require_email_verification: true })
      }
      if (url === '/api/auth/login') {
        return json({ code: 'auth_email_unverified', message: 'Verify your email before signing in' }, 403)
      }
      if (url === '/api/auth/resend-verification') {
        requests.push({ url, body: JSON.parse(String(init?.body)) })
        return json({ accepted: true }, 202)
      }
      return json({})
    }))
    const user = userEvent.setup()
    wrap(<AuthPage mode="login" />)
    await user.type(screen.getByLabelText('Email'), 'user@test.com')
    await user.type(screen.getByLabelText('Password'), 'testpassword')
    await user.click(screen.getByRole('button', { name: 'Sign in' }))

    expect(await screen.findByText(/not verified yet/)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Resend email' }))
    await waitFor(() => expect(requests).toEqual([{
      url: '/api/auth/resend-verification',
      body: { email: 'user@test.com' },
    }]))
    expect(await screen.findByText('Verification email sent.')).toBeInTheDocument()
    expect(screen.getByText(/Resend in \d+s/)).toBeInTheDocument()
  })

  it('offers resend on the register completion panel', async () => {
    const requests: { url: string; body: unknown }[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = String(input)
      if (url === '/api/me') return json({ code: 'auth_unauthorized', message: 'Sign in' }, 401)
      if (url === '/api/auth/oauth-providers') {
        return json({ discord: false, slack: false, email_enabled: true, require_email_verification: true })
      }
      if (url === '/api/auth/register') {
        return json({
          jwt: '',
          user: { id: 'u1', email: 'new@test.com', name: 'New', timezone: 'UTC', is_admin: false, email_verified: false, created_at: '' },
        })
      }
      if (url === '/api/auth/resend-verification') {
        requests.push({ url, body: JSON.parse(String(init?.body)) })
        return json({ accepted: true }, 202)
      }
      return json({})
    }))
    const user = userEvent.setup()
    wrap(<AuthPage mode="register" />)
    await user.type(screen.getByLabelText('Name'), 'New')
    await user.type(screen.getByLabelText('Email'), 'new@test.com')
    await user.type(screen.getByLabelText('Password'), 'testpassword')
    await user.click(screen.getByRole('button', { name: 'Create account' }))

    expect(await screen.findByText(/Check your inbox/)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Resend email' }))
    await waitFor(() => expect(requests).toEqual([{
      url: '/api/auth/resend-verification',
      body: { email: 'new@test.com' },
    }]))
    expect(await screen.findByText('Verification email sent.')).toBeInTheDocument()
  })

  it('renders a resend banner for unverified users when email is enabled', async () => {
    const requests: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = String(input)
      if (url === '/api/auth/oauth-providers') {
        return json({ discord: false, slack: false, email_enabled: true, require_email_verification: false })
      }
      requests.push(url)
      return json({ accepted: true }, 202)
    }))
    const user = userEvent.setup()
    wrap(
      <AuthenticatedUserContext.Provider value={{ id: 'u1', email: 'user@test.com', name: 'User', timezone: 'UTC', is_admin: false, email_verified: false, created_at: '' }}>
        <EmailVerificationBanner />
      </AuthenticatedUserContext.Provider>,
    )
    expect(await screen.findByText(/Verify user@test.com/)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Resend email' }))
    await waitFor(() => expect(requests).toEqual(['/api/auth/resend-verification']))
    expect(await screen.findByText('Verification email sent.')).toBeInTheDocument()
    expect(screen.getByText(/Resend in \d+s/)).toBeInTheDocument()
  })
})
