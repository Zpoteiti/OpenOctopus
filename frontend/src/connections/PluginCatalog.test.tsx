import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { PluginCatalogItem } from '../api/types'
import { AuthenticatedUserContext } from '../auth/context'
import i18n from '../i18n'
import { PluginCatalogSection } from './PluginCatalog'

const currentUser = {
  id: 'user-1', email: 'a@test.com', name: 'A', is_admin: false, email_verified: true,
  timezone: 'UTC', created_at: '',
}

function json(body: unknown): Response {
  return new Response(JSON.stringify(body), { headers: { 'Content-Type': 'application/json' } })
}

const notion: PluginCatalogItem = {
  plugin_id: 'notion', display_name: 'Notion', kind: 'remote_mcp', category: 'productivity',
  summary: 'Search and change Notion workspace content.', auth_kind: 'oauth', admin_only: false,
  options: [{ key: 'api_key', label: 'API key or token', kind: 'secret', choices: [], default: null, required: false }],
  enabled: false, installed: false, status: 'not_installed', available: true, connection_ids: [], detail: null,
}

const github: PluginCatalogItem = {
  plugin_id: 'github', display_name: 'GitHub', kind: 'remote_mcp', category: 'developer',
  summary: 'Read and change GitHub resources.', auth_kind: 'static', admin_only: false,
  options: [
    { key: 'api_key', label: 'API key or token', kind: 'secret', choices: [], default: null, required: true },
    { key: 'read_only', label: 'Read-only tools', kind: 'bool', choices: [], default: false, required: false },
  ],
  enabled: false, installed: false, status: 'not_installed', available: true, connection_ids: [], detail: null,
}

const google: PluginCatalogItem = {
  plugin_id: 'google_workspace', display_name: 'Google Workspace', kind: 'remote_mcp', category: 'productivity',
  summary: 'Gmail, Drive, Calendar and more.', auth_kind: 'oauth', admin_only: false,
  options: [
    { key: 'api_key', label: 'API key or token', kind: 'secret', choices: [], default: null, required: false },
    { key: 'services', label: 'Google services', kind: 'multiselect', choices: ['gmail', 'drive', 'calendar'], default: ['gmail'], required: true },
  ],
  enabled: false, installed: false, status: 'not_installed', available: true, connection_ids: [], detail: null,
}

const exa: PluginCatalogItem = {
  plugin_id: 'exa', display_name: 'Exa AI Search', kind: 'native', category: 'browser_web',
  summary: 'Neural web research via the Exa API.', auth_kind: 'static', admin_only: false,
  options: [{ key: 'api_key', label: 'API key', kind: 'secret', choices: [], default: null, required: false }],
  enabled: false, installed: false, status: 'not_installed', available: true, connection_ids: [], detail: null,
}

function setup(items: PluginCatalogItem[] = [notion, github, google, exa]) {
  const requests: { url: string; method: string; body: unknown }[] = []
  const fetcher = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
    const url = String(input)
    const method = init?.method ?? 'GET'
    if (init?.body) requests.push({ url, method, body: JSON.parse(String(init.body)) })
    if (url === '/api/plugins') return json(items)
    if (url === '/api/plugins/notion/enable' && method === 'POST') {
      return json({
        plugin_id: 'notion', enabled: true, installed: true, status: 'login_required',
        connection_ids: ['conn-1'], requires_login: true, detail: null,
      })
    }
    if (url.endsWith('/enable') && method === 'POST') {
      return json({
        plugin_id: url.split('/')[3], enabled: true, installed: true, status: 'ready',
        connection_ids: [], requires_login: false, detail: null,
      })
    }
    if (/^\/api\/mcp\/connections\/conn-1$/i.test(url)) {
      return json({
        id: 'conn-1', name: 'notion', revision: 1, enabled: true, device_id: null, owner_user_id: 'user-1',
        scope: 'personal_server',
        config: { name: 'notion', transport: 'streamable_http', url: 'https://mcp.notion.com/mcp', headers: {} },
        auth: { method: 'oauth', ownership: 'personal', scopes: [], credential_keys: [], client_id: null, issuer: null, token_endpoint_auth_method: 'none' },
        has_client_secret: false, can_manage: true, can_authorize: true, authorization: 'login_required',
        availability: 'unchecked', clear_pending: false, provider_revocation: null, checked_at: null,
        error: null, catalog: null, capabilities: [], attempt_id: null,
      })
    }
    if (url.endsWith('/authorize') && method === 'POST') {
      return json({ attempt_id: 'attempt-1' })
    }
    if (url.includes('/authorizations/')) {
      return json({ kind: 'oauth', url: 'https://notion.example/oauth/authorize?state=abc' })
    }
    return json(items)
  })
  vi.stubGlobal('fetch', fetcher)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  const result = render(
    <QueryClientProvider client={client}>
      <AuthenticatedUserContext.Provider value={currentUser}>
        <PluginCatalogSection />
      </AuthenticatedUserContext.Provider>
    </QueryClientProvider>,
  )
  return { ...result, client, requests, fetcher }
}

