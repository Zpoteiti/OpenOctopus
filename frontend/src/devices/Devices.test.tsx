import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { AuthenticatedUserContext } from '../auth/context'
import i18n from '../i18n'
import { DeviceDetailPage, DeviceListPage } from './Devices'

const device = {
  id: '24a26586-0347-45a7-9bc0-bb5bc98988dc',
  name: 'laptop-cn',
  owner_id: 'owner-1',
  owner_name: 'Yucheng',
  role: 'owner' as const,
  can_manage: true,
  can_edit_mcp: true,
  workspace_path: '~/openoctopus/workspace',
  restrict_to_workspace: true,
  allow_exec: true,
  allow_file_write: true,
  allow_web_fetch: true,
  ssrf_denylist: ['127.0.0.0/8'],
  shell_timeout_max: 600,
  env_allowlist: ['PATH', 'LANG'],
  config_revision: 7,
  mcp_config_count: 1,
  mcp_enabled_capability_count: 4,
  mcp_provider_visible_capability_count: 4,
  mcp_suppressed_capability_count: 0,
  mcp_catalog_digest: 'a'.repeat(64),
  online: true,
  token_hint: 'openoct…8m2k',
  created_at: '2026-08-26T12:00:00Z',
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

function renderPage(node: React.ReactNode, path = '/devices'): QueryClient {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>{node}</MemoryRouter>
    </QueryClientProvider>,
  )
  return client
}

afterEach(() => vi.unstubAllGlobals())

beforeEach(async () => {
  await i18n.changeLanguage('en')
})

