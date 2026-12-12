import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import i18n from '../i18n'
import { ChannelsPage } from './Channels'
import {
  channelRefetchInterval,
  type ChannelBinding,
  type ChannelConfig,
} from './api'

function config(
  channel: 'discord' | 'dingtalk',
  overrides: Partial<ChannelConfig> = {},
): ChannelConfig {
  return {
    channel,
    configured: false,
    state: 'stopped',
    can_manage: true,
    bot: null,
    credential_hint: null,
    oauth_configured: false,
    last_error: null,
    ...overrides,
  }
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

function renderPage(): QueryClient {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter><ChannelsPage /></MemoryRouter>
    </QueryClientProvider>,
  )
  return client
}

beforeEach(async () => {
  await i18n.changeLanguage('en')
})

afterEach(() => vi.unstubAllGlobals())

describe('ChannelsPage', () => {
  it('loads the fixed Discord and DingTalk cards with their current states', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/channels') {
        return json([
          config('discord'),
          config('dingtalk', {
            configured: true,
            state: 'ready',
            bot: { id: 'ding-bot-1', name: 'Office helper', avatar_url: null },
            credential_hint: 'Configured',
            oauth_configured: true,
          }),
        ])
      }
      if (url === '/api/channel-bindings') return json([])
      if (url.startsWith('/api/workspaces')) {
        return json({
          items: [],
          limit: 200,
          offset: 0,
          next_offset: null,
          truncated: false,
        })
      }
      if (url === '/api/devices') return json([])
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderPage()

    expect(screen.getByText('Loading channel settings…')).toBeInTheDocument()
    expect(await screen.findByRole('heading', { name: 'Discord' })).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'DingTalk' })).toBeInTheDocument()
    const discordCard = screen.getByRole('heading', { name: 'Discord' }).closest('.card')
    expect(discordCard).not.toBeNull()
    expect(within(discordCard as HTMLElement).getByText('Not configured')).toBeInTheDocument()
    expect(within(discordCard as HTMLElement).getByText(
      'Create a Discord bot, enable Message Content Intent, and grant View Channels, Read Message History, Send Messages, Send Messages in Threads, and Attach Files.',
    )).toBeInTheDocument()
    expect(screen.getByText('Ready')).toBeInTheDocument()
    expect(screen.getByText('Office helper')).toBeInTheDocument()
    expect(screen.getByText('OAuth configured')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Connect DingTalk via OAuth' })).toHaveAttribute(
      'href',
      '/api/channels/dingtalk/oauth/start?redirect_path=%2Fchannels',
    )
  })

  it('hides admin mutation forms for non-admin users', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/channels') {
        return json([
          config('discord', {
            configured: true,
            state: 'ready',
            can_manage: false,
            bot: { id: 'discord-bot-1', name: 'OvO', avatar_url: null },
            credential_hint: 'Configured',
            oauth_configured: true,
          }),
          config('dingtalk', { can_manage: false }),
        ])
      }
      if (url === '/api/channel-bindings') return json([])
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderPage()

    expect(await screen.findByRole('heading', { name: 'Discord' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Save Discord' })).not.toBeInTheDocument()
    expect(screen.getByText('Configured by the deployment administrator.')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Connect Discord via OAuth' })).toBeInTheDocument()
  })

  it.each([
    ['connecting', 'Connecting'],
    ['ready', 'Ready'],
    ['degraded', 'Degraded'],
  ] as const)('shows the %s state', async (state, label) => {
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/channels') {
        return json([
          config('discord', { configured: true, state }),
          config('dingtalk'),
        ])
      }
      if (url === '/api/channel-bindings') return json([])
      if (url.startsWith('/api/workspaces')) {
        return json({
          items: [],
          limit: 200,
          offset: 0,
          next_offset: null,
          truncated: false,
        })
      }
      if (url === '/api/devices') return json([])
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderPage()

    expect(await screen.findByText(label)).toBeInTheDocument()
  })

  it('shows stable runtime guidance for lowercase degraded codes without raw details', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/channels') {
        return json([
          config('discord', {
            configured: true,
            state: 'degraded',
            last_error: {
              code: 'channel_runtime_start_failed',
              message: 'raw gateway exception and request body',
              at: '2026-09-02T12:00:00Z',
            },
          }),
          config('dingtalk'),
        ])
      }
      if (url === '/api/channel-bindings') return json([])
      if (url.startsWith('/api/workspaces')) {
        return json({
          items: [],
          limit: 200,
          offset: 0,
          next_offset: null,
          truncated: false,
        })
      }
      if (url === '/api/devices') return json([])
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderPage()

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The bot could not connect. Review its platform setup and permissions.',
    )
    expect(screen.queryByText(/raw gateway exception/)).not.toBeInTheDocument()
  })

  it('shows stable error copy and can retry a failed list request', async () => {
    let loads = 0
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/channels') {
        loads += 1
        return loads === 1
          ? json({ code: 'CHANNEL_NOT_SUPPORTED', message: 'raw backend detail' }, 400)
          : json([config('discord'), config('dingtalk')])
      }
      if (url === '/api/channel-bindings') return json([])
      if (url.startsWith('/api/workspaces')) {
        return json({
          items: [],
          limit: 200,
          offset: 0,
          next_offset: null,
          truncated: false,
        })
      }
      if (url === '/api/devices') return json([])
      throw new Error(`Unexpected request: ${url}`)
    }))
    const user = userEvent.setup()

    renderPage()

    expect(await screen.findByRole('alert')).toHaveTextContent('This channel is not supported.')
    expect(screen.queryByText('raw backend detail')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByRole('heading', { name: 'Discord' })).toBeInTheDocument()
  })

  it('creates Discord with bot_token and optional OAuth credentials', async () => {
    const requests: unknown[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/channels' && !init?.method) return json([config('discord'), config('dingtalk')])
      if (url === '/api/channel-bindings') return json([])
      if (url.startsWith('/api/workspaces')) {
        return json({
          items: [],
          limit: 200,
          offset: 0,
          next_offset: null,
          truncated: false,
        })
      }
      if (url === '/api/devices') return json([])
      if (url === '/api/channels/discord' && init?.method === 'PATCH') {
        requests.push(JSON.parse(String(init.body)))
        return json(config('discord', {
          configured: true,
          state: 'ready',
          bot: { id: 'discord-bot-1', name: 'Octo bot', avatar_url: null },
          credential_hint: 'Configured',
          oauth_configured: true,
        }))
      }
      throw new Error(`Unexpected request: ${init?.method ?? 'GET'} ${url}`)
    }))
    const user = userEvent.setup()

    renderPage()
    const token = await screen.findByLabelText('Bot Token')
    await user.type(token, 'discord-secret')
    const discordCard = screen.getByRole('heading', { name: 'Discord' }).closest('.card') as HTMLElement
    await user.type(within(discordCard).getByLabelText('OAuth Client ID (optional)'), 'oauth-id')
    await user.type(within(discordCard).getByLabelText('OAuth Client Secret (optional)'), 'oauth-secret')
    await user.click(screen.getByRole('button', { name: 'Save Discord' }))

    await waitFor(() => expect(requests).toEqual([{
      bot_token: 'discord-secret',
      oauth_client_id: 'oauth-id',
      oauth_client_secret: 'oauth-secret',
    }]))
    expect(token).toHaveValue('')
    expect(screen.getByText('Configuration saved.')).toBeInTheDocument()
  })

  it('requires confirmation before deleting a configured channel', async () => {
    const requests: string[] = []
    const saved = config('discord', {
      configured: true,
      state: 'ready',
      bot: { id: 'discord-bot-1', name: 'Octo bot', avatar_url: null },
      credential_hint: 'Configured',
    })
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      requests.push(`${init?.method ?? 'GET'} ${url}`)
      if (url === '/api/channels' && !init?.method) return json([saved, config('dingtalk')])
      if (url === '/api/channel-bindings') return json([])
      if (url.startsWith('/api/workspaces')) {
        return json({
          items: [],
          limit: 200,
          offset: 0,
          next_offset: null,
          truncated: false,
        })
      }
      if (url === '/api/devices') return json([])
      if (url === '/api/channels/discord' && init?.method === 'DELETE') {
        return new Response(null, { status: 204 })
      }
      throw new Error(`Unexpected request: ${init?.method ?? 'GET'} ${url}`)
    }))
    const user = userEvent.setup()

    renderPage()
    await user.click(await screen.findByRole('button', { name: 'Delete Discord configuration' }))
    expect(screen.getByRole('button', { name: 'Confirm deletion of Discord' })).toHaveFocus()
    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(screen.getByRole('button', { name: 'Delete Discord configuration' })).toHaveFocus()
    await user.click(screen.getByRole('button', { name: 'Delete Discord configuration' }))
    await user.click(screen.getByRole('button', { name: 'Confirm deletion of Discord' }))
    await waitFor(() => expect(requests).toContain('DELETE /api/channels/discord'))
  })

  it('creates channel bindings and shows bound workspaces and devices', async () => {
    const binding: ChannelBinding = {
      id: 'b1',
      platform: 'discord',
      chat_id: 'chan-99',
      display_name: '#backend',
      can_manage: true,
      workspaces: [{
        workspace_id: 'w1',
        workspace_name: 'docs',
        workspace_suffix: 'a1b2',
        access_policy: 'channel_members',
        available_in_member_dm: true,
        is_default: true,
        created_at: '2026-12-12T00:00:00Z',
      }],
      devices: [{
        device_id: 'd1',
        device_name: 'staging-box',
        shared_access: 'bound_channels_only',
        available_in_member_dm: true,
        created_at: '2026-12-12T00:00:00Z',
      }],
      members: [],
      created_at: '2026-12-12T00:00:00Z',
      updated_at: '2026-12-12T00:00:00Z',
    }
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/channels') return json([config('discord'), config('dingtalk')])
      if (url === '/api/channel-bindings' && !init?.method) return json([])
      if (url === '/api/channel-bindings' && init?.method === 'POST') return json(binding, 201)
      if (url.startsWith('/api/workspaces')) {
        return json({
          items: [
            {
              id: 'u1',
              name: 'Admin',
              type: 'personal',
              quota_bytes: 1024,
              bytes_used: 0,
              locked: false,
            },
            {
              id: 'w1',
              name: 'docs',
              suffix: 'a1b2',
              ref: 'docs@a1b2',
              type: 'shared',
              quota_bytes: 1024,
              bytes_used: 0,
              locked: false,
            },
          ],
          limit: 200,
          offset: 0,
          next_offset: null,
          truncated: false,
        })
      }
      if (url === '/api/devices') {
        return json([
          {
            id: 'd1',
            name: 'staging-box',
            scope: 'shared',
            status: 'online',
          },
        ])
      }
      throw new Error(`Unexpected request: ${init?.method ?? 'GET'} ${url}`)
    }))
    const user = userEvent.setup()

    renderPage()
    await user.type(await screen.findByLabelText('Chat ID'), 'chan-99')
    await user.type(screen.getByLabelText('Display name'), '#backend')
    await user.click(screen.getByRole('button', { name: 'Create binding' }))

    expect(await screen.findByText('#backend')).toBeInTheDocument()
    expect(screen.getAllByText('docs@a1b2').length).toBeGreaterThanOrEqual(2)
    expect(screen.getAllByText('staging-box').length).toBeGreaterThanOrEqual(2)
  })

  it('refetches immediately when the page regains focus', async () => {
    let loads = 0
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/channels') {
        loads += 1
        return json([
          config('discord', { configured: true, state: 'ready' }),
          config('dingtalk', { configured: true, state: 'ready' }),
        ])
      }
      if (url === '/api/channel-bindings') return json([])
      if (url.startsWith('/api/workspaces')) {
        return json({
          items: [],
          limit: 200,
          offset: 0,
          next_offset: null,
          truncated: false,
        })
      }
      if (url === '/api/devices') return json([])
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderPage()
    await screen.findByRole('heading', { name: 'Discord' })
    expect(loads).toBe(1)
    await act(async () => {
      window.dispatchEvent(new Event('focus'))
    })
    await waitFor(() => expect(loads).toBeGreaterThan(1))
  })
})

describe('channelRefetchInterval', () => {
  it('polls transitional states every 3 seconds, stable states every 30 seconds, and pauses while hidden', () => {
    expect(channelRefetchInterval([config('discord'), config('dingtalk')], true)).toBe(30_000)
    expect(channelRefetchInterval([
      config('discord', { configured: true, state: 'connecting' }),
      config('dingtalk'),
    ], true)).toBe(3_000)
    expect(channelRefetchInterval([
      config('discord', { configured: true, state: 'degraded' }),
      config('dingtalk'),
    ], true)).toBe(3_000)
    expect(channelRefetchInterval([
      config('discord', { configured: true, state: 'ready' }),
      config('dingtalk', { configured: true, state: 'ready' }),
    ], true)).toBe(30_000)
    expect(channelRefetchInterval([config('discord')], false)).toBe(false)
  })
})
