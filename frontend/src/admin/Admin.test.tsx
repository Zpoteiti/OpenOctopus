import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { AuthenticatedUserContext } from '../auth/context'
import i18n from '../i18n'
import { AdminSettingsPage, AdminUsersPage } from './Admin'

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

const currentAdmin = {
  id: 'user-1', email: 'admin@example.com', name: 'Admin', is_admin: true, email_verified: true,
  timezone: 'UTC',
  created_at: '2026-08-26T12:00:00Z',
}

function renderPage(node: React.ReactNode, path = '/'): QueryClient {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      <AuthenticatedUserContext.Provider value={currentAdmin}>
        <MemoryRouter initialEntries={[path]}>{node}</MemoryRouter>
      </AuthenticatedUserContext.Provider>
    </QueryClientProvider>,
  )
  return client
}

afterEach(() => vi.unstubAllGlobals())

beforeEach(async () => {
  await i18n.changeLanguage('en')
})

describe('admin pages', () => {
  it('uses structured provider fields and omits a blank API key', async () => {
    const patches: unknown[] = []
    const config = {
      quota_bytes: 524288000,
      shared_workspace_quota_bytes: 524288000,
      llm_endpoint: 'https://api.siliconflow.cn',
      llm_api_key: '<redacted>',
      llm_protocol: 'anthropic', llm_model: 'Qwen/Qwen3.5-4B',
      llm_max_context_tokens: 131072,
      llm_compaction_threshold_tokens: 16000,
      llm_max_concurrent_requests: 8,
      llm_max_output_tokens: 16384,
      default_soul: "You are OvO, the user's personal AI partner.",
      web_fetch_denylist: ['127.0.0.0/8'],
      web_search_enabled: true,
      web_search_configured: true,
    }
    vi.stubGlobal('fetch', vi.fn(async (_input: string | URL | Request, init?: RequestInit) => {
      if (init?.method === 'PATCH') {
        patches.push(JSON.parse(String(init.body)))
        return json(config)
      }
      return json(config)
    }))

    renderPage(<AdminSettingsPage />)
    const user = userEvent.setup()
    expect(await screen.findByDisplayValue('https://api.siliconflow.cn')).toBeInTheDocument()
    expect(screen.getByLabelText('API Key')).toHaveValue('')
    expect(screen.getByLabelText('Compaction headroom')).toHaveAttribute('min', '4001')
    const maxConcurrent = screen.getByLabelText('Maximum concurrent requests')
    expect(maxConcurrent).toHaveAttribute('max', '1000000')
    expect(maxConcurrent.closest('label')).not.toBeNull()
    expect(screen.getByLabelText('Maximum output tokens')).toHaveAttribute('max', '1000000')
    expect(Number(screen.getByLabelText('Personal Workspace quota').getAttribute('min'))).toBeGreaterThan(0)
    await user.click(screen.getByRole('button', { name: 'Validate and save Provider' }))

    await waitFor(() => expect(patches).toHaveLength(1))
    expect(patches[0]).not.toHaveProperty('llm_api_key')
    expect(patches[0]).toMatchObject({ llm_endpoint: 'https://api.siliconflow.cn', llm_protocol: 'anthropic', llm_model: 'Qwen/Qwen3.5-4B' })
  })

  it('omits every blank optional Provider field instead of submitting null', async () => {
    const patches: Array<Record<string, unknown>> = []
    const config = {
      quota_bytes: 524288000,
      shared_workspace_quota_bytes: 524288000,
      llm_endpoint: null,
      llm_api_key: null,
      llm_protocol: 'anthropic', llm_model: null,
      llm_max_context_tokens: null,
      llm_compaction_threshold_tokens: null,
      llm_max_concurrent_requests: null,
      llm_max_output_tokens: 16384,
      default_soul: "You are OvO, the user's personal AI partner.",
      web_fetch_denylist: [],
      web_search_enabled: true,
      web_search_configured: true,
    }
    vi.stubGlobal('fetch', vi.fn(async (_input: string | URL | Request, init?: RequestInit) => {
      if (init?.method === 'PATCH') {
        patches.push(JSON.parse(String(init.body)))
        return json({ ...config, llm_endpoint: 'https://provider.example', llm_api_key: '<redacted>', llm_protocol: 'anthropic', llm_model: 'model-1' })
      }
      return json(config)
    }))

    renderPage(<AdminSettingsPage />)
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('API base URL (without /v1)'), 'https://provider.example')
    await user.type(screen.getByLabelText('API Key'), 'secret')
    await user.type(screen.getByLabelText('Model'), 'model-1')
    await user.click(screen.getByRole('button', { name: 'Validate and save Provider' }))

    await waitFor(() => expect(patches).toHaveLength(1))
    expect(patches[0]).toEqual({
      llm_endpoint: 'https://provider.example',
      llm_api_key: 'secret',
      llm_protocol: 'anthropic', llm_model: 'model-1',
      llm_max_output_tokens: 16384,
    })
  })

  it('only offers Anthropic Messages and OpenAI Chat Completions protocols', async () => {
    const config = {
      quota_bytes: 524288000, shared_workspace_quota_bytes: 524288000,
      llm_endpoint: null, llm_api_key: null, llm_protocol: 'anthropic', llm_model: null, llm_max_context_tokens: null,
      llm_compaction_threshold_tokens: null, llm_max_concurrent_requests: null,
      llm_max_output_tokens: 16384, default_soul: 'Default identity', web_fetch_denylist: [],
      web_search_enabled: true, web_search_configured: false,
    }
    vi.stubGlobal('fetch', vi.fn(async () => json(config)))

    renderPage(<AdminSettingsPage />)
    const protocol = await screen.findByLabelText('Model API protocol')
    const values = Array.from(protocol.querySelectorAll('option')).map((option) => option.getAttribute('value'))
    expect(values).toEqual(['anthropic', 'openai'])
    expect(screen.queryByRole('button', { name: 'Check Jev connection' })).not.toBeInTheDocument()
  })

  it('saves the default SOUL independently from Provider configuration', async () => {
    const patches: unknown[] = []
    const config = {
      quota_bytes: 524288000,
      shared_workspace_quota_bytes: 524288000,
      llm_endpoint: null,
      llm_api_key: null,
      llm_protocol: 'anthropic', llm_model: null,
      llm_max_context_tokens: null,
      llm_compaction_threshold_tokens: null,
      llm_max_concurrent_requests: null,
      llm_max_output_tokens: 16384,
      default_soul: 'Default identity',
      web_fetch_denylist: [],
      web_search_enabled: true,
      web_search_configured: false,
    }
    vi.stubGlobal('fetch', vi.fn(async (_input: string | URL | Request, init?: RequestInit) => {
      if (init?.method === 'PATCH') {
        patches.push(JSON.parse(String(init.body)))
        return json({ ...config, default_soul: 'Company-wide identity' })
      }
      return json(config)
    }))

    renderPage(<AdminSettingsPage />)
    const user = userEvent.setup()
    const soul = await screen.findByRole('textbox', { name: 'Default SOUL' })
    await user.clear(soul)
    await user.type(soul, 'Company-wide identity')
    await user.click(screen.getByRole('button', { name: 'Save default SOUL' }))

    await waitFor(() => expect(patches).toEqual([{ default_soul: 'Company-wide identity' }]))
  })

  it('toggles native SearXNG web search independently and shows endpoint status', async () => {
    const patches: unknown[] = []
    const config = {
      quota_bytes: 524288000,
      shared_workspace_quota_bytes: 524288000,
      llm_endpoint: null,
      llm_api_key: null,
      llm_protocol: 'anthropic',
      llm_model: null,
      llm_max_context_tokens: null,
      llm_compaction_threshold_tokens: null,
      llm_max_concurrent_requests: null,
      llm_max_output_tokens: 16384,
      default_soul: 'Default identity',
      web_fetch_denylist: [],
      web_search_enabled: true,
      web_search_configured: false,
    }
    vi.stubGlobal('fetch', vi.fn(async (_input: string | URL | Request, init?: RequestInit) => {
      if (init?.method === 'PATCH') {
        const parsed = JSON.parse(String(init.body)) as Record<string, unknown>
        patches.push(parsed)
        return json({ ...config, ...parsed })
      }
      return json(config)
    }))

    renderPage(<AdminSettingsPage />)
    const user = userEvent.setup()
    expect(await screen.findByText('OPENOCTOPUS_SEARXNG_URL unset')).toBeInTheDocument()
    const toggle = screen.getByRole('checkbox', { name: 'Enable native SearXNG web_search tool' })
    expect(toggle).toBeChecked()
    await user.click(toggle)
    await user.click(screen.getByRole('button', { name: 'Save web search' }))

    await waitFor(() => expect(patches).toEqual([{ web_search_enabled: false }]))
    expect(screen.getByRole('checkbox', { name: 'Enable native SearXNG web_search tool' })).not.toBeChecked()
  })

  it('toggles the cloud browser and shows sidecar status with live concurrency', async () => {
    const patches: unknown[] = []
    const config = {
      quota_bytes: 524288000,
      shared_workspace_quota_bytes: 524288000,
      llm_endpoint: null,
      llm_api_key: null,
      llm_protocol: 'anthropic',
      llm_model: null,
      llm_max_context_tokens: null,
      llm_compaction_threshold_tokens: null,
      llm_max_concurrent_requests: null,
      llm_max_output_tokens: 16384,
      default_soul: 'Default identity',
      web_fetch_denylist: [],
      web_search_enabled: true,
      web_search_configured: false,
      browser_enabled: true,
      browser_configured: true,
      prompt_injection_defender_enabled: false,
      prompt_injection_defender_available: false,
      spend_daily_usd_limit: null,
      spend_daily_token_limit: null,
      spend_monthly_usd_limit: null,
      spend_monthly_token_limit: null,
      exa_api_key: null,
      youdotcom_api_key: null,
    }
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = String(input)
      if (url === '/api/admin/runtime-metrics') {
        return json({ browser: { active_sessions: 1, waiting_sessions: 0, max_concurrency: 2 } })
      }
      if (init?.method === 'PATCH') {
        const parsed = JSON.parse(String(init.body)) as Record<string, unknown>
        patches.push(parsed)
        return json({ ...config, ...parsed })
      }
      return json(config)
    }))

    renderPage(<AdminSettingsPage />)
    const user = userEvent.setup()
    expect(await screen.findByText('Sidecar configured')).toBeInTheDocument()
    expect(await screen.findByText('1 / 2 active sessions')).toBeInTheDocument()
    const toggle = screen.getByRole('checkbox', { name: 'Enable the cloud browser capability for all users' })
    expect(toggle).toBeChecked()
    await user.click(toggle)
    await user.click(screen.getByRole('button', { name: 'Save browser' }))

    await waitFor(() => expect(patches).toEqual([{ browser_enabled: false }]))
    expect(screen.getByRole('checkbox', { name: 'Enable the cloud browser capability for all users' })).not.toBeChecked()
  })

  it('saves shared search keys and spend limits, clearing empty limits as null', async () => {
    const patches: unknown[] = []
    const config = {
      quota_bytes: 524288000,
      shared_workspace_quota_bytes: 524288000,
      llm_endpoint: null,
      llm_api_key: null,
      llm_protocol: 'anthropic',
      llm_model: null,
      llm_max_context_tokens: null,
      llm_compaction_threshold_tokens: null,
      llm_max_concurrent_requests: null,
      llm_max_output_tokens: 16384,
      default_soul: 'Default identity',
      web_fetch_denylist: [],
      web_search_enabled: true,
      web_search_configured: false,
      browser_enabled: true,
      browser_configured: false,
      prompt_injection_defender_enabled: false,
      prompt_injection_defender_available: true,
      spend_daily_usd_limit: null,
      spend_daily_token_limit: null,
      spend_monthly_usd_limit: null,
      spend_monthly_token_limit: null,
      exa_api_key: null,
      youdotcom_api_key: null,
    }
    vi.stubGlobal('fetch', vi.fn(async (_input: string | URL | Request, init?: RequestInit) => {
      if (init?.method === 'PATCH') {
        const parsed = JSON.parse(String(init.body)) as Record<string, unknown>
        patches.push(parsed)
        return json({ ...config, ...parsed })
      }
      return json(config)
    }))

    renderPage(<AdminSettingsPage />)
    const user = userEvent.setup()
    expect(await screen.findByText('Shared search plugins')).toBeInTheDocument()

    // Shared Exa key save.
    await user.type(screen.getByLabelText('Exa API key'), 'exa-shared')
    await user.click(screen.getByRole('button', { name: 'Save shared keys' }))
    await waitFor(() => expect(patches).toHaveLength(1))
    expect(patches[0]).toEqual({ exa_api_key: 'exa-shared' })

    // Spend limits save with one ceiling and one cleared (null) ceiling.
    patches.length = 0
    await user.type(screen.getByLabelText('Daily USD limit'), '10')
    await user.type(screen.getByLabelText('Daily token limit'), '200000')
    await user.click(screen.getByRole('button', { name: 'Save spend limits' }))
    await waitFor(() => expect(patches).toHaveLength(1))
    expect(patches[0]).toEqual({
      spend_daily_usd_limit: 10,
      spend_daily_token_limit: 200000,
      spend_monthly_usd_limit: null,
      spend_monthly_token_limit: null,
    })

    // Defender toggle is enabled because the dependency is available.
    const defender = screen.getByRole('checkbox', { name: 'Classify tool results for indirect prompt injection' })
    expect(defender).toBeEnabled()
    await user.click(defender)
    await user.click(screen.getByRole('button', { name: 'Save defender' }))
    await waitFor(() => expect(patches).toHaveLength(2))
    expect(patches[1]).toEqual({ prompt_injection_defender_enabled: true })
  })

  it('describes user count as page-local and links to 7-day user usage details', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => json([{
      id: 'user-1', email: 'member@example.com', name: 'Member', is_admin: false, email_verified: true,
      created_at: '2026-08-26T12:00:00Z', quota_bytes: 500, bytes_used: 100, locked: false,
      tokens_7d: 12_500, requests_7d: 4,
    }])))
    renderPage(<AdminUsersPage />)
    expect(await screen.findByText('1 user on this page')).toBeInTheDocument()
    expect(screen.getByText('12.5K')).toBeInTheDocument()
    expect(screen.getByText('4 requests')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Usage' })).toHaveAttribute('href', '/admin/users/user-1/usage')
    expect(screen.queryByRole('button', { name: /Make administrator/ })).not.toBeInTheDocument()
  })

  it('paginates users with the API offset', async () => {
    const urls: string[] = []
    const firstPage = Array.from({ length: 50 }, (_, index) => ({
      id: `user-${index}`, email: `member-${index}@example.com`, name: `Member ${index}`, is_admin: false, email_verified: true,
      created_at: '2026-08-26T12:00:00Z', quota_bytes: 500, bytes_used: 100, locked: false,
      tokens_7d: 0, requests_7d: 0,
    }))
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      urls.push(url)
      return json(url.includes('offset=50') ? [] : firstPage)
    }))

    renderPage(<AdminUsersPage />)
    const user = userEvent.setup()
    await screen.findByText('Member 0')
    await user.click(screen.getByTestId('users-next-page'))

    await waitFor(() => expect(urls).toContain('/api/admin/users?limit=50&offset=50'))
  })

  it('clears the authenticated state when an administrator deletes themself', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/admin/users?limit=50&offset=0') {
        return json([{ ...currentAdmin, quota_bytes: 500, bytes_used: 100, locked: false, tokens_7d: 0, requests_7d: 0 }])
      }
      if (url === '/api/admin/users/user-1' && init?.method === 'DELETE') return new Response(null, { status: 204 })
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderPage(
      <Routes>
        <Route path="/admin/users" element={<AdminUsersPage />} />
        <Route path="/login" element={<p>signed out</p>} />
      </Routes>,
      '/admin/users',
    )
    const user = userEvent.setup()
    await screen.findByText('admin@example.com')
    await user.click(screen.getByRole('button', { name: 'Delete' }))
    await user.click(screen.getByRole('button', { name: 'Confirm deletion' }))

    expect(await screen.findByText('signed out')).toBeInTheDocument()
  })

})
