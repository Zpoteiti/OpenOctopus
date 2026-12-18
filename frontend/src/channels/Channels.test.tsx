import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { AdminChannelsPage, ChannelsPage } from './Channels'
import type { ChannelConfig } from './api'

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  })
}

function renderWithQuery(ui: React.ReactElement, initialEntry = '/channels') {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  return {
    client,
    ...render(
      <MemoryRouter initialEntries={[initialEntry]}>
        <QueryClientProvider client={client}>{ui}</QueryClientProvider>
      </MemoryRouter>,
    ),
  }
}

const baseChannels: ChannelConfig[] = [
  {
    channel: 'discord',
    configured: false,
    state: 'stopped',
    can_manage: true,
    bot: null,
    credential_hint: null,
    oauth_configured: false,
    last_error: null,
  },
  {
    channel: 'telegram',
    configured: false,
    state: 'stopped',
    can_manage: true,
    bot: null,
    credential_hint: null,
    oauth_configured: false,
    last_error: null,
  },
  {
    channel: 'slack',
    configured: false,
    state: 'stopped',
    can_manage: true,
    bot: null,
    credential_hint: null,
    oauth_configured: false,
    last_error: null,
  },
  {
    channel: 'wecom',
    configured: false,
    state: 'stopped',
    can_manage: true,
    bot: null,
    credential_hint: null,
    oauth_configured: false,
    last_error: null,
  },
]