describe('device pages', () => {
  it('links Client downloads to the published GitHub releases', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/devices') return json([])
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderPage(<DeviceListPage />)
    const download = await screen.findByRole('link', { name: 'Download Client' })
    expect(download).toHaveAttribute('href', 'https://github.com/Zpoteiti/OpenOctopus/releases')
    expect(download).toHaveAttribute('target', '_blank')
  })

  it('lists real device fields and reveals a newly issued token once', async () => {
    const requests: Array<{ url: string; init?: RequestInit }> = []
    const pairingPayload = {
      code: 'openoctopus_pair_once',
      expires_at: '2026-12-14T10:10:00Z',
      expires_in_seconds: 600,
      device_name: 'laptop-cn',
      server_url: 'https://oo.example.com',
      commands: {
        unix: "curl -fsSL 'https://oo.example.com/install.sh' | bash -s -- --server 'https://oo.example.com' --pair-code 'openoctopus_pair_once'",
        powershell: "& ([scriptblock]::Create((irm 'https://oo.example.com/install.ps1'))) -Server 'https://oo.example.com' -PairCode 'openoctopus_pair_once'",
      },
    }
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      requests.push({ url, init })
      if (url === '/api/devices' && init?.method === 'POST') {
        return json({ token: 'openoctopus_dev_secret', device }, 201)
      }
      if (url === '/api/devices/laptop-cn/pairing-codes' && init?.method === 'POST') {
        return json(pairingPayload, 201)
      }
      if (url === '/api/devices') return json([device])
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderPage(<DeviceListPage />)
    const deviceLink = await screen.findByRole('link', { name: /laptop-cn/ })
    expect(deviceLink).toBeInTheDocument()
    expect(deviceLink.closest('.settings-stack')).not.toBeNull()
    expect(screen.getByText('Online')).toBeInTheDocument()

    const user = userEvent.setup()
    const writeText = vi.spyOn(navigator.clipboard, 'writeText')
    expect(screen.getByText(window.location.origin)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Copy server address' }))
    expect(writeText).toHaveBeenCalledWith(window.location.origin)
    expect(await screen.findByRole('button', { name: 'Address copied' })).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Add device' }))
    await user.type(screen.getByLabelText('Device name'), 'Devbox')
    await user.click(screen.getByRole('button', { name: 'Create device' }))

    expect(await screen.findByText(pairingPayload.commands.unix)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Copy command' }))
    expect(writeText).toHaveBeenCalledWith(pairingPayload.commands.unix)
    expect(await screen.findByRole('button', { name: 'Command copied' })).toBeInTheDocument()

    await user.click(screen.getByRole('tab', { name: 'Windows (PowerShell)' }))
    expect(screen.getByText(pairingPayload.commands.powershell)).toBeInTheDocument()

    expect(await screen.findByText('openoctopus_dev_secret')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Copy token' }))
    expect(writeText).toHaveBeenCalledWith('openoctopus_dev_secret')
    expect(await screen.findByRole('button', { name: 'Token copied' })).toBeInTheDocument()
    const create = requests.find((request) => request.url === '/api/devices' && request.init?.method === 'POST')
    expect(JSON.parse(String(create?.init?.body))).toMatchObject({
      name: 'Devbox',
      workspace_path: '~/openoctopus/workspace',
      allow_exec: true,
      allow_file_write: true,
      allow_web_fetch: true,
    })
  })

  it('toggles hard capability switches in real time from the device panel', async () => {
    const patches: Array<Record<string, unknown>> = []
    let current = { ...device }
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/devices') return json([current])
      if (url === '/api/devices/laptop-cn/config' && init?.method === 'PATCH') {
        const body = JSON.parse(String(init.body)) as Record<string, unknown>
        patches.push(body)
        current = {
          ...current,
          allow_exec: body.allow_exec === undefined ? current.allow_exec : Boolean(body.allow_exec),
          allow_file_write: body.allow_file_write === undefined ? current.allow_file_write : Boolean(body.allow_file_write),
          allow_web_fetch: body.allow_web_fetch === undefined ? current.allow_web_fetch : Boolean(body.allow_web_fetch),
          config_revision: current.config_revision + 1,
        }
        return json({ device: { name: device.name, online: true, config_revision: current.config_revision }, mcp_servers: [], mcp_catalog_digest: 'b'.repeat(64), mcp_discovered: {} })
      }
      if (url === '/api/devices/laptop-cn/config') {
        return json({ device: { name: device.name, online: true, config_revision: current.config_revision }, mcp_servers: [], mcp_catalog_digest: 'a'.repeat(64), mcp_discovered: {} })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderPage(
      <Routes><Route path="/devices/:name" element={<DeviceDetailPage />} /></Routes>,
      '/devices/laptop-cn',
    )
    const user = userEvent.setup()
    const execToggle = await screen.findByTestId('device-allow-exec')
    expect(execToggle).toBeChecked()
    await user.click(execToggle)

    await waitFor(() => expect(patches).toHaveLength(1))
    expect(patches[0]).toMatchObject({ base_config_revision: 7, allow_exec: false })
    await waitFor(() =>
      expect(screen.getByTestId('device-allow-exec')).not.toBeChecked(),
    )
  })

  it('marks an all-switches-off device as pure read-only', async () => {
    const readOnlyDevice = {
      ...device,
      allow_exec: false,
      allow_file_write: false,
      allow_web_fetch: false,
    }
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/devices') return json([readOnlyDevice])
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderPage(<DeviceListPage />)
    expect(await screen.findByText('Pure read-only')).toBeInTheDocument()
  })

  it('saves device policy with the current config revision and shows cross-platform path help', async () => {
    const patches: unknown[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/devices') return json([device])
      if (url === '/api/devices/laptop-cn/config' && init?.method === 'PATCH') {
        patches.push(JSON.parse(String(init.body)))
        return json({ device: { name: device.name, online: true, config_revision: 8 }, mcp_servers: [], mcp_catalog_digest: 'b'.repeat(64), mcp_discovered: {} })
      }
      if (url === '/api/devices/laptop-cn/config') {
        return json({ device: { name: device.name, online: true, config_revision: 7 }, mcp_servers: [], mcp_catalog_digest: 'a'.repeat(64), mcp_discovered: {} })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderPage(
      <Routes><Route path="/devices/:name" element={<DeviceDetailPage />} /></Routes>,
      '/devices/laptop-cn',
    )
    const user = userEvent.setup()
    expect(await screen.findByDisplayValue('~/openoctopus/workspace')).toBeInTheDocument()
    expect(screen.getByText('Device information').closest('.card')?.parentElement).toHaveClass('settings-stack')
    const help = screen.getByRole('button', { name: 'View path examples for each operating system' })
    expect(help).toHaveAttribute('title', expect.stringContaining('Windows'))
    await user.clear(screen.getByLabelText('Maximum shell runtime (seconds)'))
    await user.type(screen.getByLabelText('Maximum shell runtime (seconds)'), '900')
    await user.click(screen.getByRole('button', { name: 'Save device configuration' }))

    await waitFor(() => expect(patches).toHaveLength(1))
    expect(patches[0]).toMatchObject({ base_config_revision: 7, shell_timeout_max: 900 })
  })

  it('keeps the policy form revision frozen while a dirty form is refetched', async () => {
    const patches: unknown[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/devices') return json([device])
      if (url === '/api/devices/laptop-cn/config' && init?.method === 'PATCH') {
        patches.push(JSON.parse(String(init.body)))
        return json({ device: { name: device.name, online: true, config_revision: 8 }, mcp_servers: [], mcp_catalog_digest: 'b'.repeat(64), mcp_discovered: {} })
      }
      if (url === '/api/devices/laptop-cn/config') {
        return json({ device: { name: device.name, online: true, config_revision: 7 }, mcp_servers: [], mcp_catalog_digest: 'a'.repeat(64), mcp_discovered: {} })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))

    const client = renderPage(
      <Routes><Route path="/devices/:name" element={<DeviceDetailPage />} /></Routes>,
      '/devices/laptop-cn',
    )
    const user = userEvent.setup()
    const timeout = await screen.findByLabelText('Maximum shell runtime (seconds)')
    await user.clear(timeout)
    await user.type(timeout, '900')
    client.setQueryData(['devices'], [{ ...device, config_revision: 8, shell_timeout_max: 1200 }])
    client.setQueryData(['device-config', 'laptop-cn'], { device: { name: device.name, online: true, config_revision: 8 }, mcp_servers: [], mcp_catalog_digest: 'b'.repeat(64), mcp_discovered: {} })
    await user.click(screen.getByRole('button', { name: 'Save device configuration' }))

    await waitFor(() => expect(patches).toHaveLength(1))
    expect(patches[0]).toMatchObject({ base_config_revision: 7, shell_timeout_max: 900 })
  })

  it('freezes the policy revision when a field is focused before a refetch', async () => {
    const patches: unknown[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/devices') return json([device])
      if (url === '/api/devices/laptop-cn/config' && init?.method === 'PATCH') {
        patches.push(JSON.parse(String(init.body)))
        return json({ device: { name: device.name, online: true, config_revision: 8 }, mcp_servers: [], mcp_catalog_digest: 'b'.repeat(64), mcp_discovered: {} })
      }
      if (url === '/api/devices/laptop-cn/config') {
        return json({ device: { name: device.name, online: true, config_revision: 7 }, mcp_servers: [], mcp_catalog_digest: 'a'.repeat(64), mcp_discovered: {} })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))

    const client = renderPage(
      <Routes><Route path="/devices/:name" element={<DeviceDetailPage />} /></Routes>,
      '/devices/laptop-cn',
    )
    const user = userEvent.setup()
    const timeout = await screen.findByLabelText('Maximum shell runtime (seconds)')
    await user.click(timeout)
    client.setQueryData(['devices'], [{ ...device, config_revision: 8, shell_timeout_max: 1200 }])
    client.setQueryData(['device-config', 'laptop-cn'], { device: { name: device.name, online: true, config_revision: 8 }, mcp_servers: [], mcp_catalog_digest: 'b'.repeat(64), mcp_discovered: {} })
    await user.clear(timeout)
    await user.type(timeout, '900')
    await user.click(screen.getByRole('button', { name: 'Save device configuration' }))

    await waitFor(() => expect(patches).toHaveLength(1))
    expect(patches[0]).toMatchObject({ base_config_revision: 7, shell_timeout_max: 900 })
  })

  it('navigates to the canonical name returned by a successful rename', async () => {
    let renamed = false
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/devices') return json([renamed ? { ...device, name: 'laptop-us', config_revision: 8 } : device])
      if (url === '/api/devices/laptop-cn/config' && init?.method === 'PATCH') {
        renamed = true
        return json({ device: { name: 'laptop-us', online: true, config_revision: 8 }, mcp_servers: [], mcp_catalog_digest: 'b'.repeat(64), mcp_discovered: {} })
      }
      if (url === '/api/devices/laptop-cn/config') {
        return json({ device: { name: device.name, online: true, config_revision: 7 }, mcp_servers: [], mcp_catalog_digest: 'a'.repeat(64), mcp_discovered: {} })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderPage(
      <Routes>
        <Route path="/devices/:name" element={<DeviceDetailPage />} />
        <Route path="/devices/laptop-us" element={<p>canonical destination</p>} />
      </Routes>,
      '/devices/laptop-cn',
    )
    const user = userEvent.setup()
    const name = await screen.findByLabelText('Device name')
    await user.clear(name)
    await user.type(name, 'Laptop US')
    await user.click(screen.getByRole('button', { name: 'Save device configuration' }))

    expect(await screen.findByText('canonical destination')).toBeInTheDocument()
  })

  it('requires confirmation before invalidating the current device token', async () => {
    let rotations = 0
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/devices') return json([device])
      if (url === '/api/devices/laptop-cn/config') {
        return json({ device: { name: device.name, online: true, config_revision: 7 }, mcp_servers: [], mcp_catalog_digest: 'a'.repeat(64), mcp_discovered: {} })
      }
      if (url === '/api/devices/laptop-cn/regenerate-token' && init?.method === 'POST') {
        rotations += 1
        return json({ token: 'replacement-device-token' })
      }
      if (url === '/api/devices/laptop-cn/pairing-codes' && init?.method === 'POST') {
        return json({
          code: 'openoctopus_pair_detail',
          expires_at: '2026-12-14T10:15:00Z',
          expires_in_seconds: 600,
          device_name: 'laptop-cn',
          server_url: 'https://oo.example.com',
          commands: {
            unix: "curl -fsSL 'https://oo.example.com/install.sh' | bash -s -- --server 'https://oo.example.com' --pair-code 'openoctopus_pair_detail'",
            powershell: "& ([scriptblock]::Create((irm 'https://oo.example.com/install.ps1'))) -Server 'https://oo.example.com' -PairCode 'openoctopus_pair_detail'",
          },
        }, 201)
      }
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderPage(
      <Routes><Route path="/devices/:name" element={<DeviceDetailPage />} /></Routes>,
      '/devices/laptop-cn',
    )
    const user = userEvent.setup()
    const writeText = vi.spyOn(navigator.clipboard, 'writeText')
    await user.click(await screen.findByRole('button', { name: 'Generate 10-minute pairing command' }))
    expect(await screen.findByText(/openoctopus_pair_detail/)).toBeInTheDocument()
    expect(screen.getByText('https://oo.example.com')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Copy server address' }))
    expect(writeText).toHaveBeenCalledWith('https://oo.example.com')

    await user.click(await screen.findByRole('button', { name: 'Regenerate Token' }))

    expect(rotations).toBe(0)
    expect(screen.getByText('Regenerating immediately invalidates the old token and disconnects the Client.')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Confirm token regeneration' }))

    const regeneratedToken = await screen.findByText('replacement-device-token')
    expect(regeneratedToken).toBeInTheDocument()
    expect(regeneratedToken.closest('.card')).toBe(screen.getByText('Token and device').closest('.card'))
    expect(rotations).toBe(1)
  })

  it('handles device config queries alongside grants and read-only viewer/editor roles', async () => {
    const admin = { id: 'admin-1', email: 'admin@test.com', name: 'Admin', is_admin: true, email_verified: true, timezone: 'UTC', created_at: '' }
    const grantedViewer = {
      ...device,
      id: 'viewer-1',
      name: 'team-viewer',
      owner_id: 'owner-2',
      owner_name: 'Alice',
      role: 'viewer' as const,
      can_manage: false,
      can_edit_mcp: false,
    }
    const grantedEditor = {
      ...device,
      id: 'editor-1',
      name: 'team-editor',
      owner_id: 'owner-2',
      owner_name: 'Alice',
      role: 'editor' as const,
      can_manage: false,
      can_edit_mcp: true,
    }
    const posts: unknown[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/devices' && init?.method === 'POST') {
        const payload = JSON.parse(String(init.body))
        posts.push(payload)
        return json({ token: 'openoctopus_dev_shared', device: { ...device, name: 'team-runner' } }, 201)
      }
      if (url === '/api/devices/team-runner/pairing-codes' && init?.method === 'POST') {
        return json({
          code: 'openoctopus_pair_team',
          expires_at: '2026-12-14T10:15:00Z',
          expires_in_seconds: 600,
          device_name: 'team-runner',
          server_url: 'https://oo.example.com',
          commands: {
            unix: 'curl -fsSL https://oo.example.com/install.sh | bash -s -- --server https://oo.example.com --pair-code openoctopus_pair_team',
            powershell: "& ([scriptblock]::Create((irm 'https://oo.example.com/install.ps1'))) -Server 'https://oo.example.com' -PairCode 'openoctopus_pair_team'",
          },
        }, 201)
      }
      if (url === '/api/devices') return json([grantedViewer, grantedEditor])
      if (url === '/api/devices/team-editor/config') {
        return json({ device: { name: 'team-editor', online: true, config_revision: 1 }, mcp_servers: [], mcp_catalog_digest: 'a'.repeat(64), mcp_discovered: {} })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))

    const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    render(
      <QueryClientProvider client={client}>
        <AuthenticatedUserContext.Provider value={admin}>
          <MemoryRouter initialEntries={['/devices']}><DeviceListPage /></MemoryRouter>
        </AuthenticatedUserContext.Provider>
      </QueryClientProvider>,
    )
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Add device' }))
    await user.type(screen.getByLabelText('Device name'), 'Team Runner')
    await user.click(screen.getByRole('button', { name: 'Create device' }))

    await waitFor(() => expect(posts).toHaveLength(1))
    expect(posts[0]).toMatchObject({ name: 'Team Runner' })

    renderPage(
      <Routes><Route path="/devices/:name" element={<DeviceDetailPage />} /></Routes>,
      '/devices/team-viewer',
    )
    expect(await screen.findByText('Viewer access: read-only inside the device workspace path.')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Save device configuration' })).not.toBeInTheDocument()
    expect(screen.queryByText('Manage Device MCP →')).not.toBeInTheDocument()

    renderPage(
      <Routes><Route path="/devices/:name" element={<DeviceDetailPage />} /></Routes>,
      '/devices/team-editor',
    )
    expect(await screen.findByText('Editor access: can run commands and manage Device MCP, while security settings and grants remain owner-only.')).toBeInTheDocument()
    expect(screen.getByText('Manage Device MCP →')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Save device configuration' })).not.toBeInTheDocument()
  })

})