beforeEach(async () => {
  await i18n.changeLanguage('en')
})
afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('plugin catalog', () => {
  it('filters plugins by category and search', async () => {
    setup()
    expect(await screen.findByTestId('plugin-card-notion')).toBeInTheDocument()
    expect(screen.getByTestId('plugin-card-github')).toBeInTheDocument()

    // Category tab filter: developer shows only GitHub.
    await userEvent.setup().click(screen.getByRole('tab', { name: /Developer/ }))
    await waitFor(() => expect(screen.queryByTestId('plugin-card-notion')).not.toBeInTheDocument())
    expect(screen.getByTestId('plugin-card-github')).toBeInTheDocument()

    // Search filter within the category.
    await userEvent.setup().click(screen.getByRole('tab', { name: /All/ }))
    const search = screen.getByPlaceholderText('Search plugins')
    await userEvent.setup().type(search, 'exa')
    await waitFor(() => expect(screen.queryByTestId('plugin-card-notion')).not.toBeInTheDocument())
    expect(screen.getByTestId('plugin-card-exa')).toBeInTheDocument()
  })

  it('enables an OAuth plugin and opens the sign-in flow', async () => {
    const { requests } = setup()
    const openSpy = vi.spyOn(window, 'open').mockImplementation(() => null)
    await userEvent.setup().click(await screen.findByTestId('plugin-card-notion'))
    const modal = screen.getByTestId('plugin-config-modal')
    await userEvent.setup().click(within(modal).getByRole('button', { name: 'Enable and sign in' }))

    await waitFor(() =>
      expect(screen.getByText('Connection created. Complete the sign-in window to finish.')).toBeInTheDocument(),
    )
    expect(openSpy).toHaveBeenCalledWith(
      'https://notion.example/oauth/authorize?state=abc',
      '_blank',
      'noopener,noreferrer',
    )
    const enableRequest = requests.find((request) => request.url === '/api/plugins/notion/enable')
    expect(enableRequest?.method).toBe('POST')
  })

  it('enables an API key plugin with its token', async () => {
    const { requests } = setup()
    await userEvent.setup().click(await screen.findByTestId('plugin-card-github'))
    const modal = screen.getByTestId('plugin-config-modal')
    await userEvent.setup().type(within(modal).getByPlaceholderText('Paste your API key or token'), 'ghp_token')
    await userEvent.setup().click(within(modal).getByRole('button', { name: 'Enable' }))
    await waitFor(() => expect(requests.some((request) => request.url === '/api/plugins/github/enable')).toBe(true))
    const enable = requests.find((request) => request.url === '/api/plugins/github/enable')
    expect(enable?.body).toMatchObject({ api_key: 'ghp_token', enabled: true })
  })

  it('enables selected Google Workspace services', async () => {
    const { requests } = setup()
    await userEvent.setup().click(await screen.findByTestId('plugin-card-google_workspace'))
    const modal = screen.getByTestId('plugin-config-modal')
    await userEvent.setup().click(within(modal).getByLabelText('gmail'))
    await userEvent.setup().click(within(modal).getByLabelText('calendar'))
    await userEvent.setup().click(within(modal).getByRole('button', { name: 'Enable and sign in' }))
    await waitFor(() => expect(requests.some((request) => request.url === '/api/plugins/google_workspace/enable')).toBe(true))
    const enable = requests.find((request) => request.url === '/api/plugins/google_workspace/enable')
    expect(enable?.body).toMatchObject({ services: ['gmail', 'calendar'], enabled: true })
  })

  it('toggles an installed native plugin off', async () => {
    const installedExa: PluginCatalogItem = {
      ...exa, installed: true, enabled: true, status: 'ready',
    }
    const { requests } = setup([installedExa])
    await userEvent.setup().click(await screen.findByTestId('plugin-card-exa'))
    const modal = screen.getByTestId('plugin-config-modal')
    await userEvent.setup().click(within(modal).getByRole('button', { name: 'Disable' }))
    await waitFor(() => expect(requests.some((request) => request.method === 'PATCH')).toBe(true))
    const patch = requests.find((request) => request.method === 'PATCH')
    expect(patch?.body).toMatchObject({ enabled: false })
  })
})