function urlOf(input: string | URL | Request): string {
  return typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('AdminChannelsPage', () => {
  it('renders admin tabs and Discord, Telegram, Slack, WeCom cards with channel-specific fields', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: string | URL | Request) => {
        if (urlOf(input) === '/api/channels') return json(baseChannels)
        throw new Error(`Unexpected request: ${urlOf(input)}`)
      }),
    )

    renderWithQuery(<AdminChannelsPage />, '/admin/channels')

    const discordHeading = await screen.findByRole('heading', { name: 'Discord' })
    expect(screen.getByRole('link', { name: 'System configuration' })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Users' })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Shared MCP' })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Channels' })).toBeInTheDocument()

    const discordCard = discordHeading.closest('section')!
    const telegramCard = screen.getByRole('heading', { name: 'Telegram' }).closest('section')!
    const slackCard = screen.getByRole('heading', { name: 'Slack' }).closest('section')!
    const wecomCard = screen.getByRole('heading', { name: 'WeCom' }).closest('section')!

    expect(within(discordCard).getByLabelText('Bot Token')).toBeInTheDocument()
    expect(within(discordCard).getByLabelText('OAuth Client ID (optional)')).toBeInTheDocument()
    expect(within(discordCard).queryByLabelText('App-Level Token (xapp-)')).not.toBeInTheDocument()

    expect(within(telegramCard).getByLabelText('Bot Token')).toBeInTheDocument()
    expect(within(telegramCard).queryByLabelText('OAuth Client ID (optional)')).not.toBeInTheDocument()
    expect(within(telegramCard).queryByLabelText('App-Level Token (xapp-)')).not.toBeInTheDocument()

    expect(within(slackCard).getByLabelText('Bot Token')).toBeInTheDocument()
    expect(within(slackCard).getByLabelText('App-Level Token (xapp-)')).toBeInTheDocument()
    expect(within(slackCard).getByLabelText('OAuth Client ID (optional)')).toBeInTheDocument()

    expect(within(wecomCard).getByLabelText('Bot ID')).toBeInTheDocument()
    expect(within(wecomCard).getByLabelText('Bot Secret')).toBeInTheDocument()
    expect(within(wecomCard).queryByLabelText('Bot Token')).not.toBeInTheDocument()
    expect(within(wecomCard).queryByLabelText('OAuth Client ID (optional)')).not.toBeInTheDocument()
  })

  it('saves WeCom bot_id and bot_secret via PATCH /api/channels/wecom', async () => {
    const patchCalls: Array<{ url: string; body: unknown }> = []
    let wecomState: ChannelConfig = { ...baseChannels[3] }

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
        const url = urlOf(input)
        const method = init?.method ?? 'GET'
        if (url === '/api/channels' && method === 'GET') {
          return json([baseChannels[0], baseChannels[1], baseChannels[2], wecomState])
        }
        if (url === '/api/channels/wecom' && method === 'PATCH') {
          const body = JSON.parse(String(init?.body ?? '{}'))
          patchCalls.push({ url, body })
          wecomState = {
            ...wecomState,
            configured: true,
            state: 'ready',
            bot: { id: 'bot-123', name: 'OvO WeCom', avatar_url: null },
            credential_hint: 'Configured',
          }
          return json(wecomState)
        }
        throw new Error(`Unexpected request: ${method} ${url}`)
      }),
    )

    renderWithQuery(<AdminChannelsPage />, '/admin/channels')
    const wecomHeading = await screen.findByRole('heading', { name: 'WeCom' })
    const wecomCard = wecomHeading.closest('section')!
    const user = userEvent.setup()

    await user.type(within(wecomCard).getByLabelText('Bot ID'), 'bot-123')
    await user.type(within(wecomCard).getByLabelText('Bot Secret'), 'secret-xyz')
    await user.click(within(wecomCard).getByRole('button', { name: 'Save WeCom' }))

    await waitFor(() => {
      expect(patchCalls).toEqual([
        {
          url: '/api/channels/wecom',
          body: { bot_id: 'bot-123', bot_secret: 'secret-xyz' },
        },
      ])
    })
  })

  it('saves Slack bot_token and app_token via PATCH /api/channels/slack', async () => {
    const patchCalls: Array<{ url: string; body: unknown }> = []
    let slackState: ChannelConfig = { ...baseChannels[2] }

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
        const url = urlOf(input)
        const method = init?.method ?? 'GET'
        if (url === '/api/channels' && method === 'GET') {
          return json([baseChannels[0], baseChannels[1], slackState])
        }
        if (url === '/api/channels/slack' && method === 'PATCH') {
          const body = JSON.parse(String(init?.body ?? '{}'))
          patchCalls.push({ url, body })
          slackState = {
            ...slackState,
            configured: true,
            state: 'ready',
            bot: { id: 'U_BOT', name: 'OvO Slack', avatar_url: null },
            credential_hint: 'Configured',
          }
          return json(slackState)
        }
        throw new Error(`Unexpected request: ${method} ${url}`)
      }),
    )

    renderWithQuery(<AdminChannelsPage />, '/admin/channels')
    const slackHeading = await screen.findByRole('heading', { name: 'Slack' })
    const slackCard = slackHeading.closest('section')!
    const user = userEvent.setup()

    await user.type(within(slackCard).getByLabelText('Bot Token'), 'xoxb-secret-4321')
    await user.type(within(slackCard).getByLabelText('App-Level Token (xapp-)'), 'xapp-secret-9999')
    await user.click(within(slackCard).getByRole('button', { name: 'Save Slack' }))

    await waitFor(() => {
      expect(patchCalls).toEqual([
        {
          url: '/api/channels/slack',
          body: { bot_token: 'xoxb-secret-4321', app_token: 'xapp-secret-9999' },
        },
      ])
    })
  })

  it('requires confirmation before deleting Discord configuration', async () => {
    const methods: string[] = []
    let discordState: ChannelConfig = {
      ...baseChannels[0],
      configured: true,
      state: 'ready',
      bot: { id: '1', name: 'OvO', avatar_url: null },
      credential_hint: 'Configured',
    }

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
        const url = urlOf(input)
        const method = init?.method ?? 'GET'
        if (url === '/api/channels' && method === 'GET') {
          return json([discordState, baseChannels[1], baseChannels[2]])
        }
        if (url === '/api/channels/discord' && method === 'DELETE') {
          methods.push(method)
          discordState = { ...baseChannels[0] }
          return new Response(null, { status: 204 })
        }
        throw new Error(`Unexpected request: ${method} ${url}`)
      }),
    )

    renderWithQuery(<AdminChannelsPage />, '/admin/channels')
    const deleteBtn = await screen.findByRole('button', { name: 'Delete Discord configuration' })
    const user = userEvent.setup()

    await user.click(deleteBtn)
    expect(methods).toEqual([])
    const confirmBtn = await screen.findByRole('button', { name: 'Confirm deletion of Discord' })
    await user.click(confirmBtn)

    await waitFor(() => expect(methods).toEqual(['DELETE']))
  })

  it('sanitizes degraded errors and supports retrying failed list requests and focus refetch', async () => {
    let attempts = 0
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: string | URL | Request) => {
        if (urlOf(input) !== '/api/channels') throw new Error(`Unexpected: ${urlOf(input)}`)
        attempts += 1
        if (attempts === 1) {
          return json({ code: 'internal_error', message: 'Upstream down' }, 500)
        }
        return json([
          {
            ...baseChannels[0],
            configured: true,
            state: 'degraded',
            last_error: {
              code: 'CHANNEL_CREDENTIALS_INVALID',
              message: 'Authentication failed. Check your bot token. raw=secret_token_value',
              at: '2026-12-16T00:00:00Z',
            },
          },
          baseChannels[1],
          baseChannels[2],
        ])
      }),
    )

    renderWithQuery(<AdminChannelsPage />, '/admin/channels')
    const retryBtn = await screen.findByRole('button', { name: 'Retry' })
    const user = userEvent.setup()
    await user.click(retryBtn)

    expect(await screen.findByRole('heading', { name: 'Discord' })).toBeInTheDocument()
    expect(screen.queryByText(/secret_token_value/)).not.toBeInTheDocument()

    window.dispatchEvent(new Event('focus'))
    await waitFor(() => expect(attempts).toBeGreaterThanOrEqual(3))
  })
})

