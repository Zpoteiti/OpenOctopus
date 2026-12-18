import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { AuthenticatedUserContext } from '../auth/context'
import i18n from '../i18n'
import { ConnectionsPage, type McpConnection } from './Connections'

const userA = { id: 'A', email: 'a@test.com', name: 'A', is_admin: true, email_verified: true, timezone: 'UTC', created_at: '' }
const connection: McpConnection = {
  id: 'connection-1', name: 'slack', revision: 4, enabled: false, device_id: null,
  config: { name: 'slack', transport: 'streamable_http', url: 'https://slack.example/mcp', headers: {}, max_concurrent_calls: 8, enabled_capabilities: [] },
  auth: { method: 'oauth', ownership: 'personal', scopes: [], credential_keys: [], client_id: null, issuer: null, token_endpoint_auth_method: 'none' },
  has_client_secret: false, can_manage: true, can_authorize: true, authorization: 'login_required', availability: 'unchecked', checked_at: null, error: null, catalog: null, capabilities: [], attempt_id: null, clear_pending: false, provider_revocation: null,
}
function json(body: unknown): Response {
  return new Response(JSON.stringify(body), { headers: { 'Content-Type': 'application/json' } })
}
function setup(row = connection) {
  const requests: { url: string; body: unknown }[] = []
  const fetcher = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
    const url = String(input)
    if (init?.method) requests.push({ url, body: JSON.parse(String(init.body)) })
    if (url === '/api/devices') return json([])
    if (url === '/api/mcp/connections') return json([row])
    if (url.includes('/authorizations/')) return json({ url: 'https://login.example/authorize?state=private' })
    return json(row)
  })
  vi.stubGlobal('fetch', fetcher)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  const tree = (user = userA) => <QueryClientProvider client={client}><AuthenticatedUserContext.Provider value={user}><ConnectionsPage /></AuthenticatedUserContext.Provider></QueryClientProvider>
  return { ...render(tree()), client, tree, requests, fetcher }
}
beforeEach(async () => { await i18n.changeLanguage('en') })
afterEach(() => vi.unstubAllGlobals())

describe('MCP connections', () => {
  it('keeps credentials private and exposes each independent state', async () => {
    setup()
    expect(await screen.findByText('slack')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Sign in' })).toBeEnabled()
    expect(screen.getByRole('button', { name: 'Check connection' })).toBeDisabled()
    expect(screen.queryByText('<redacted>')).not.toBeInTheDocument()
  })

  it('updates only this definition with its captured revision', async () => {
    const { requests } = setup()
    const user = userEvent.setup()
    await screen.findByText('slack')
    await user.click(screen.getByRole('button', { name: 'Enable' }))
    await waitFor(() => expect(requests).toHaveLength(1))
    expect(requests[0]).toEqual({ url: '/api/mcp/connections/connection-1', body: { revision: 4, config: connection.config, auth: connection.auth, device_id: null, enabled: true } })
  })

  it('keeps a device login URL on the device and shows pending clear', async () => {
    const { fetcher } = setup({ ...connection, device_id: 'laptop', authorization: 'authorizing', availability: 'checking', attempt_id: 'attempt', clear_pending: true })
    await screen.findByText('slack')
    expect(screen.getByText('Waiting for the device to clear its credentials.')).toBeInTheDocument()
    expect(screen.queryByRole('link')).not.toBeInTheDocument()
    expect(fetcher.mock.calls.every(([url]) => !String(url).includes('/authorizations/'))).toBe(true)
  })

  it('does not reuse another user’s catalog or pending login on account change', async () => {
    const { rerender, tree, fetcher } = setup({ ...connection, name: 'A private catalog' })
    await screen.findByText('A private catalog')
    fetcher.mockImplementation(async (input) => json(String(input) === '/api/devices' ? [] : [{ ...connection, name: 'B connection' }]))
    rerender(tree({ ...userA, id: 'B' }))
    expect(screen.queryByText('A private catalog')).not.toBeInTheDocument()
    expect(await screen.findByText('B connection')).toBeInTheDocument()
  })
  it('allows admins to save user grants on shared connections', async () => {
    const sharedConn: McpConnection = {
      ...connection,
      id: 'shared-1',
      auth: { ...connection.auth, ownership: 'shared' },
    }
    let savedGrants: unknown[] = []
    const fetcher = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = String(input)
      if (url === '/api/devices') return json([])
      if (url === '/api/mcp/connections') return json([sharedConn])
      if (url === '/api/mcp/connections/shared-1/grants' && !init?.method) return json(savedGrants)
      if (url === '/api/mcp/connections/shared-1/grants' && init?.method === 'PUT') {
        const grant = { subject_kind: 'user', subject_id: 'u2', subject_label: 'Bob', created_at: '2026-12-12T00:00:00Z' }
        savedGrants = [grant]
        return json(grant)
      }
      return json(sharedConn)
    })
    vi.stubGlobal('fetch', fetcher)
    const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    render(
      <QueryClientProvider client={client}>
        <AuthenticatedUserContext.Provider value={userA}><ConnectionsPage /></AuthenticatedUserContext.Provider>
      </QueryClientProvider>,
    )
    const user = userEvent.setup()
    await user.type(await screen.findByPlaceholderText('Paste user ID or channel binding ID'), 'u2')
    await user.click(screen.getByRole('button', { name: 'Save grant' }))
    expect(await screen.findByText(/Bob/)).toBeInTheDocument()
  })
})

