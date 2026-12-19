import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import i18n from '../i18n'
import { ThemeProvider } from '../theme/ThemeToggle'
import { AccountPage } from './Account'

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

beforeEach(async () => {
  await i18n.changeLanguage('en')
})

describe('AccountPage', () => {
  it('requires an explicit choice and save before persisting the detected timezone', async () => {
    const originalResolvedOptions = Intl.DateTimeFormat.prototype.resolvedOptions
    vi.spyOn(Intl.DateTimeFormat.prototype, 'resolvedOptions').mockImplementation(function () {
      return { ...originalResolvedOptions.call(this), timeZone: 'Asia/Shanghai' }
    })
    const patches: unknown[] = []
    vi.stubGlobal('fetch', vi.fn(async (_input: string | URL | Request, init?: RequestInit) => {
      patches.push(JSON.parse(String(init?.body)))
      return json({ id: 'u1', email: 'user@example.com', name: 'User', is_admin: false, email_verified: true, timezone: 'Asia/Shanghai', created_at: '2026-08-26T12:00:00Z' })
    }))
    const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    render(
      <QueryClientProvider client={client}>
        <ThemeProvider>
          <MemoryRouter>
            <AccountPage user={{ id: 'u1', email: 'user@example.com', name: 'User', is_admin: false, email_verified: true, timezone: 'UTC', created_at: '2026-08-26T12:00:00Z' }} />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    )
    const actor = userEvent.setup()

    expect(screen.getByLabelText('Timezone')).toHaveValue('UTC')
    await actor.click(screen.getByRole('button', { name: 'Use detected timezone: Asia/Shanghai' }))
    expect(screen.getByLabelText('Timezone')).toHaveValue('Asia/Shanghai')
    expect(patches).toHaveLength(0)
    await actor.click(screen.getByRole('button', { name: 'Save timezone' }))
    await waitFor(() => expect(patches).toEqual([{ timezone: 'Asia/Shanghai' }]))
  })

  it('links directly to the personal SOUL and MEMORY files and renders linked chat accounts', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/me/identities' && !init?.method) {
        return json([{
          platform: 'discord',
          platform_user_id: 'disc-123',
          platform_username: 'alice',
          dm_chat_id: 'dm-123',
          linked_at: '2026-12-12T00:00:00Z',
        }])
      }
      if (url === '/api/channels') {
        return json([{
          channel: 'slack',
          configured: true,
          state: 'ready',
          can_manage: false,
          bot: null,
          credential_hint: 'Configured',
          oauth_configured: true,
          last_error: null,
        }])
      }
      if (url === '/api/tokens') {
        return json({ items: [] })
      }
      if (url.startsWith('/api/audit/self')) {
        return json({ items: [], next_offset: null })
      }
      if (url === '/api/me/identities/discord' && init?.method === 'DELETE') {
        return new Response(null, { status: 204 })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    const { container } = render(
      <QueryClientProvider client={client}>
        <ThemeProvider>
          <MemoryRouter>
            <AccountPage user={{ id: 'u1', email: 'user@example.com', name: 'User', is_admin: false, email_verified: true, timezone: 'UTC', created_at: '2026-08-26T12:00:00Z' }} />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    )

    expect(screen.getByRole('link', { name: 'Edit SOUL.md' })).toHaveAttribute('href', '/workspace?path=SOUL.md')
    expect(screen.getByRole('link', { name: 'Edit memory' })).toHaveAttribute('href', '/memory')
    expect(container.querySelector('.settings-stack')?.querySelectorAll(':scope > .card')).toHaveLength(8)
    expect(await screen.findByText('alice')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Connect Slack' })).toHaveAttribute(
      'href',
      '/api/channels/slack/oauth/start?redirect_path=%2Faccount',
    )
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Unlink Discord' }))
    expect(await screen.findByText('No external chat accounts linked yet.')).toBeInTheDocument()
  })

  it('updates only submitted profile fields', async () => {
    const patches: unknown[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/me' && init?.method === 'PATCH') {
        patches.push(JSON.parse(String(init.body)))
        return json({ id: 'u1', email: 'user@example.com', name: 'New Name', is_admin: false, email_verified: true, created_at: '2026-08-26T12:00:00Z' })
      }
      if (url === '/api/tokens') {
        return json({ items: [] })
      }
      if (url.startsWith('/api/audit/self')) {
        return json({ items: [], next_offset: null })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    render(
      <QueryClientProvider client={client}>
        <ThemeProvider>
          <MemoryRouter>
            <AccountPage user={{ id: 'u1', email: 'user@example.com', name: 'Old Name', is_admin: false, email_verified: true, timezone: 'UTC', created_at: '2026-08-26T12:00:00Z' }} />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    )

    const user = userEvent.setup()
    await user.clear(screen.getByLabelText('Name'))
    await user.type(screen.getByLabelText('Name'), 'New Name')
    await user.click(screen.getByRole('button', { name: 'Save profile' }))
    await waitFor(() => expect(patches).toEqual([{ name: 'New Name', email: 'user@example.com' }]))
  })

  it('preserves password whitespace and clears the secret after a successful update', async () => {
    const patches: unknown[] = []
    vi.stubGlobal('fetch', vi.fn(async (_input: string | URL | Request, init?: RequestInit) => {
      patches.push(JSON.parse(String(init?.body)))
      return json({ id: 'u1', email: 'user@example.com', name: 'User', is_admin: false, email_verified: true, created_at: '2026-08-26T12:00:00Z' })
    }))
    const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    render(
      <QueryClientProvider client={client}>
        <ThemeProvider>
          <MemoryRouter>
            <AccountPage user={{ id: 'u1', email: 'user@example.com', name: 'User', is_admin: false, email_verified: true, timezone: 'UTC', created_at: '2026-08-26T12:00:00Z' }} />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    )

    const user = userEvent.setup()
    const password = screen.getByLabelText('New password')
    await user.type(password, ' pass word ')
    await user.click(screen.getByRole('button', { name: 'Save profile' }))

    await waitFor(() => expect(patches).toEqual([{
      name: 'User',
      email: 'user@example.com',
      password: ' pass word ',
    }]))
    expect(password).toHaveValue('')
  })

  it('creates a PAT and shows the one-time token with a copyable ovo login command', async () => {
    const posts: unknown[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/me/identities' && !init?.method) return json([])
      if (url === '/api/channels') return json([])
      if (url === '/api/tokens' && !init?.method) return json({ items: [] })
      if (url === '/api/tokens' && init?.method === 'POST') {
        posts.push(JSON.parse(String(init.body)))
        return json(
          {
            id: 't1',
            name: 'laptop',
            token_prefix: 'ovo_pat_ab12',
            scopes: ['read'],
            status: 'active',
            last_used_at: null,
            expires_at: null,
            revoked_at: null,
            created_at: '2026-01-01T00:00:00Z',
            raw_token: 'ovo_pat_secret',
          },
          201,
        )
      }
      if (url.startsWith('/api/audit/self')) return json({ items: [], next_offset: null })
      throw new Error(`Unexpected request: ${url}`)
    }))
    const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    render(
      <QueryClientProvider client={client}>
        <ThemeProvider>
          <MemoryRouter>
            <AccountPage user={{ id: 'u1', email: 'user@example.com', name: 'User', is_admin: false, email_verified: true, timezone: 'UTC', created_at: '2026-08-26T12:00:00Z' }} />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    )

    const user = userEvent.setup()
    await user.type(screen.getByLabelText('Token name'), 'laptop')
    await user.click(screen.getByRole('button', { name: 'Create token' }))

    await waitFor(() => expect(posts).toEqual([{ name: 'laptop', scopes: ['read'] }]))
    expect(await screen.findByText('ovo_pat_secret')).toBeInTheDocument()
    expect(screen.getByText(/ovo auth login --url .* --token ovo_pat_secret/)).toBeInTheDocument()

    const writeText = vi
      .spyOn(navigator.clipboard, 'writeText')
      .mockResolvedValue(undefined)
    await user.click(screen.getByRole('button', { name: 'Copy ovo login command' }))
    await waitFor(() =>
      expect(writeText).toHaveBeenCalledWith(expect.stringContaining('--token ovo_pat_secret')),
    )
  })

  it('revokes an active token', async () => {
    const deletes: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/me/identities' && !init?.method) return json([])
      if (url === '/api/channels') return json([])
      if (url === '/api/tokens' && !init?.method) {
        return json({
          items: [
            {
              id: 't1',
              name: 'old laptop',
              token_prefix: 'ovo_pat_old1',
              scopes: ['read'],
              status: 'active',
              last_used_at: null,
              expires_at: null,
              revoked_at: null,
              created_at: '2026-01-01T00:00:00Z',
            },
          ],
        })
      }
      if (url.startsWith('/api/tokens/') && init?.method === 'DELETE') {
        deletes.push(url)
        return new Response(null, { status: 204 })
      }
      if (url.startsWith('/api/audit/self')) return json({ items: [], next_offset: null })
      throw new Error(`Unexpected request: ${url}`)
    }))
    const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    render(
      <QueryClientProvider client={client}>
        <ThemeProvider>
          <MemoryRouter>
            <AccountPage user={{ id: 'u1', email: 'user@example.com', name: 'User', is_admin: false, email_verified: true, timezone: 'UTC', created_at: '2026-08-26T12:00:00Z' }} />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    )

    expect(await screen.findByText('old laptop')).toBeInTheDocument()
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Revoke' }))
    await waitFor(() => expect(deletes).toEqual(['/api/tokens/t1']))
  })

  it('renders the self-management audit log with actor, action, summary, and status', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/me/identities' && !init?.method) return json([])
      if (url === '/api/channels') return json([])
      if (url === '/api/tokens') return json({ items: [] })
      if (url.startsWith('/api/audit/self')) {
        return json({
          items: [
            {
              id: 'a1',
              user_id: 'u1',
              session_id: null,
              actor_kind: 'agent',
              action: 'soul.update',
              target_type: 'soul',
              target_id: null,
              summary: 'Updated personal SOUL.md (42 characters)',
              status: 'ok',
              created_at: '2026-01-01T00:00:00Z',
            },
          ],
          next_offset: null,
        })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    render(
      <QueryClientProvider client={client}>
        <ThemeProvider>
          <MemoryRouter>
            <AccountPage user={{ id: 'u1', email: 'user@example.com', name: 'User', is_admin: false, email_verified: true, timezone: 'UTC', created_at: '2026-08-26T12:00:00Z' }} />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    )

    expect(await screen.findByText('soul.update')).toBeInTheDocument()
    expect(screen.getByText('Updated personal SOUL.md (42 characters)')).toBeInTheDocument()
    expect(screen.getByText('Agent')).toBeInTheDocument()
    expect(screen.getByText('OK')).toBeInTheDocument()
  })

  it('filters the audit trail by category between self-management and device execution', async () => {
    const requestedCategories: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/me/identities') return json([])
      if (url === '/api/channels') return json([])
      if (url === '/api/tokens') return json({ items: [] })
      if (url.startsWith('/api/audit/self')) {
        const category = new URL(url, 'http://test').searchParams.get('category') ?? 'all'
        requestedCategories.push(category)
        const deviceExec = category !== 'self_manage'
        return json({
          items: deviceExec
            ? [
                {
                  id: 'd1',
                  user_id: 'u1',
                  session_id: null,
                  actor_kind: 'agent',
                  action: 'device.exec',
                  target_type: 'device',
                  target_id: 'dev-1',
                  summary: 'device=laptop verdict=auto_allowed exit_code=0',
                  status: 'ok',
                  created_at: '2026-01-01T00:00:00Z',
                },
              ]
            : [
                {
                  id: 's1',
                  user_id: 'u1',
                  session_id: null,
                  actor_kind: 'agent',
                  action: 'soul.update',
                  target_type: 'soul',
                  target_id: null,
                  summary: 'Updated personal SOUL.md',
                  status: 'ok',
                  created_at: '2026-01-01T00:00:00Z',
                },
              ],
          next_offset: null,
        })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    render(
      <QueryClientProvider client={client}>
        <ThemeProvider>
          <MemoryRouter>
            <AccountPage user={{ id: 'u1', email: 'user@example.com', name: 'User', is_admin: false, email_verified: true, timezone: 'UTC', created_at: '2026-08-26T12:00:00Z' }} />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    )

    expect(await screen.findByText('device.exec')).toBeInTheDocument()
    const user = userEvent.setup()
    await user.click(screen.getByTestId('audit-category-self_manage'))
    expect(await screen.findByText('soul.update')).toBeInTheDocument()
    expect(screen.queryByText('device.exec')).toBeNull()
    expect(requestedCategories).toContain('self_manage')
  })

  it('shows the admin scope checkbox only for administrators', async () => {
    const stub = async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/me/identities' && !init?.method) return json([])
      if (url === '/api/channels') return json([])
      if (url === '/api/tokens') return json({ items: [] })
      if (url.startsWith('/api/audit/self')) return json({ items: [], next_offset: null })
      throw new Error(`Unexpected request: ${url}`)
    }

    vi.stubGlobal('fetch', vi.fn(stub))
    const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    const { unmount } = render(
      <QueryClientProvider client={client}>
        <ThemeProvider>
          <MemoryRouter>
            <AccountPage user={{ id: 'u1', email: 'user@example.com', name: 'User', is_admin: false, email_verified: true, timezone: 'UTC', created_at: '2026-08-26T12:00:00Z' }} />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    )
    await screen.findByText('No API tokens yet.')
    expect(screen.queryByRole('checkbox', { name: 'Admin' })).toBeNull()
    unmount()

    vi.stubGlobal('fetch', vi.fn(stub))
    const adminClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    render(
      <QueryClientProvider client={adminClient}>
        <ThemeProvider>
          <MemoryRouter>
            <AccountPage user={{ id: 'u2', email: 'admin@example.com', name: 'Admin', is_admin: true, email_verified: true, timezone: 'UTC', created_at: '2026-08-26T12:00:00Z' }} />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    )
    expect(await screen.findByRole('checkbox', { name: 'Admin' })).toBeInTheDocument()
  })
})
