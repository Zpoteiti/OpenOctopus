import { afterEach, describe, expect, it, vi } from 'vitest'

import worker, { isServerPath } from './worker'

const SERVER = 'https://server.internal.example'

function createEnv(origin: string | null = SERVER) {
  const assetFetch = vi.fn(async () => new Response('asset', { status: 200 }))
  return {
    env: origin === null ? { ASSETS: { fetch: assetFetch } } : { ASSETS: { fetch: assetFetch }, ORIGIN: origin },
    assetFetch,
  }
}

afterEach(() => vi.unstubAllGlobals())

describe('worker routing', () => {
  it('proxies WebSockets, installers, health, and API requests to the server', async () => {
    const fetchMock = vi.fn(async (_request: Request) => {
      void _request
      return new Response('proxied', { status: 200 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { env, assetFetch } = createEnv()

    const wsResponse = await worker.fetch(
      new Request('https://openoctopus.yzzyc.workers.dev/ws/device?token=dev-token', {
        headers: { Upgrade: 'websocket' },
      }),
      env,
    )
    expect(await wsResponse.text()).toBe('proxied')
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const forwardedWs = fetchMock.mock.calls[0]![0]
    expect(forwardedWs).toBeInstanceOf(Request)
    expect(forwardedWs.url).toBe(`${SERVER}/ws/device?token=dev-token`)
    expect(forwardedWs.headers.get('Upgrade')).toBe('websocket')
    expect(forwardedWs.headers.get('X-Forwarded-Host')).toBe(
      'openoctopus.yzzyc.workers.dev',
    )
    expect(forwardedWs.headers.get('X-Forwarded-Proto')).toBe('https')

    for (const path of ['/api/me', '/api/devices', '/health', '/install.sh', '/install.ps1']) {
      fetchMock.mockClear()
      const response = await worker.fetch(
        new Request(`https://openoctopus.yzzyc.workers.dev${path}`),
        env,
      )
      expect(await response.text()).toBe('proxied')
      expect(fetchMock).toHaveBeenCalledTimes(1)
      const forwarded = fetchMock.mock.calls[0]![0]
      expect(forwarded.url).toBe(`${SERVER}${path}`)
      expect(forwarded.headers.get('X-Forwarded-Host')).toBe(
        'openoctopus.yzzyc.workers.dev',
      )
      expect(forwarded.headers.get('X-Forwarded-Proto')).toBe('https')
    }

    fetchMock.mockClear()
    const postRequest = new Request('https://openoctopus.yzzyc.workers.dev/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
    })
    await worker.fetch(postRequest, env)
    const forwardedPost = fetchMock.mock.calls[0]![0]
    expect(forwardedPost.method).toBe('POST')
    expect(forwardedPost.headers.get('Content-Type')).toBe('application/json')

    expect(assetFetch).not.toHaveBeenCalled()
  })

  it('fails closed with 503 when ORIGIN is missing or invalid', async () => {
    const fetchMock = vi.fn(async (_request: Request) => {
      void _request
      return new Response('proxied')
    })
    vi.stubGlobal('fetch', fetchMock)

    for (const origin of [null, '', '   ', 'not-a-url', 'ftp://server.example']) {
      const { env, assetFetch } = createEnv(origin)
      const response = await worker.fetch(
        new Request('https://openoctopus.yzzyc.workers.dev/health'),
        env,
      )
      expect(response.status).toBe(503)
      expect(await response.text()).toContain('origin is not configured')
      expect(assetFetch).not.toHaveBeenCalled()
    }
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('normalizes a trailing slash in ORIGIN', async () => {
    const fetchMock = vi.fn(async (_request: Request) => {
      void _request
      return new Response('proxied')
    })
    vi.stubGlobal('fetch', fetchMock)
    const { env } = createEnv('https://server.internal.example/')

    await worker.fetch(new Request('https://openoctopus.yzzyc.workers.dev/api/me'), env)

    expect(fetchMock.mock.calls[0]![0].url).toBe(`${SERVER}/api/me`)
  })

  it('serves SPA and static asset paths locally', async () => {
    const fetchMock = vi.fn(async (_request: Request) => {
      void _request
      return new Response('proxied')
    })
    vi.stubGlobal('fetch', fetchMock)
    const { env, assetFetch } = createEnv()

    for (const path of ['/', '/devices', '/assets/app.js', '/install.sh.bak', '/wsfoo']) {
      const response = await worker.fetch(
        new Request(`https://openoctopus.yzzyc.workers.dev${path}`),
        env,
      )
      expect(await response.text()).toBe('asset')
    }

    expect(assetFetch).toHaveBeenCalledTimes(5)
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('classifies only server-owned path prefixes', () => {
    for (const path of ['/api', '/api/me', '/health', '/install.sh', '/install.ps1', '/ws', '/ws/device']) {
      expect(isServerPath(path)).toBe(true)
    }
    for (const path of ['/apiary', '/healthz', '/install.sh.txt', '/wss', '/']) {
      expect(isServerPath(path)).toBe(false)
    }
  })
})