it('saves API-key connections with inline credentials in one submit', async () => {
  const nonAdmin = { ...userA, id: 'u2', is_admin: false }
  const requests: { url: string; method?: string; body: unknown }[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
    const url = String(input)
    if (init?.method) requests.push({ url, method: init.method, body: JSON.parse(String(init.body)) })
    if (url === '/api/devices') return json([])
    if (url === '/api/mcp/connections' && !init?.method) return json([])
    return json({ ...connection, id: 'static-1', owner_user_id: 'u2', scope: 'personal_server', name: 'github', enabled: true })
  }))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      <AuthenticatedUserContext.Provider value={nonAdmin}><ConnectionsPage /></AuthenticatedUserContext.Provider>
    </QueryClientProvider>,
  )
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'Add connection' }))
  const form = screen.getByRole('button', { name: 'Save' }).closest('form')!
  await user.type(form.querySelector<HTMLInputElement>('input[name="name"]')!, 'github')
  await user.type(form.querySelector<HTMLInputElement>('input[name="url"]')!, 'https://api.githubcopilot.com/mcp/')
  await user.selectOptions(within(form).getByLabelText(/Authentication/), 'static')
  await user.type(
    within(form).getByLabelText('Name', { selector: 'input[placeholder="Authorization"]' }),
    'Authorization',
  )
  await user.type(within(form).getByLabelText('Value'), 'Bearer secret-token')
  await user.click(within(form).getByRole('button', { name: 'Add row' }))
  const nameFields = within(form).getAllByLabelText('Name', { selector: 'input[placeholder="Authorization"]' })
  const valueFields = within(form).getAllByLabelText('Value')
  await user.type(nameFields[1]!, 'X-Api-Version')
  await user.type(valueFields[1]!, '2026-01-01')
  await user.click(within(form).getByRole('button', { name: 'Save' }))
  await waitFor(() => expect(requests).toHaveLength(1))
  expect(requests[0].body).toEqual(expect.objectContaining({
    personal_server: true,
    credential_values: {
      Authorization: 'Bearer secret-token',
      'X-Api-Version': '2026-01-01',
    },
    auth: expect.objectContaining({
      method: 'static',
      credential_keys: ['Authorization', 'X-Api-Version'],
    }),
  }))
})

it('keeps a device page and a new connection bound to that device', async () => {
  const { MemoryRouter, Routes, Route } = await import('react-router-dom')
  vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
    if (String(input) === '/api/devices') return json([{ id: 'B', name: 'second', role: 'owner', can_manage: true, can_edit_mcp: true }, { id: 'A', name: 'laptop', role: 'owner', can_manage: true, can_edit_mcp: true }])
    return json([{ ...connection, id: 'on-B', name: 'another-device', device_id: 'B' }, { ...connection, id: 'on-A', name: 'own-device', device_id: 'A' }])
  }))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><AuthenticatedUserContext.Provider value={userA}><MemoryRouter initialEntries={['/devices/laptop/mcp']}><Routes><Route path="/devices/:name/mcp" element={<ConnectionsPage initialSite="device" />} /></Routes></MemoryRouter></AuthenticatedUserContext.Provider></QueryClientProvider>)
  expect(await screen.findByText('own-device')).toBeInTheDocument()
  expect(screen.queryByText('another-device')).not.toBeInTheDocument()
  await userEvent.click(screen.getByRole('button', { name: 'Add connection' }))
  expect(screen.getByLabelText('Run on')).toHaveValue('A')
  expect(screen.queryByRole('option', { name: 'second' })).not.toBeInTheDocument()
})