describe('ChannelsPage', () => {
  it('shows My chat accounts and Channel bindings without any bot credential inputs', async () => {
    const deleteCalls: string[] = []
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
        const url = urlOf(input)
        const method = init?.method ?? 'GET'
        if (url === '/api/channels') {
          return json([
            {
              ...baseChannels[0],
              configured: true,
              state: 'ready',
              oauth_configured: true,
              bot: { id: 'b1', name: 'OvO', avatar_url: null },
            },
            {
              ...baseChannels[1],
              configured: true,
              state: 'ready',
              oauth_configured: false,
              bot: { id: 'b2', name: 'OvO TG', avatar_url: null },
            },
            {
              ...baseChannels[2],
              configured: true,
              state: 'ready',
              oauth_configured: true,
              bot: { id: 'b3', name: 'OvO Slack', avatar_url: null },
            },
          ])
        }
        if (url === '/api/me/identities') {
          return json([
            {
              id: 'id-1',
              platform: 'discord',
              platform_user_id: '815971492167942155',
              platform_username: 'alice',
              linked_at: '2026-12-16T00:00:00Z',
            },
          ])
        }
        if (url === '/api/channels/wechat/personal') {
          return json({ status: 'disconnected' })
        }
        if (url === '/api/channel-bindings') {
          return json([])
        }
        if (url === '/api/me/identities/discord' && method === 'DELETE') {
          deleteCalls.push(url)
          return new Response(null, { status: 204 })
        }
        throw new Error(`Unexpected request: ${method} ${url}`)
      }),
    )

    renderWithQuery(<ChannelsPage />, '/channels')

    expect(await screen.findByRole('heading', { name: 'My chat accounts' })).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Channel bindings' })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Manage bots' })).toHaveAttribute(
      'href',
      '/admin/channels',
    )

    expect(screen.queryByLabelText('Bot Token')).not.toBeInTheDocument()
    expect(screen.queryByLabelText('App-Level Token (xapp-)')).not.toBeInTheDocument()

    expect(screen.getByText(/Linked: alice/)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Connect Slack via OAuth' })).toHaveAttribute(
      'href',
      '/api/channels/slack/oauth/start?redirect_path=%2Fchannels',
    )
    expect(screen.getAllByText(/\/link/).length).toBeGreaterThanOrEqual(2)

    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Unlink Discord' }))
    await waitFor(() => expect(deleteCalls).toEqual(['/api/me/identities/discord']))
  })

  it('saves group reply mode and guidance on a channel binding', async () => {
    const patchBodies: unknown[] = []
    const binding = {
      id: 'binding-1',
      platform: 'discord',
      chat_id: 'channel-1',
      display_name: 'Ops room',
      default_workspace_id: null,
      group_mode: 'mention',
      group_reply_guidance: null,
      can_manage: true,
      workspaces: [],
      devices: [],
      members: [],
      created_at: '2026-12-18T00:00:00Z',
      updated_at: '2026-12-18T00:00:00Z',
    }
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
        const url = urlOf(input)
        const method = init?.method ?? 'GET'
        if (url === '/api/channels') return json([])
        if (url === '/api/me/identities') return json([])
        if (url === '/api/channels/wechat/personal') return json({ status: 'disconnected' })
        if (url === '/api/channel-bindings' && method === 'GET') return json([binding])
        if (url === '/api/channel-bindings/binding-1' && method === 'PATCH') {
          patchBodies.push(JSON.parse(String(init?.body)))
          return json({
            ...binding,
            group_mode: 'ai_decides',
            group_reply_guidance: '只回答技术问题',
          })
        }
        throw new Error(`Unexpected request: ${method} ${url}`)
      }),
    )
    const user = userEvent.setup()
    renderWithQuery(<ChannelsPage />, '/channels')
    await screen.findByText('Ops room')
    await user.selectOptions(
      screen.getByLabelText('When should OvO reply?'),
      'ai_decides',
    )
    await user.type(
      screen.getByLabelText('Group participation guidance (optional)'),
      '只回答技术问题',
    )
    await user.click(screen.getByRole('button', { name: 'Save reply settings' }))
    await waitFor(() =>
      expect(patchBodies).toEqual([
        { group_mode: 'ai_decides', group_reply_guidance: '只回答技术问题' },
      ]),
    )
  })

  it('hides Manage bots and binding form for non-admin users, and lists discord/telegram/slack/wecom for admins', async () => {
    const nonAdminChannels = baseChannels.map((c) => ({ ...c, can_manage: false }))
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: string | URL | Request) => {
        const url = urlOf(input)
        if (url === '/api/channels') return json(nonAdminChannels)
        if (url === '/api/me/identities') return json([])
        if (url === '/api/channels/wechat/personal') return json({ status: 'disconnected' })
        if (url === '/api/channel-bindings') return json([])
        throw new Error(`Unexpected request: ${url}`)
      }),
    )

    const { unmount } = renderWithQuery(<ChannelsPage />, '/channels')
    await screen.findByRole('heading', { name: 'My chat accounts' })
    expect(screen.queryByRole('link', { name: 'Manage bots' })).not.toBeInTheDocument()
    unmount()

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: string | URL | Request) => {
        const url = urlOf(input)
        if (url === '/api/channels') return json(baseChannels)
        if (url === '/api/me/identities') return json([])
        if (url === '/api/channels/wechat/personal') return json({ status: 'disconnected' })
        if (url === '/api/channel-bindings') return json([])
        throw new Error(`Unexpected request: ${url}`)
      }),
    )

    renderWithQuery(<ChannelsPage />, '/channels')
    await screen.findByRole('heading', { name: 'Channel bindings' })
    const selects = screen.getAllByRole('combobox')
    const optionValues = Array.from(selects[0].querySelectorAll('option')).map((o) =>
      o.getAttribute('value'),
    )
    expect(optionValues).toEqual(expect.arrayContaining(['discord', 'telegram', 'slack', 'wecom']))
    expect(optionValues).not.toContain('dingtalk')
  })

  it('connects and disconnects Personal WeChat via QR flow', async () => {
    let wechatState: {
      status: 'disconnected' | 'connected'
      ilink_user_id?: string
      ilink_bot_id?: string
    } = { status: 'disconnected' }

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
        const url = urlOf(input)
        const method = init?.method ?? 'GET'
        if (url === '/api/channels') return json(baseChannels)
        if (url === '/api/me/identities') return json([])
        if (url === '/api/channel-bindings') return json([])
        if (url === '/api/channels/wechat/personal' && method === 'GET') {
          return json(wechatState)
        }
        if (url === '/api/channels/wechat/personal/qr' && method === 'POST') {
          return json({
            session_id: 'qr-session-1',
            qrcode_data_uri: 'data:image/svg+xml;utf8,%3Csvg%3E%3C/svg%3E',
            qrcode_url: 'https://liteapp.weixin.qq.com/q/test',
            expires_at: '2026-12-16T01:00:00Z',
          })
        }
        if (url === '/api/channels/wechat/personal/qr/qr-session-1' && method === 'GET') {
          wechatState = {
            status: 'connected',
            ilink_user_id: 'wx-user-1',
            ilink_bot_id: 'wx-bot-1',
          }
          return json({
            status: 'confirmed',
            connection: wechatState,
          })
        }
        if (url === '/api/channels/wechat/personal' && method === 'DELETE') {
          wechatState = { status: 'disconnected' }
          return new Response(null, { status: 204 })
        }
        throw new Error(`Unexpected request: ${method} ${url}`)
      }),
    )

    renderWithQuery(<ChannelsPage />, '/channels')
    const connectBtn = await screen.findByRole('button', { name: 'Connect WeChat' })
    const user = userEvent.setup()
    await user.click(connectBtn)

    expect(await screen.findByAltText('Personal WeChat login QR code')).toBeInTheDocument()
    expect(await screen.findByText('wx-user-1', {}, { timeout: 3500 })).toBeInTheDocument()
    expect(screen.getByText('wx-bot-1')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Disconnect WeChat' }))
    expect(await screen.findByRole('button', { name: 'Connect WeChat' })).toBeInTheDocument()
  })
})