it('allows a non-admin with zero devices to add a personal remote server MCP', async () => {
  const nonAdmin = { ...userA, id: 'u2', is_admin: false }
  const requests: { url: string; method?: string; body: unknown }[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
    const url = String(input)
    if (init?.method) requests.push({ url, method: init.method, body: JSON.parse(String(init.body)) })
    if (url === '/api/devices') return json([])
    if (url === '/api/mcp/connections' && !init?.method) return json([])
    return json({ ...connection, id: 'personal-1', owner_user_id: 'u2', scope: 'personal_server', name: 'composio', enabled: true })
  }))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      <AuthenticatedUserContext.Provider value={nonAdmin}><ConnectionsPage /></AuthenticatedUserContext.Provider>
    </QueryClientProvider>,
  )
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'Add connection' }))
  const form = screen.getByRole('button', { name: 'Save' }).closest('form')!
  expect(within(form).getByLabelText('Run on')).toHaveValue('Server (Personal Remote)')
  expect(within(form).queryByRole('option', { name: 'Server (Organization)' })).not.toBeInTheDocument()
  expect(within(form).queryByRole('option', { name: 'stdio' })).not.toBeInTheDocument()
  expect(within(form).queryByLabelText('Use a shared service account for all users')).not.toBeInTheDocument()
  const saveButton = within(form).getByRole('button', { name: 'Save' })
  expect(saveButton).toBeEnabled()
  await user.type(form.querySelector<HTMLInputElement>('input[name="name"]')!, 'composio')
  await user.type(form.querySelector<HTMLInputElement>('input[name="url"]')!, 'https://connect.composio.dev/mcp')
  await user.selectOptions(within(form).getByLabelText(/Authentication/), 'oauth')
  expect(within(form).getByText(/Save first, then click/i)).toBeInTheDocument()
  expect(within(form).getByText('Advanced settings (optional)').closest('details')!.open).toBe(false)
  await user.click(saveButton)
  await waitFor(() => expect(requests).toHaveLength(1))
  expect(requests[0].url).toBe('/api/mcp/connections')
  expect(requests[0].body).toEqual(expect.objectContaining({
    device_id: null,
    personal_server: true,
    enabled: true,
    config: expect.objectContaining({
      name: 'composio',
      transport: 'streamable_http',
      url: 'https://connect.composio.dev/mcp',
      enabled_capabilities: [],
    }),
    auth: expect.objectContaining({ method: 'oauth', ownership: 'personal' }),
  }))
})

it('switches the capability center to the Skills tab', async () => {
  vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
    const url = String(input)
    if (url === '/api/devices') return json([])
    if (url === '/api/mcp/connections') return json([])
    if (url === '/api/plugins') return json([])
    if (url === '/api/workspaces?limit=200&offset=0') {
      return json({ items: [], limit: 200, offset: 0, next_offset: null, truncated: false })
    }
    if (url === '/api/skills') {
      return json({
        items: [{
          name: 'weekly-summary',
          description: 'Summarize weekly project status.',
          group: 'reporting',
          always_on: false,
          origin: 'personal',
          path: 'skills/weekly-summary/SKILL.md',
          workspace_ref: null,
          editable: true,
        }],
      })
    }
    throw new Error(`Unexpected fetch: ${url}`)
  }))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      <AuthenticatedUserContext.Provider value={userA}>
        <ConnectionsPage />
      </AuthenticatedUserContext.Provider>
    </QueryClientProvider>,
  )
  const actor = userEvent.setup()
  await actor.click(await screen.findByRole('tab', { name: 'Skills' }))
  expect(await screen.findByText('weekly-summary')).toBeInTheDocument()
  expect(screen.getByRole('tab', { name: 'Skills' })).toHaveAttribute('aria-selected', 'true')
  expect(screen.queryByRole('button', { name: 'Add connection' })).not.toBeInTheDocument()
  await actor.click(screen.getByRole('tab', { name: 'Plugins & Connections' }))
  expect(screen.getByRole('button', { name: 'Add connection' })).toBeInTheDocument()
  expect(screen.queryByText('weekly-summary')).not.toBeInTheDocument()
})
