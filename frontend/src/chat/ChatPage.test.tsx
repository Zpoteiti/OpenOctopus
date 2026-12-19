import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { createMemoryRouter, MemoryRouter, Route, RouterProvider, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { AuthenticatedUserContext } from '../auth/context'
import i18n from '../i18n'
import { ChatPage } from './ChatPage'

const baseSession = {
  id: '11111111-1111-4111-8111-111111111111',
  user_id: 'user-1',
  session_key: 'web:11111111-1111-4111-8111-111111111111',
  channel: 'web',
  chat_id: '11111111-1111-4111-8111-111111111111',
  title: 'New chat',
  last_inbound_at: '2026-08-26T10:00:00Z',
  unread: false,
  cancel_requested: false,
  created_at: '2026-08-26T10:00:00Z',
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

function history(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  const result: Record<string, unknown> = {
    messages: [],
    pending_messages: [],
    status: 'idle',
    active_turn_id: null,
    last_message_id: null,
    pending_count: 0,
    active_delegate_count: 0,
    has_more_before: false,
    ...overrides,
  }
  for (const key of ['messages', 'pending_messages']) {
    const rows = result[key]
    if (Array.isArray(rows)) {
      result[key] = rows.map((row) => (
        row && typeof row === 'object'
          ? { attachment_refs: [], ...row }
          : row
      ))
    }
  }
  return result
}

function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((next) => { resolve = next })
  return { promise, resolve }
}

function delayedFile(name: string, header: Promise<ArrayBuffer>): File {
  const file = new File(['data'], name, { type: 'text/plain' })
  Object.defineProperty(file, 'slice', {
    value: () => ({ arrayBuffer: () => header }),
  })
  return file
}

function renderChat(path: string, pollIntervalMs = 5, idFactory?: () => string): void {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/chat" element={<ChatPage pollIntervalMs={pollIntervalMs} idFactory={idFactory} />} />
          <Route path="/chat/:sessionId" element={<ChatPage pollIntervalMs={pollIntervalMs} idFactory={idFactory} />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

beforeEach(async () => {
  await i18n.changeLanguage('zh-CN')
})

afterEach(async () => {
  vi.unstubAllGlobals()
  await i18n.changeLanguage('en')
})

describe('ChatPage', () => {
  it('shows automation history without rendering a composer and keeps polling while running', async () => {
    await i18n.changeLanguage('en')
    const automationSession = {
      ...baseSession,
      session_key: `cron:${baseSession.id}`,
      channel: 'cron',
      title: 'Cron · Morning report',
    }
    let historyReads = 0
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([automationSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes(`/api/sessions/${baseSession.id}/messages?`)) {
        historyReads += 1
        return jsonResponse(history({
          status: historyReads === 1 ? 'running' : 'idle',
          active_turn_id: historyReads === 1 ? 'turn-1' : null,
        }))
      }
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderChat(`/chat/${baseSession.id}?automation=cron`, 5)

    expect(await screen.findByText('Cron')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Back to Automations' })).toHaveAttribute('href', '/automations')
    expect(screen.queryByRole('textbox', { name: 'Message' })).not.toBeInTheDocument()
    await waitFor(() => expect(historyReads).toBeGreaterThan(1))
  })

  it('uses the stable Heartbeat URL directly even when the session list does not contain it', async () => {
    await i18n.changeLanguage('en')
    let historyRequested = false
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/api/sessions/user-1/messages?')) {
        historyRequested = true
        return jsonResponse({ code: 'session_not_found', message: 'missing' }, 404)
      }
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderChat('/chat/user-1?automation=heartbeat')

    expect(await screen.findByText('Heartbeat')).toBeInTheDocument()
    await waitFor(() => expect(historyRequested).toBe(true))
    expect(screen.queryByRole('textbox', { name: 'Message' })).not.toBeInTheDocument()
    expect(screen.getByRole('alert')).toHaveTextContent('missing')
  })

  it('returns to Automations after deleting an automation history session', async () => {
    await i18n.changeLanguage('en')
    const automationSession = {
      ...baseSession,
      session_key: `cron:${baseSession.id}`,
      channel: 'cron',
      title: 'Cron · Morning report',
    }
    let deleted = false
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse(deleted ? [] : [automationSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes(`/api/sessions/${baseSession.id}/messages?`)) return jsonResponse(history())
      if (url === `/api/sessions/${baseSession.id}` && init?.method === 'DELETE') {
        deleted = true
        return new Response(null, { status: 204 })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    const router = createMemoryRouter([
      { path: '/chat/:sessionId', element: <ChatPage pollIntervalMs={5} /> },
      { path: '/automations', element: <p>Automations destination</p> },
    ], { initialEntries: [`/chat/${baseSession.id}?automation=cron`] })
    render(<QueryClientProvider client={queryClient}><RouterProvider router={router} /></QueryClientProvider>)
    const actor = userEvent.setup()

    await screen.findByText('Cron')
    await actor.click(screen.getByRole('button', { name: 'Delete' }))
    await actor.click(screen.getByRole('button', { name: 'Confirm deletion' }))

    expect(await screen.findByText('Automations destination')).toBeInTheDocument()
    expect(router.state.location.pathname).toBe('/automations')
  })

  it('uses English chat copy by default', async () => {
    await i18n.changeLanguage('en')
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([])
      if (url === '/api/devices') return jsonResponse([])
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderChat('/chat')

    expect(await screen.findByRole('heading', { name: 'What would you like OvO to do?' })).toBeInTheDocument()
    expect(screen.getByRole('textbox', { name: 'Message' })).toBeInTheDocument()
    expect(screen.getByText('0 devices online')).toBeInTheDocument()
  })

  it('sends with Enter while Shift+Enter inserts a newline', async () => {
    await i18n.changeLanguage('en')
    let postedBody: unknown
    let finishRequest: ((response: Response) => void) | undefined
    const pendingResponse = new Promise<Response>((resolve) => {
      finishRequest = resolve
    })
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages') && init?.method === 'POST') {
        postedBody = JSON.parse(String(init.body))
        return pendingResponse
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    const user = userEvent.setup()

    renderChat('/chat', 5, () => '11111111-1111-4111-8111-111111111111')

    const composer = await screen.findByRole('textbox', { name: 'Message' })
    await user.selectOptions(screen.getByRole('combobox', { name: 'Reasoning effort' }), 'high')
    await user.type(composer, 'first line')
    fireEvent.keyDown(composer, { key: 'Enter', code: 'Enter', isComposing: true })
    expect(postedBody).toBeUndefined()
    await user.keyboard('{Shift>}{Enter}{/Shift}second line')
    expect(composer).toHaveValue('first line\nsecond line')

    await user.keyboard('{Enter}')

    await waitFor(() => expect(postedBody).toEqual({
      effort: 'high',
      content: [{ type: 'text', text: 'first line\nsecond line' }],
      attachments: [],
    }))
    expect(composer).toHaveValue('')

    finishRequest?.(new Response([
      '{"type":"message_accepted","message_id":"message-1","disposition":"started","created_session":true}',
      '{"type":"turn_finished","turn_id":"turn-1","status":"completed"}',
      '',
    ].join('\n'), { headers: { 'Content-Type': 'application/x-ndjson' } }))
    await waitFor(() => expect(composer).not.toBeDisabled())
  })

  it('shows reasoning deltas immediately, allows folding them, and folds saved reasoning after completion', async () => {
    await i18n.changeLanguage('en')
    let streamController: ReadableStreamDefaultController<Uint8Array> | undefined
    let finished = false
    const finalMessage = {
      id: 'assistant-final', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
      content: [{ type: 'thinking', thinking: 'Checking sources carefully' }, { type: 'text', text: 'Draft answer' }],
      attachment_refs: [], delivery_refs: [], created_at: new Date().toISOString(),
    }
    const encoder = new TextEncoder()
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes(`/api/sessions/${baseSession.id}/messages?`)) {
        return jsonResponse(history(finished ? {
          messages: [{
            ...finalMessage, id: 'message-user', role: 'user', message_kind: 'human',
            content: [{ type: 'text', text: 'Latest question' }],
            created_at: new Date(Date.parse(finalMessage.created_at) - 1_000).toISOString(),
          }, finalMessage],
          last_message_id: finalMessage.id,
        } : {}))
      }
      if (url === `/api/sessions/${baseSession.id}/messages` && init?.method === 'POST') {
        return new Response(new ReadableStream<Uint8Array>({
          start(controller) { streamController = controller },
        }), { headers: { 'Content-Type': 'application/x-ndjson' } })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    const user = userEvent.setup()

    renderChat(`/chat/${baseSession.id}`, 60_000)
    await user.type(await screen.findByRole('textbox', { name: 'Message' }), 'Latest question')
    await user.click(screen.getByRole('button', { name: 'Send message' }))
    await waitFor(() => expect(streamController).toBeDefined())
    await act(async () => {
      streamController?.enqueue(encoder.encode([
        '{"type":"message_accepted","message_id":"message-user","disposition":"started","created_session":false}',
        '{"type":"turn_started","turn_id":"turn-1","message_ids":["message-user"]}',
        '',
      ].join('\n')))
    })
    expect(screen.getByText('Message received · Waiting for model response…')).toBeInTheDocument()
    expect(screen.queryByText('Reasoning')).not.toBeInTheDocument()

    await act(async () => {
      streamController?.enqueue(encoder.encode([
        '{"type":"token_delta","turn_id":"turn-1","channel":"thinking","text":"Checking sources"}',
        '',
      ].join('\n')))
    })

    const userMessage = screen.getByText('Latest question').closest('article')
    const reasoning = screen.getByText('Reasoning')
    const assistantMessage = reasoning.closest('article')
    const details = reasoning.closest('details')
    expect(userMessage).not.toBeNull()
    expect(details).toHaveAttribute('open')
    expect(screen.getByText('Checking sources')).toBeVisible()
    expect(userMessage?.closest('.chat-turn')?.querySelector('.chat-work-log > summary')).toHaveTextContent('Thinking…')
    expect(screen.queryByText('Message received · Waiting for model response…')).not.toBeInTheDocument()
    expect(assistantMessage).toHaveClass('chat-message-assistant', 'chat-message-live')
    expect(assistantMessage).toContainElement(screen.getByText('OvO'))
    expect(userMessage?.compareDocumentPosition(assistantMessage as Node) ?? 0)
      .toBe(Node.DOCUMENT_POSITION_FOLLOWING)

    await user.click(reasoning)
    expect(details).not.toHaveAttribute('open')
    await act(async () => {
      streamController?.enqueue(encoder.encode([
        '{"type":"token_delta","turn_id":"turn-1","channel":"thinking","text":" carefully"}',
        '{"type":"token_delta","turn_id":"turn-1","channel":"text","text":"Draft answer"}',
        '',
      ].join('\n')))
    })
    expect(details).toHaveTextContent('Checking sources carefully')
    expect(details).not.toHaveAttribute('open')
    expect(assistantMessage).toContainElement(screen.getByText('Draft answer'))
    expect(userMessage?.closest('.chat-turn')?.querySelector('.chat-work-log > summary')).toHaveTextContent('Generating')
    await user.click(reasoning)
    expect(screen.getByText('Checking sources carefully')).toBeVisible()

    finished = true
    finalMessage.created_at = new Date().toISOString()
    await act(async () => {
      streamController?.enqueue(encoder.encode([
        JSON.stringify({ type: 'message_persisted', turn_id: 'turn-1', message: finalMessage }),
        '{"type":"turn_finished","turn_id":"turn-1","status":"completed","final_message_id":"assistant-final"}',
        '',
      ].join('\n')))
    })
    expect(screen.getAllByText('Checking sources carefully')).toHaveLength(1)
    expect(screen.getByText('Reasoning').closest('details')).not.toHaveAttribute('open')
    expect(screen.getByText('Draft answer')).toBeVisible()
    await act(async () => streamController?.close())
  })

  it('keeps current work below the started user message while the response is streaming', async () => {
    await i18n.changeLanguage('en')
    const saved = [
      { id: 'old-user', role: 'user', message_kind: 'human', content: [{ type: 'text', text: 'Pair another device' }] },
      { id: 'old-tool', role: 'assistant', message_kind: 'assistant', content: [{ type: 'tool_use', id: 'old-call', name: 'load_capability', input: {} }] },
      { id: 'old-result', role: 'user', message_kind: 'tool_result', content: [{ type: 'tool_result', tool_use_id: 'old-call', content: 'Device setup' }] },
      { id: 'old-final', role: 'assistant', message_kind: 'assistant', content: [{ type: 'text', text: 'Open Devices to pair a device' }] },
    ].map((message, index) => ({
      ...message, session_id: baseSession.id, attachment_refs: [], delivery_refs: [],
      created_at: `2026-08-26T10:00:0${index}Z`,
    }))
    const current = [
      { id: 'current-user', role: 'user', message_kind: 'human', content: [{ type: 'text', text: 'Configure a new MCP server' }] },
      { id: 'current-tool', role: 'assistant', message_kind: 'assistant', content: [{ type: 'tool_use', id: 'current-call', name: 'load_capability', input: {} }] },
      { id: 'current-result', role: 'user', message_kind: 'tool_result', content: [{ type: 'tool_result', tool_use_id: 'current-call', content: 'MCP setup' }] },
      { id: 'current-final', role: 'assistant', message_kind: 'assistant', content: [{ type: 'text', text: 'Open Manage Device MCP' }] },
    ].map((message, index) => ({
      ...message, session_id: baseSession.id, attachment_refs: [], delivery_refs: [],
      created_at: new Date(Date.now() + index * 1_000).toISOString(),
    }))
    const encoder = new TextEncoder()
    let controller: ReadableStreamDefaultController<Uint8Array> | undefined
    let finished = false
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes(`/api/sessions/${baseSession.id}/messages?`)) {
        return jsonResponse(history({
          messages: finished ? [...saved, ...current] : saved,
          last_message_id: finished ? 'current-final' : 'old-final',
        }))
      }
      if (url.endsWith('/messages') && init?.method === 'POST') {
        return new Response(new ReadableStream<Uint8Array>({
          start(streamController) { controller = streamController },
        }), { headers: { 'Content-Type': 'application/x-ndjson' } })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    const push = async (...events: unknown[]): Promise<void> => {
      await act(async () => controller?.enqueue(encoder.encode(events.map((event) => JSON.stringify(event)).join('\n') + '\n')))
    }
    const user = userEvent.setup()
    renderChat(`/chat/${baseSession.id}`)
    expect(await screen.findByText('Open Devices to pair a device')).toBeInTheDocument()
    const previousTurn = screen.getByText('Pair another device').closest('.chat-turn')!
    await user.type(screen.getByRole('textbox', { name: 'Message' }), 'Configure a new MCP server')
    await user.click(screen.getByRole('button', { name: 'Send message' }))
    await waitFor(() => expect(controller).toBeDefined())

    await push({ type: 'message_accepted', message_id: 'current-user', disposition: 'started', created_session: false })
    expect(within(previousTurn as HTMLElement).getByText('Work details · 2 steps')).toBeInTheDocument()
    expect(screen.getByText('Configure a new MCP server').closest('article')).toHaveClass('chat-message-pending')

    await push({ type: 'turn_started', turn_id: 'current-turn', message_ids: ['current-user'] })
    const userMessage = screen.getByText('Configure a new MCP server').closest('article')!
    const currentTurn = userMessage.closest('.chat-turn')!
    expect(userMessage).not.toHaveClass('chat-message-pending')
    await push(
      { type: 'message_persisted', turn_id: 'current-turn', message: current[1] },
      { type: 'message_persisted', turn_id: 'current-turn', message: current[2] },
      { type: 'tool_progress', turn_id: 'current-turn', kind: 'tool_started', tool_call_id: 'current-call', tool_name: 'load_capability' },
    )
    const work = currentTurn.querySelector('.chat-work-log')!
    expect(work).toHaveClass('chat-work-log-active')
    expect(userMessage.compareDocumentPosition(work)).toBe(Node.DOCUMENT_POSITION_FOLLOWING)
    expect(within(previousTurn as HTMLElement).getByText('Work details · 2 steps')).toBeInTheDocument()
    expect(previousTurn.querySelector('.chat-work-log')).not.toHaveClass('chat-work-log-active')

    // A tool continuation has no new inputs and stays below the same user message.
    await push({ type: 'turn_started', turn_id: 'continuation-turn', message_ids: [] })
    expect(screen.getAllByText('Configure a new MCP server')).toHaveLength(1)
    expect(currentTurn.querySelector('summary')).toHaveTextContent('Working · load_capability')
    finished = true
    await push(
      { type: 'message_persisted', turn_id: 'continuation-turn', message: current[3] },
      { type: 'turn_finished', turn_id: 'continuation-turn', status: 'completed', final_message_id: 'current-final' },
    )
    await act(async () => controller?.close())
    expect(await screen.findByText('Open Manage Device MCP')).toBeInTheDocument()
    expect(screen.getAllByText('Configure a new MCP server')).toHaveLength(1)
    expect(currentTurn.querySelector('summary')).toHaveTextContent('Work details · 2 steps')
    expect(currentTurn.querySelector('.chat-message-pending')).toBeNull()
  })

  it('restores the draft when the Server rejects a message before accepting it', async () => {
    await i18n.changeLanguage('en')
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages') && init?.method === 'POST') {
        return jsonResponse({ code: 'provider_unavailable', message: 'Provider unavailable' }, 503)
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    const user = userEvent.setup()

    renderChat('/chat', 5, () => '11111111-1111-4111-8111-111111111111')

    const composer = await screen.findByRole('textbox', { name: 'Message' })
    await user.type(composer, 'keep this draft')
    await user.keyboard('{Enter}')

    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Provider unavailable'))
    expect(composer).toHaveValue('keep this draft')
  })

  it('uploads browser files immediately, waits for the in-flight upload on send, and reuses the ref when message retry is needed', async () => {
    await i18n.changeLanguage('en')
    let finishUpload: ((response: Response) => void) | undefined
    const uploadResponse = new Promise<Response>((resolve) => { finishUpload = resolve })
    let rejectFirstMessage: ((response: Response) => void) | undefined
    const firstMessageResponse = new Promise<Response>((resolve) => { rejectFirstMessage = resolve })
    let postCount = 0
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/api/workspace/files/.attachments/uploads/') && init?.method === 'PUT') return uploadResponse
      if (url.endsWith('/messages') && init?.method === 'POST') {
        postCount += 1
        if (postCount === 1) return firstMessageResponse
        return new Response([
          '{"type":"message_accepted","message_id":"message-1","disposition":"started","created_session":true}',
          '{"type":"turn_finished","turn_id":"turn-1","status":"completed"}',
          '',
        ].join('\n'), { headers: { 'Content-Type': 'application/x-ndjson' } })
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    const user = userEvent.setup()

    renderChat('/chat', 5, () => '11111111-1111-4111-8111-111111111111')

    const input = document.querySelector<HTMLInputElement>('input.chat-file-input')
    expect(input).not.toBeNull()
    await user.type(await screen.findByRole('textbox', { name: 'Message' }), 'Read this')
    await user.upload(input!, new File(['attachment'], 'context.txt', { type: 'text/plain' }))

    expect(await screen.findByText('context.txt')).toBeInTheDocument()
    expect(input).toHaveValue('')
    expect(screen.getByText('Uploading')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Send message' })).not.toBeDisabled()
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith('/messages'))).toBe(false)

    await user.click(screen.getByRole('button', { name: 'Send message' }))
    expect(screen.getByRole('button', { name: 'Send message' })).toBeDisabled()
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith('/messages'))).toBe(false)

    finishUpload?.(jsonResponse({ path: '.attachments/uploads/upload-id/context.txt', size: 10, etag: 'etag', created: true }))
    await waitFor(() => expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1))
    expect(screen.queryByRole('list', { name: 'Attachments to send' })).not.toBeInTheDocument()

    rejectFirstMessage?.(jsonResponse({ code: 'provider_unavailable', message: 'Try again' }, 503))
    expect(await screen.findByRole('alert')).toHaveTextContent('Try again')
    expect(screen.getByText('Ready')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Send message' }))
    await waitFor(() => expect(postCount).toBe(2))
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(1)
    const postBodies = fetchMock.mock.calls
      .filter(([, init]) => init?.method === 'POST')
      .map(([, init]) => JSON.parse(String(init?.body)))
    expect(postBodies).toEqual([
      expect.objectContaining({ attachments: [{ openoctopus_device: 'server', path: expect.stringContaining('/context.txt') }] }),
      expect.objectContaining({ attachments: [{ openoctopus_device: 'server', path: expect.stringContaining('/context.txt') }] }),
    ])
  })

  it('waits for every parallel upload to settle before unlocking a failed send and retries only failed files', async () => {
    await i18n.changeLanguage('en')
    const failedUpload = deferred<Response>()
    const slowUpload = deferred<Response>()
    let failedFilePutCount = 0
    let postedBody: Record<string, unknown> | undefined
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/fail.txt') && init?.method === 'PUT') {
        failedFilePutCount += 1
        return failedFilePutCount === 1
          ? failedUpload.promise
          : jsonResponse({ path: '.attachments/uploads/fail-id/fail.txt', size: 4, etag: 'retry', created: true })
      }
      if (url.includes('/slow.txt') && init?.method === 'PUT') return slowUpload.promise
      if (url.endsWith('/messages') && init?.method === 'POST') {
        postedBody = JSON.parse(String(init.body)) as Record<string, unknown>
        return new Response([
          '{"type":"message_accepted","message_id":"message-1","disposition":"started","created_session":true}',
          '{"type":"turn_finished","turn_id":"turn-1","status":"completed"}',
          '',
        ].join('\n'), { headers: { 'Content-Type': 'application/x-ndjson' } })
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    const user = userEvent.setup()
    let nextId = 0
    renderChat('/chat', 5, () => nextId++ === 0 ? 'fail-id' : nextId === 2 ? 'slow-id' : 'session-id')

    const input = await screen.findByLabelText('Select attachments')
    await user.upload(input, [
      new File(['fail'], 'fail.txt', { type: 'text/plain' }),
      new File(['slow'], 'slow.txt', { type: 'text/plain' }),
    ])
    await waitFor(() => expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(2))

    await user.click(screen.getByRole('button', { name: 'Send message' }))
    await act(async () => failedUpload.resolve(jsonResponse({ code: 'upload_failed', message: 'Upload failed' }, 503)))

    expect(screen.getByRole('button', { name: 'Send message' })).toBeDisabled()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0)

    await act(async () => slowUpload.resolve(jsonResponse({ path: '.attachments/uploads/slow-id/slow.txt', size: 4, etag: 'slow', created: true })))

    expect(await screen.findByRole('alert')).toHaveTextContent('attachment could not be uploaded')
    expect(screen.getByText('fail.txt').closest('li')).toHaveAttribute('data-status', 'failed')
    expect(screen.getByText('slow.txt').closest('li')).toHaveAttribute('data-status', 'ready')
    expect(screen.getByRole('button', { name: 'Send message' })).not.toBeDisabled()
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0)

    await user.click(screen.getByRole('button', { name: 'Send message' }))

    await waitFor(() => expect(postedBody).toEqual(expect.objectContaining({
      attachments: expect.arrayContaining([
        { openoctopus_device: 'server', path: '.attachments/uploads/fail-id/fail.txt' },
        { openoctopus_device: 'server', path: '.attachments/uploads/slow-id/slow.txt' },
      ]),
    })))
    expect(fetchMock.mock.calls.filter(([url, init]) => String(url).includes('/fail.txt') && init?.method === 'PUT')).toHaveLength(2)
    expect(fetchMock.mock.calls.filter(([url, init]) => String(url).includes('/slow.txt') && init?.method === 'PUT')).toHaveLength(1)
  })

  it('uploads a pasted image immediately and sends its ready attachment ref', async () => {
    await i18n.changeLanguage('en')
    let finishUpload: ((response: Response) => void) | undefined
    const uploadResponse = new Promise<Response>((resolve) => { finishUpload = resolve })
    let postedBody: Record<string, unknown> | undefined
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/api/workspace/files/.attachments/uploads/') && init?.method === 'PUT') return uploadResponse
      if (url.endsWith('/messages') && init?.method === 'POST') {
        postedBody = JSON.parse(String(init.body)) as Record<string, unknown>
        return new Response([
          '{"type":"message_accepted","message_id":"message-1","disposition":"started","created_session":true}',
          '{"type":"turn_finished","turn_id":"turn-1","status":"completed"}',
          '',
        ].join('\n'), { headers: { 'Content-Type': 'application/x-ndjson' } })
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    const user = userEvent.setup()

    renderChat('/chat', 5, () => 'paste-id')

    const composer = await screen.findByRole('textbox', { name: 'Message' })
    const image = new File([
      new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    ], '', { type: 'image/png' })
    fireEvent.paste(composer, {
      clipboardData: {
        items: [{ kind: 'file', type: 'image/png', getAsFile: () => image }],
      },
    })

    expect(await screen.findByText('pasted-image.png')).toBeInTheDocument()
    expect(screen.getByText('Uploading')).toBeInTheDocument()
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(1)
    expect(screen.getByRole('button', { name: 'Send message' })).not.toBeDisabled()

    await user.click(screen.getByRole('button', { name: 'Send message' }))
    expect(postedBody).toBeUndefined()

    finishUpload?.(jsonResponse({ path: '.attachments/uploads/paste-id/pasted-image.png', size: 8, etag: 'etag', created: true }))
    await waitFor(() => expect(postedBody).toEqual({
      content: [],
      attachments: [{
        openoctopus_device: 'server',
        path: '.attachments/uploads/paste-id/pasted-image.png',
      }],
    }))
  })

  it('keeps the native text paste when clipboard content also contains an image', async () => {
    await i18n.changeLanguage('en')
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/api/workspace/files/.attachments/uploads/') && init?.method === 'PUT') {
        return jsonResponse({ path: '.attachments/uploads/paste-id/pasted-image.png', size: 8, etag: 'etag', created: true })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderChat('/chat', 5, () => 'paste-id')

    const composer = await screen.findByRole('textbox', { name: 'Message' })
    const image = new File([
      new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    ], '', { type: 'image/png' })
    const nativePasteAllowed = fireEvent.paste(composer, {
      clipboardData: {
        items: [
          { kind: 'string', type: 'text/plain', getAsFile: () => null },
          { kind: 'file', type: 'image/png', getAsFile: () => image },
        ],
        getData: (type: string) => type === 'text/plain' ? 'caption' : '',
      },
    })

    expect(nativePasteAllowed).toBe(true)
    expect(await screen.findByText('pasted-image.png')).toBeInTheDocument()
  })

  it('gives multiple unnamed pasted images distinct filenames', async () => {
    await i18n.changeLanguage('en')
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/api/workspace/files/.attachments/uploads/') && init?.method === 'PUT') {
        return jsonResponse({ path: url, size: 8, etag: 'etag', created: true })
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    let nextId = 0

    renderChat('/chat', 5, () => `paste-${nextId += 1}`)

    const png = new File([
      new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    ], '', { type: 'image/png' })
    const jpeg = new File([new Uint8Array([0xff, 0xd8, 0xff])], '', { type: 'image/jpeg' })
    fireEvent.paste(await screen.findByRole('textbox', { name: 'Message' }), {
      clipboardData: {
        items: [
          { kind: 'file', type: 'image/png', getAsFile: () => png },
          { kind: 'file', type: 'image/jpeg', getAsFile: () => jpeg },
        ],
      },
    })

    expect(await screen.findByText('pasted-image.png')).toBeInTheDocument()
    expect(await screen.findByText('pasted-image-2.jpg')).toBeInTheDocument()
    await waitFor(() => expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(2))
    expect(fetchMock.mock.calls
      .filter(([, init]) => init?.method === 'PUT')
      .map(([url]) => String(url)))
      .toEqual(expect.arrayContaining([
        expect.stringContaining('/paste-1/pasted-image.png'),
        expect.stringContaining('/paste-2/pasted-image-2.jpg'),
      ]))
  })

  it('reserves concurrent browser selections atomically before validating the files', async () => {
    await i18n.changeLanguage('en')
    const header = deferred<ArrayBuffer>()
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/api/workspace/files/.attachments/uploads/') && init?.method === 'PUT') {
        return jsonResponse({ path: url, size: 4, etag: 'etag', created: true })
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    const user = userEvent.setup()
    let nextId = 0
    renderChat('/chat', 5, () => `upload-${nextId += 1}`)
    const input = await screen.findByLabelText('Select attachments')
    const first = Array.from({ length: 6 }, (_, index) => delayedFile(`first-${index}.txt`, header.promise))
    const second = Array.from({ length: 6 }, (_, index) => delayedFile(`second-${index}.txt`, header.promise))

    await user.upload(input, first)
    await user.upload(input, second)

    expect(screen.getAllByText('Uploading')).toHaveLength(6)
    expect(screen.getByRole('alert')).toHaveTextContent('at most 10 attachments')
    expect(screen.queryByText('second-0.txt')).not.toBeInTheDocument()

    await act(async () => header.resolve(new ArrayBuffer(12)))
    await waitFor(() => expect(screen.getAllByText('Ready')).toHaveLength(6))
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(6)
  })

  it('ignores browser-file validation that completes after leaving its draft session', async () => {
    await i18n.changeLanguage('en')
    const sessionA = { ...baseSession, id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', chat_id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa' }
    const sessionB = { ...baseSession, id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', chat_id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb' }
    const header = deferred<ArrayBuffer>()
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([sessionA, sessionB])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes(`/api/sessions/${sessionA.id}/messages?limit=200`)) return jsonResponse(history())
      if (url.includes(`/api/sessions/${sessionB.id}/messages?limit=200`)) return jsonResponse(history())
      if (url.includes('/api/workspace/files/') && init?.method === 'PUT') {
        return jsonResponse({ path: url, size: 4, etag: 'etag', created: true })
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    const router = createMemoryRouter([
      { path: '/chat/:sessionId', element: <ChatPage pollIntervalMs={5} /> },
    ], { initialEntries: [`/chat/${sessionA.id}`] })
    render(<QueryClientProvider client={queryClient}><RouterProvider router={router} /></QueryClientProvider>)
    const user = userEvent.setup()

    await user.upload(await screen.findByLabelText('Select attachments'), delayedFile('session-a.txt', header.promise))
    await act(async () => { await router.navigate(`/chat/${sessionB.id}`) })
    await act(async () => {
      header.resolve(new ArrayBuffer(12))
      await header.promise
      await Promise.resolve()
    })

    expect(screen.queryByText('session-a.txt')).not.toBeInTheDocument()
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(0)
  })

  it('offers local, Server Workspace, and online Client attachment sources', async () => {
    await i18n.changeLanguage('en')
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([])
      if (url === '/api/devices') return jsonResponse([
        { id: 'device-1', name: 'laptop-cn', online: true },
        { id: 'device-2', name: 'offline-laptop', online: false },
      ])
      throw new Error(`Unexpected request: ${url}`)
    }))
    const user = userEvent.setup()

    renderChat('/chat')

    await user.click(await screen.findByRole('button', { name: 'Attachment' }))
    expect(screen.getByRole('menuitem', { name: 'This computer' })).toBeInTheDocument()
    expect(screen.getByRole('menuitem', { name: 'Server Workspaces' })).toBeInTheDocument()
    expect(screen.getByRole('menuitem', { name: 'laptop-cn' })).toBeInTheDocument()
    expect(screen.queryByRole('menuitem', { name: 'offline-laptop' })).not.toBeInTheDocument()
  })

  it('renders structured attachment refs for saved and pending user messages', async () => {
    await i18n.changeLanguage('en')
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        return jsonResponse(history({
          messages: [{
            id: 'human-1', session_id: baseSession.id, role: 'user', message_kind: 'human',
            content: [{ type: 'text', text: 'Use these files' }], delivery_refs: [],
            attachment_refs: [
              { openoctopus_device: 'server', path: '/Marketing@a4f7e2d1/brief.pdf' },
              { openoctopus_device: 'laptop-cn', device_id: 'device-1', path: 'reports/current.csv' },
            ],
            created_at: '2026-08-26T10:00:01Z',
          }],
          pending_messages: [{
            id: 'pending-1', session_id: baseSession.id, content: [], effort: 'off',
            attachment_refs: [{ openoctopus_device: 'server', path: 'notes.txt' }],
            received_at: '2026-08-26T10:00:02Z',
          }],
          pending_count: 0,
    active_delegate_count: 0,
          last_message_id: 'human-1',
        }))
      }
      if (url.includes('/messages?after=human-1')) return jsonResponse(history())
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderChat(`/chat/${baseSession.id}`)

    expect(await screen.findByText('brief.pdf')).toBeInTheDocument()
    expect(screen.getAllByText('Server Workspace')).toHaveLength(2)
    expect(screen.getByText('current.csv')).toBeInTheDocument()
    expect(screen.getByText('laptop-cn')).toBeInTheDocument()
    expect(screen.getByText('notes.txt')).toBeInTheDocument()
    expect(screen.getByText('Use these files')).toBeInTheDocument()
  })

  it('renders non-web sessions as browser read-only', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([{ ...baseSession, channel: 'discord', session_key: 'discord:1' }])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/messages?limit=200')) return jsonResponse(history())
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderChat(`/chat/${baseSession.id}`)

    expect(await screen.findByText('此会话来自 discord，只能在浏览器中查看。')).toBeInTheDocument()
    expect(screen.queryByRole('textbox', { name: '消息' })).not.toBeInTheDocument()
  })

  it('shows a delegate transcript and keeps its composer read-only', async () => {
    await i18n.changeLanguage('en')
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([{ ...baseSession, parent_session_id: 'parent-1', session_key: 'agent:child-1' }])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/messages?limit=200')) return jsonResponse(history())
      throw new Error(`Unexpected request: ${url}`)
    }))
    renderChat(`/chat/${baseSession.id}`)
    expect(await screen.findByText('This delegate runs independently. Continue the task in its parent conversation.')).toBeInTheDocument()
    expect(screen.queryByRole('textbox', { name: 'Message' })).not.toBeInTheDocument()
  })

  it('can stop background delegates after the parent reply has finished', async () => {
    await i18n.changeLanguage('en')
    const fetchMock = vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/cancel')) return jsonResponse({ cancel_requested: true })
      if (url.includes('/messages?limit=200')) return jsonResponse(history({ active_delegate_count: 1 }))
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    renderChat(`/chat/${baseSession.id}`)
    await userEvent.click(await screen.findByRole('button', { name: 'Stop' }))
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith('/cancel'))).toBe(true)
  })

  it('keeps reading an idle parent until its background delegate reports back', async () => {
    await i18n.changeLanguage('en')
    let historyReads = 0
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/messages?limit=200')) {
        historyReads += 1
        return jsonResponse(history(historyReads === 1 ? { active_delegate_count: 1 } : {
          messages: [{
            id: 'delegate-report', session_id: baseSession.id, role: 'user', message_kind: 'human',
            sender: { id: 'openoctopus:delegate', display_name: 'Delegate', classification: 'internal' },
            content: [{ type: 'text', text: 'The background task finished' }], delivery_refs: [],
            created_at: '2026-08-26T10:00:02Z',
          }],
          last_message_id: 'delegate-report',
        }))
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    renderChat(`/chat/${baseSession.id}`)
    expect(await screen.findByText('The background task finished')).toBeInTheDocument()
    expect(screen.getByText('Delegate')).toBeInTheDocument()
    expect(screen.queryByText('You')).not.toBeInTheDocument()
    expect(historyReads).toBe(2)
    expect(screen.queryByRole('button', { name: 'Stop' })).not.toBeInTheDocument()
  })

  it('keeps Stop outside the narrow-screen optional controls for a running external session', async () => {
    await i18n.changeLanguage('en')
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') {
        return jsonResponse([{ ...baseSession, channel: 'discord', session_key: 'discord:1' }])
      }
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/messages?limit=200')) {
        return jsonResponse(history({ status: 'running', active_turn_id: 'turn-1' }))
      }
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderChat(`/chat/${baseSession.id}`, 10_000)

    expect(await screen.findByRole('button', { name: 'Stop' })).not.toHaveClass('chat-session-control-optional')
    expect(screen.getByRole('button', { name: 'Refresh' })).toHaveClass('chat-session-control-optional')
    expect(screen.getByRole('button', { name: 'Rename' })).toHaveClass('chat-session-control-optional')
  })

  it('shows external sender, folded group context, and partial delivery guidance without retry controls', async () => {
    await i18n.changeLanguage('en')
    const externalSession = {
      ...baseSession,
      channel: 'discord',
      session_key: 'discord:guild-thread-1',
      chat_id: 'guild-thread-1',
      title: 'Project room',
    }
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([externalSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        return jsonResponse(history({
          messages: [
            {
              id: 'human-1', session_id: baseSession.id, role: 'user', message_kind: 'human',
              content: [{ type: 'text', text: 'Please summarize this.' }], delivery_refs: [],
              sender: { id: 'external-user-7', display_name: 'Alice', classification: 'allowed_non_owner' },
              source_message_id: 'discord-message-1',
              channel_context: {
                entries: [
                  {
                    source_message_id: 'context-1', sender_id: 'user-8', sender_display_name: 'Bob',
                    sent_at: '2026-08-26T09:59:00Z', text: 'First background message', attachment_summaries: [],
                  },
                  {
                    source_message_id: 'context-2', sender_id: 'user-9', sender_display_name: null,
                    sent_at: '2026-08-26T09:59:30Z', text: 'Second background message', attachment_summaries: ['image.png'],
                  },
                ],
                included_count: 2,
                omitted_count: 1,
              },
              deliveries: [], created_at: '2026-08-26T10:00:01Z',
            },
            {
              id: 'assistant-1', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
              content: [{ type: 'text', text: 'Here is the summary.' }], attachment_refs: [], delivery_refs: [],
              sender: null, source_message_id: null, channel_context: null,
              deliveries: [
                {
                  channel: 'discord', chat_id: 'guild-thread-1', origin: 'message_tool', status: 'sent',
                  total_actions: 1, visible_sent_actions: 1, error_code: null,
                  error_message: null, created_at: '2026-08-26T10:00:01Z',
                },
                {
                  channel: 'discord', chat_id: 'guild-thread-1', origin: 'final', status: 'partial',
                  total_actions: 2, visible_sent_actions: 1, error_code: 'CHANNEL_DELIVERY_UNKNOWN',
                  error_message: null, created_at: '2026-08-26T10:00:02Z',
                },
                {
                  channel: 'discord', chat_id: 'guild-thread-1', origin: 'policy_notice', status: 'failed',
                  total_actions: 1, visible_sent_actions: 0, error_code: 'CHANNEL_DELIVERY_FAILED',
                  error_message: null, created_at: '2026-08-26T10:00:03Z',
                },
                {
                  channel: 'discord', chat_id: 'guild-thread-1', origin: 'final', status: 'unknown',
                  total_actions: 1, visible_sent_actions: 0, error_code: 'CHANNEL_DELIVERY_UNKNOWN',
                  error_message: null, created_at: '2026-08-26T10:00:04Z',
                },
              ], created_at: '2026-08-26T10:00:02Z',
            },
          ],
          last_message_id: 'assistant-1',
        }))
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    const actor = userEvent.setup()

    renderChat(`/chat/${baseSession.id}`)

    expect(await screen.findByText('Alice')).toBeInTheDocument()
    expect(screen.getByText('Allowed user')).toBeInTheDocument()
    expect(screen.getByText('external-user-7')).toBeInTheDocument()
    const context = screen.getByRole('group', { name: '2 earlier group messages were used as context' })
    expect(context).not.toHaveAttribute('open')
    await actor.click(within(context).getByText('2 earlier group messages were used as context'))
    expect(within(context).getByText('Untrusted background from the channel')).toBeInTheDocument()
    expect(within(context).getByText('First background message')).toBeInTheDocument()
    expect(screen.getByText('Sent')).toBeInTheDocument()
    expect(screen.getByText('Partial')).toBeInTheDocument()
    expect(screen.getByText('Failed')).toBeInTheDocument()
    expect(screen.getByText('Unknown')).toBeInTheDocument()
    expect(screen.getAllByText('Send a new message in Discord to try again.')).toHaveLength(3)
    expect(screen.queryByRole('button', { name: /retry/i })).not.toBeInTheDocument()
    expect(screen.queryByRole('textbox', { name: 'Message' })).not.toBeInTheDocument()
  })

  it('shows channel context when every available entry was omitted', async () => {
    await i18n.changeLanguage('en')
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        return jsonResponse(history({
          messages: [{
            id: 'human-omitted-context', session_id: baseSession.id, role: 'user', message_kind: 'human',
            content: [{ type: 'text', text: 'Use the available channel context.' }], delivery_refs: [],
            channel_context: { entries: [], included_count: 0, omitted_count: 2 }, created_at: '2026-08-26T10:00:01Z',
          }],
          last_message_id: 'human-omitted-context',
        }))
      }
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderChat(`/chat/${baseSession.id}`)

    expect(await screen.findByText('2 older messages were omitted.')).toBeInTheDocument()
  })

  it('loads later session pages before deciding a deep-linked conversation is unavailable', async () => {
    const firstPage = Array.from({ length: 200 }, (_, index) => ({
      ...baseSession,
      id: `session-${index}`,
      chat_id: `session-${index}`,
      session_key: `web:session-${index}`,
    }))
    const oldSession = {
      ...baseSession,
      id: '22222222-2222-4222-8222-222222222222',
      chat_id: '22222222-2222-4222-8222-222222222222',
      session_key: 'web:22222222-2222-4222-8222-222222222222',
      title: 'Older web chat',
    }
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse(firstPage)
      if (url === '/api/sessions?limit=200&offset=200') return jsonResponse([oldSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes(`/api/sessions/${oldSession.id}/messages?limit=200`)) return jsonResponse(history())
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderChat(`/chat/${oldSession.id}`)

    expect(await screen.findByRole('textbox', { name: '消息' })).toBeInTheDocument()
    expect(screen.queryByText('此会话不存在，或当前账号无权访问。')).not.toBeInTheDocument()
  })

  it('opens an existing conversation at its latest saved message', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        return jsonResponse(history({
          messages: [
            {
              id: 'message-1', session_id: baseSession.id, role: 'user', message_kind: 'human',
              content: [{ type: 'text', text: 'Earlier question' }], delivery_refs: [],
              created_at: '2026-08-26T10:00:01Z',
            },
            {
              id: 'message-2', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
              content: [{ type: 'text', text: 'Latest answer' }], delivery_refs: [],
              created_at: '2026-08-26T10:00:02Z',
            },
          ],
          last_message_id: 'message-2',
        }))
      }
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderChat(`/chat/${baseSession.id}`)
    const scroll = document.querySelector<HTMLElement>('.chat-scroll')
    expect(scroll).not.toBeNull()
    Object.defineProperty(scroll, 'scrollHeight', { configurable: true, value: 640 })

    expect(await screen.findByText('Latest answer')).toBeInTheDocument()
    await waitFor(() => expect(scroll?.scrollTop).toBe(640))
  })

  it('only performs the initial scroll once while a recovered turn is still running', async () => {
    let finishSecondPage: ((response: Response) => void) | undefined
    const secondPage = new Promise<Response>((resolve) => { finishSecondPage = resolve })
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        return jsonResponse(history({
          messages: [{
            id: 'message-1', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
            content: [{ type: 'text', text: 'Running answer' }], delivery_refs: [],
            created_at: '2026-08-26T10:00:01Z',
          }],
          status: 'running', active_turn_id: 'turn-1', last_message_id: 'message-1',
        }))
      }
      if (url.includes('/messages?after=message-1')) return secondPage
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderChat(`/chat/${baseSession.id}`, 1)
    const scroll = document.querySelector<HTMLElement>('.chat-scroll')
    expect(scroll).not.toBeNull()
    Object.defineProperty(scroll, 'scrollHeight', { configurable: true, value: 640 })

    expect(await screen.findByText('Running answer')).toBeInTheDocument()
    await waitFor(() => expect(finishSecondPage).toBeDefined())
    expect(scroll?.scrollTop).toBe(640)
    if (scroll) {
      scroll.scrollTop = 120
      // jsdom does not fire scroll events for programmatic scrollTop changes;
      // dispatch one so the reader's scroll intent is registered, exactly as a
      // real browser would after the user scrolls up.
      scroll.dispatchEvent(new Event('scroll'))
    }
    await act(async () => {
      finishSecondPage?.(jsonResponse(history({
        messages: [{
          id: 'message-2', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
          content: [{ type: 'text', text: 'Finished answer' }], delivery_refs: [],
          created_at: '2026-08-26T10:00:02Z',
        }],
        last_message_id: 'message-2',
      })))
    })

    expect(await screen.findByText('Finished answer')).toBeInTheDocument()
    expect(scroll?.scrollTop).toBe(120)
  })

  it('uses message_kind rather than Provider wire role for transcript authorship', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        return jsonResponse(history({
          messages: [{
            id: 'tool-result-1', session_id: baseSession.id, role: 'user', message_kind: 'tool_result',
            content: [{ type: 'text', text: 'Device command output' }], delivery_refs: [],
            created_at: '2026-08-26T10:00:01Z',
          }],
          last_message_id: 'tool-result-1',
        }))
      }
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderChat(`/chat/${baseSession.id}`)

    const row = (await screen.findByText('Device command output')).closest('article')
    expect(row).not.toBeNull()
    expect(row?.querySelector('header strong')).toHaveTextContent('工具结果')
    expect(row).toHaveClass('chat-message-assistant')
  })

  it('collapses intermediate reasoning and tool messages while keeping the final reply visible', async () => {
    await i18n.changeLanguage('en')
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        return jsonResponse(history({
          messages: [
            {
              id: 'human-1', session_id: baseSession.id, role: 'user', message_kind: 'human',
              content: [{ type: 'text', text: 'Inspect the API' }], delivery_refs: [],
              created_at: '2026-08-26T10:00:01Z',
            },
            {
              id: 'assistant-tool', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
              content: [
                { type: 'thinking', thinking: 'I should fetch the schema.' },
                { type: 'tool_use', name: 'web_fetch', input: { url: 'https://example.com' } },
              ], delivery_refs: [],
              created_at: '2026-08-26T10:00:02Z',
            },
            {
              id: 'tool-result', session_id: baseSession.id, role: 'user', message_kind: 'tool_result',
              content: [{ type: 'tool_result', content: 'OpenAPI schema' }], delivery_refs: [],
              created_at: '2026-08-26T10:00:03Z',
            },
            {
              id: 'assistant-final', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
              content: [{ type: 'text', text: 'The API exposes four endpoints.' }], delivery_refs: [],
              created_at: '2026-08-26T10:00:04Z',
            },
          ],
          last_message_id: 'assistant-final',
        }))
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    const user = userEvent.setup()

    renderChat(`/chat/${baseSession.id}`)

    const summary = await screen.findByText('Work details · 2 steps')
    const details = summary.closest('details')
    expect(details).not.toBeNull()
    expect(details).not.toHaveAttribute('open')
    expect(screen.getByText('The API exposes four endpoints.').closest('details')).toBeNull()

    await user.click(summary)
    expect(details).toHaveAttribute('open')
    expect(details).toContainElement(screen.getByText('Tool call: web_fetch'))
    expect(within(details as HTMLElement).getAllByText('Tool result')).toHaveLength(2)
  })

  it('keeps intermediate assistant text outside Work details while collapsing thinking and tool calls', async () => {
    await i18n.changeLanguage('en')
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        return jsonResponse(history({
          messages: [
            {
              id: 'human-1', session_id: baseSession.id, role: 'user', message_kind: 'human',
              content: [{ type: 'text', text: 'Check my router' }], delivery_refs: [],
              created_at: '2026-08-26T10:00:01Z',
            },
            {
              id: 'assistant-pre-tool', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
              content: [
                { type: 'thinking', thinking: 'Let me inspect the network first.' },
                { type: 'text', text: 'Let me investigate first:' },
                { type: 'tool_use', name: 'exec', input: { command: 'ip route' } },
              ], delivery_refs: [],
              created_at: '2026-08-26T10:00:02Z',
            },
            {
              id: 'tool-result-1', session_id: baseSession.id, role: 'user', message_kind: 'tool_result',
              content: [{ type: 'tool_result', content: 'default via 192.168.1.1' }], delivery_refs: [],
              created_at: '2026-08-26T10:00:03Z',
            },
            {
              id: 'assistant-final', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
              content: [{ type: 'text', text: 'Gateway is 192.168.1.1.' }], delivery_refs: [],
              created_at: '2026-08-26T10:00:04Z',
            },
          ],
          last_message_id: 'assistant-final',
        }))
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    const user = userEvent.setup()

    renderChat(`/chat/${baseSession.id}`)

    const preToolText = await screen.findByText('Let me investigate first:')
    expect(preToolText.closest('details')).toBeNull()

    const finalText = screen.getByText('Gateway is 192.168.1.1.')
    expect(finalText.closest('details')).toBeNull()

    const thinkingToggle = screen.getByText('Reasoning').closest('details')
    expect(thinkingToggle).not.toBeNull()
    expect(thinkingToggle).not.toHaveAttribute('open')

    const summary = screen.getByText('Work details · 2 steps')
    const workDetails = summary.closest('details')
    expect(workDetails).not.toBeNull()
    expect(workDetails).not.toHaveAttribute('open')

    await user.click(summary)
    expect(workDetails).toContainElement(screen.getByText('Tool call: exec'))
    expect(within(workDetails as HTMLElement).getAllByText('Tool result')).toHaveLength(2)
    expect(within(workDetails as HTMLElement).queryByText('Let me investigate first:')).not.toBeInTheDocument()
  })

  it('shows the latest tool in the collapsed summary while a turn is running', async () => {
    await i18n.changeLanguage('en')
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        return jsonResponse(history({
          messages: [{
            id: 'assistant-tool', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
            content: [{ type: 'tool_use', name: 'web_fetch', input: {} }], delivery_refs: [],
            created_at: '2026-08-26T10:00:01Z',
          }],
          status: 'running', active_turn_id: 'turn-1', last_message_id: 'assistant-tool',
        }))
      }
      if (url.includes('/messages?after=assistant-tool')) return new Promise<Response>(() => {})
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderChat(`/chat/${baseSession.id}`, 60_000)

    const summary = await screen.findByText('Working · web_fetch')
    expect(summary.closest('details')).not.toHaveAttribute('open')
  })

  it('polls persisted history with an after cursor while a turn is running', async () => {
    let historyCalls = 0
    let fullReads = 0
    const fetchMock = vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        historyCalls += 1
        fullReads += 1
        if (fullReads > 1) {
          return jsonResponse(history({
            messages: [{
              id: 'message-2', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
              content: [{ type: 'text', text: 'finished' }], delivery_refs: [],
              created_at: '2026-08-26T10:00:02Z',
            }],
            last_message_id: 'message-2',
          }))
        }
        return jsonResponse(history({
          messages: [{
            id: 'message-1', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
            content: [{ type: 'text', text: 'first' }], delivery_refs: [],
            created_at: '2026-08-26T10:00:01Z',
          }],
          status: 'running', active_turn_id: 'turn-1', last_message_id: 'message-1',
        }))
      }
      if (url.includes('/messages?after=message-1')) {
        historyCalls += 1
        return jsonResponse(history({
          messages: [{
            id: 'message-2', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
            content: [{ type: 'text', text: 'finished' }], delivery_refs: [],
            created_at: '2026-08-26T10:00:02Z',
          }],
          last_message_id: 'message-2',
        }))
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)

    renderChat(`/chat/${baseSession.id}`)

    expect(await screen.findByText('first')).toBeInTheDocument()
    expect(await screen.findByText('finished')).toBeInTheDocument()
    await waitFor(() => expect(historyCalls).toBe(3))
    expect(fetchMock).toHaveBeenCalledWith(
      `/api/sessions/${baseSession.id}/messages?after=message-1&limit=200`,
      expect.anything(),
    )
  })

  it('reloads the full terminal snapshot to converge delivery state on the same assistant message', async () => {
    await i18n.changeLanguage('en')
    let fullReads = 0
    let incrementalReads = 0
    const assistant = (status: 'prepared' | 'sent') => ({
      id: 'assistant-delivery', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
      content: [{ type: 'text', text: 'Canonical answer' }], attachment_refs: [], delivery_refs: [],
      deliveries: [{
        channel: 'discord', chat_id: 'dm-1', origin: 'final', status,
        total_actions: 1, visible_sent_actions: status === 'sent' ? 1 : 0,
        error_code: null, error_message: null, created_at: '2026-08-26T10:00:02Z',
      }], created_at: '2026-08-26T10:00:02Z',
    })
    const fetchMock = vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        fullReads += 1
        return jsonResponse(history({
          messages: [assistant(fullReads === 1 ? 'prepared' : 'sent')],
          status: fullReads === 1 ? 'running' : 'idle',
          active_turn_id: fullReads === 1 ? 'turn-1' : null,
          last_message_id: 'assistant-delivery',
        }))
      }
      if (url.includes('/messages?after=assistant-delivery')) {
        incrementalReads += 1
        return jsonResponse(history({ last_message_id: 'assistant-delivery' }))
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)

    renderChat(`/chat/${baseSession.id}`, 1)

    expect(await screen.findByText('Sent')).toBeInTheDocument()
    expect(screen.queryByText('Prepared')).not.toBeInTheDocument()
    expect(fullReads).toBe(2)
    expect(incrementalReads).toBe(1)
    expect(screen.getAllByText('Canonical answer')).toHaveLength(1)
  })

  it('starts manual Refresh from a null history cursor', async () => {
    await i18n.changeLanguage('en')
    let fullReads = 0
    let incrementalReads = 0
    const fetchMock = vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        fullReads += 1
        return jsonResponse(history({
          messages: [{
            id: 'assistant-refresh', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
            content: [{ type: 'text', text: fullReads === 1 ? 'Before refresh' : 'After refresh' }],
            delivery_refs: [], created_at: '2026-08-26T10:00:02Z',
          }],
          last_message_id: 'assistant-refresh',
        }))
      }
      if (url.includes('/messages?after=assistant-refresh')) {
        incrementalReads += 1
        return jsonResponse(history({ last_message_id: 'assistant-refresh' }))
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    const user = userEvent.setup()

    renderChat(`/chat/${baseSession.id}`)
    expect(await screen.findByText('Before refresh')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Refresh' }))

    expect(await screen.findByText('After refresh')).toBeInTheDocument()
    expect(fullReads).toBe(2)
    expect(incrementalReads).toBe(0)
  })

  it('keeps recovering while durable pending messages are waiting between turns', async () => {
    let historyCalls = 0
    let finishSecondHistory: ((response: Response) => void) | undefined
    const secondHistory = new Promise<Response>((resolve) => { finishSecondHistory = resolve })
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        historyCalls += 1
        if (historyCalls === 1) {
          return jsonResponse(history({
            pending_messages: [{
              id: 'pending-1', session_id: baseSession.id,
              content: [{ type: 'text', text: 'Queued question' }], effort: null,
              received_at: '2026-08-26T10:00:01Z',
            }],
            pending_count: 1,
          }))
        }
        return secondHistory
      }
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderChat(`/chat/${baseSession.id}`, 1)

    expect(await screen.findByText('Queued question')).toBeInTheDocument()
    await waitFor(() => expect(historyCalls).toBe(2))
    await act(async () => {
      finishSecondHistory?.(jsonResponse(history({
        messages: [{
          id: 'message-1', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
          content: [{ type: 'text', text: 'Queued answer' }], delivery_refs: [],
          created_at: '2026-08-26T10:00:02Z',
        }],
        last_message_id: 'message-1',
      })))
    })
    expect(await screen.findByText('Queued answer')).toBeInTheDocument()
    expect(historyCalls).toBe(2)
  })

  it('requests a stop for the current running turn', async () => {
    let cancelRequests = 0
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        return jsonResponse(history({ status: 'running', active_turn_id: 'turn-1' }))
      }
      if (url.endsWith('/cancel') && init?.method === 'POST') {
        cancelRequests += 1
        return jsonResponse({ cancel_requested: true })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderChat(`/chat/${baseSession.id}`, 10_000)
    await userEvent.click(await screen.findByRole('button', { name: '停止' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('已请求在下一个可停止点停止')
    expect(cancelRequests).toBe(1)
  })

  it('clears composer and rename drafts when navigation changes the session', async () => {
    const sessionA = { ...baseSession, id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', chat_id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', title: 'Session A' }
    const sessionB = { ...baseSession, id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', chat_id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', title: 'Session B' }
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([sessionA, sessionB])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/messages?limit=200')) return jsonResponse(history())
      throw new Error(`Unexpected request: ${url}`)
    }))
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    const router = createMemoryRouter([
      { path: '/chat/:sessionId', element: <ChatPage pollIntervalMs={5} /> },
    ], { initialEntries: [`/chat/${sessionA.id}`] })
    render(<QueryClientProvider client={queryClient}><RouterProvider router={router} /></QueryClientProvider>)
    const user = userEvent.setup()

    await user.type(await screen.findByRole('textbox', { name: '消息' }), 'Session A draft')
    const fileInput = document.querySelector<HTMLInputElement>('input.chat-file-input')
    expect(fileInput).not.toBeNull()
    await user.upload(fileInput!, new File(['attachment'], 'session-a.txt', { type: 'text/plain' }))
    await user.click(screen.getByRole('button', { name: '重命名' }))
    const titleInput = screen.getByRole('textbox', { name: '会话标题' })
    await user.clear(titleInput)
    await user.type(titleInput, 'A title draft')

    await act(async () => { await router.navigate(`/chat/${sessionB.id}`) })

    expect(await screen.findByRole('textbox', { name: '消息' })).toHaveValue('')
    expect(screen.queryByText('session-a.txt')).not.toBeInTheDocument()
    expect(screen.queryByRole('textbox', { name: '会话标题' })).not.toBeInTheDocument()
  })

  it('keeps every composer control usable while a session stream is running', async () => {
    const sessionA = { ...baseSession, id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', chat_id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa' }
    const sessionB = { ...baseSession, id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', chat_id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb' }
    let streamController: ReadableStreamDefaultController<Uint8Array> | undefined
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([sessionA, sessionB])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/messages?limit=200')) return jsonResponse(history())
      if (url.includes('/api/workspace/files/') && init?.method === 'PUT') return jsonResponse({ created: true })
      if (url === `/api/sessions/${sessionA.id}/messages` && init?.method === 'POST') {
        return new Response(new ReadableStream<Uint8Array>({
          start(controller) { streamController = controller },
        }), { headers: { 'Content-Type': 'application/x-ndjson' } })
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    const router = createMemoryRouter([
      { path: '/chat/:sessionId', element: <ChatPage pollIntervalMs={5} /> },
    ], { initialEntries: [`/chat/${sessionA.id}`] })
    render(<QueryClientProvider client={queryClient}><RouterProvider router={router} /></QueryClientProvider>)
    const user = userEvent.setup()

    await user.type(await screen.findByRole('textbox', { name: '消息' }), 'Run A')
    const fileInput = document.querySelector<HTMLInputElement>('input.chat-file-input')
    expect(fileInput).not.toBeNull()
    await user.upload(fileInput!, new File(['attachment'], 'context.txt', { type: 'text/plain' }))
    await user.click(screen.getByRole('button', { name: '发送消息' }))
    await waitFor(() => expect(streamController).toBeDefined())

    // The long-lived stream never locks the composer: typing, attachments,
    // and the effort selector all stay usable while session A streams.
    expect(screen.getByRole('textbox', { name: '消息' })).toBeEnabled()
    expect(fileInput).toBeEnabled()
    expect(screen.queryByRole('list', { name: '待发送附件' })).not.toBeInTheDocument()
    expect(screen.getByRole('combobox', { name: '思考强度' })).toBeEnabled()
    expect(document.querySelector<HTMLButtonElement>('.composer-actions .text-button')).toBeEnabled()

    await act(async () => { await router.navigate(`/chat/${sessionB.id}`) })

    // Session B gets its own free composer; A's background stream is untouched.
    const composerB = await screen.findByRole('textbox', { name: '消息' })
    expect(composerB).toBeEnabled()
    expect(document.querySelector<HTMLInputElement>('input.chat-file-input')).toBeEnabled()
    expect(document.querySelector<HTMLButtonElement>('.composer-actions .text-button')).toBeEnabled()
    expect(screen.getByRole('button', { name: '发送消息' })).toBeDisabled()
    await user.type(composerB, 'Run B')
    expect(screen.getByRole('button', { name: '发送消息' })).toBeEnabled()
    expect(fetchMock.mock.calls.filter(([url, init]) => String(url).endsWith('/messages') && init?.method === 'POST')).toHaveLength(1)

    await act(async () => streamController?.close())
  })

  it('queues a same-session follow-up while Turn 1 keeps streaming live', async () => {
    await i18n.changeLanguage('en')
    let turnOneController: ReadableStreamDefaultController<Uint8Array> | undefined
    let queuedController: ReadableStreamDefaultController<Uint8Array> | undefined
    let postedCount = 0
    const encoder = new TextEncoder()
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/messages?limit=200')) {
        return jsonResponse(history({ status: 'running', active_turn_id: 'turn-1' }))
      }
      if (url === `/api/sessions/${baseSession.id}/messages` && init?.method === 'POST') {
        postedCount += 1
        return new Response(new ReadableStream<Uint8Array>({
          start(controller) {
            if (postedCount === 1) turnOneController = controller
            else queuedController = controller
          },
        }), { headers: { 'Content-Type': 'application/x-ndjson' } })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    renderChat(`/chat/${baseSession.id}`, 10_000)
    const user = userEvent.setup()

    // Turn 1 starts and streams partial text. The history already reports a
    // running turn, so the send button is labeled as a queue action.
    await user.type(await screen.findByRole('textbox', { name: 'Message' }), 'Long task')
    await user.click(screen.getByRole('button', { name: /Queue follow-up|Send message/ }))
    await waitFor(() => expect(turnOneController).toBeDefined())
    await act(async () => {
      turnOneController?.enqueue(encoder.encode([
        '{"type":"message_accepted","message_id":"message-1","disposition":"started","created_session":false}',
        '{"type":"turn_started","turn_id":"turn-1","message_ids":["message-1"]}',
        '{"type":"token_delta","turn_id":"turn-1","channel":"text","text":"Turn 1 partial answer"}',
        '',
      ].join('\n')))
    })
    expect(screen.getByText('Turn 1 partial answer')).toBeInTheDocument()

    // The composer stays free while Turn 1 streams: send a follow-up now.
    // While the agent works, the send button is explicitly a queue action.
    const composer = screen.getByRole('textbox', { name: 'Message' })
    expect(composer).toBeEnabled()
    await user.type(composer, 'Follow up question')
    const queueButton = screen.getByRole('button', { name: /Queue follow-up/ })
    expect(queueButton).toBeEnabled()
    await user.click(queueButton)
    await waitFor(() => expect(queuedController).toBeDefined())
    await act(async () => {
      queuedController?.enqueue(encoder.encode([
        '{"type":"message_accepted","message_id":"message-2","disposition":"queued","created_session":false}',
        '',
      ].join('\n')))
    })

    // Turn 1's live preview is untouched, and the follow-up shows as Queued.
    expect(screen.getByText('Turn 1 partial answer')).toBeInTheDocument()
    expect(await screen.findByText('Follow up question')).toBeInTheDocument()
    expect(screen.getByText('Queued')).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(postedCount).toBe(2)
    expect(composer).toBeEnabled()

    await act(async () => {
      queuedController?.close()
      turnOneController?.close()
    })
  })

  it('keeps sessions independent: stream A in the background while sending in B', async () => {
    await i18n.changeLanguage('en')
    const sessionA = { ...baseSession, id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', chat_id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', title: 'Session A' }
    const sessionB = { ...baseSession, id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', chat_id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', title: 'Session B' }
    let streamA: ReadableStreamDefaultController<Uint8Array> | undefined
    let streamB: ReadableStreamDefaultController<Uint8Array> | undefined
    const encoder = new TextEncoder()
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([sessionA, sessionB])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/messages?limit=200')) return jsonResponse(history())
      if (url === `/api/sessions/${sessionA.id}/messages` && init?.method === 'POST') {
        return new Response(new ReadableStream<Uint8Array>({
          start(controller) { streamA = controller },
        }), { headers: { 'Content-Type': 'application/x-ndjson' } })
      }
      if (url === `/api/sessions/${sessionB.id}/messages` && init?.method === 'POST') {
        return new Response(new ReadableStream<Uint8Array>({
          start(controller) { streamB = controller },
        }), { headers: { 'Content-Type': 'application/x-ndjson' } })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    const router = createMemoryRouter([
      { path: '/chat/:sessionId', element: <ChatPage pollIntervalMs={10_000} /> },
    ], { initialEntries: [`/chat/${sessionA.id}`] })
    render(<QueryClientProvider client={queryClient}><RouterProvider router={router} /></QueryClientProvider>)
    const user = userEvent.setup()

    // Start a long turn in session A.
    await user.type(await screen.findByRole('textbox', { name: 'Message' }), 'Long task A')
    await user.click(screen.getByRole('button', { name: 'Send message' }))
    await waitFor(() => expect(streamA).toBeDefined())
    await act(async () => {
      streamA?.enqueue(encoder.encode([
        '{"type":"message_accepted","message_id":"message-a1","disposition":"started","created_session":false}',
        '{"type":"turn_started","turn_id":"turn-a1","message_ids":["message-a1"]}',
        '{"type":"token_delta","turn_id":"turn-a1","channel":"text","text":"Background A stream"}',
        '',
      ].join('\n')))
    })

    // Switch to session B and send independently while A keeps streaming.
    await act(async () => { await router.navigate(`/chat/${sessionB.id}`) })
    const composerB = await screen.findByRole('textbox', { name: 'Message' })
    expect(composerB).toBeEnabled()
    await user.type(composerB, 'Hello B')
    await user.click(screen.getByRole('button', { name: 'Send message' }))
    await waitFor(() => expect(streamB).toBeDefined())
    await act(async () => {
      streamB?.enqueue(encoder.encode([
        '{"type":"message_accepted","message_id":"message-b1","disposition":"started","created_session":false}',
        '{"type":"turn_finished","turn_id":"turn-b1","status":"completed"}',
        '',
      ].join('\n')))
    })
    expect(screen.getByText('Hello B')).toBeInTheDocument()

    // Session A's background stream survived the switch: its live preview is intact.
    await act(async () => { await router.navigate(`/chat/${sessionA.id}`) })
    expect(await screen.findByText('Background A stream')).toBeInTheDocument()

    await act(async () => {
      streamA?.close()
      streamB?.close()
    })
  })

  it('treats a same-tab stream_replaced as a silent handoff', async () => {
    await i18n.changeLanguage('en')
    let streamController: ReadableStreamDefaultController<Uint8Array> | undefined
    const encoder = new TextEncoder()
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/messages?limit=200')) return jsonResponse(history())
      if (url === `/api/sessions/${baseSession.id}/messages` && init?.method === 'POST') {
        return new Response(new ReadableStream<Uint8Array>({
          start(controller) { streamController = controller },
        }), { headers: { 'Content-Type': 'application/x-ndjson' } })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    renderChat(`/chat/${baseSession.id}`, 10_000)
    const user = userEvent.setup()

    await user.type(await screen.findByRole('textbox', { name: 'Message' }), 'Run task')
    await user.click(screen.getByRole('button', { name: 'Send message' }))
    await waitFor(() => expect(streamController).toBeDefined())
    await act(async () => {
      streamController?.enqueue(encoder.encode([
        '{"type":"message_accepted","message_id":"message-1","disposition":"started","created_session":false}',
        '{"type":"turn_started","turn_id":"turn-1","message_ids":["message-1"]}',
        '{"type":"token_delta","turn_id":"turn-1","channel":"text","text":"Partial before handoff"}',
        '',
      ].join('\n')))
    })
    expect(screen.getByText('Partial before handoff')).toBeInTheDocument()

    // A newer message takes over the live preview: no misleading error notice.
    await act(async () => {
      streamController?.enqueue(encoder.encode([
        '{"type":"stream_replaced","message_id":"message-1","by_message_id":"message-2"}',
        '',
      ].join('\n')))
    })
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(screen.queryByText('Partial before handoff')).not.toBeInTheDocument()
    expect(screen.getByRole('textbox', { name: 'Message' })).toBeEnabled()

    await act(async () => streamController?.close())
  })

  it('keeps the composer usable while a session-list refresh hangs after sending', async () => {
    let sessionLoads = 0
    let streamController: ReadableStreamDefaultController<Uint8Array> | undefined
    const pendingRefresh = new Promise<Response>(() => undefined)
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') {
        sessionLoads += 1
        return sessionLoads <= 2 ? jsonResponse([baseSession]) : pendingRefresh
      }
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/messages?limit=200')) return jsonResponse(history())
      if (url === `/api/sessions/${baseSession.id}/messages` && init?.method === 'POST') {
        return new Response(new ReadableStream<Uint8Array>({
          start(controller) { streamController = controller },
        }), { headers: { 'Content-Type': 'application/x-ndjson' } })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    renderChat(`/chat/${baseSession.id}`)
    const user = userEvent.setup()

    const composer = await screen.findByRole('textbox', { name: '消息' })
    await user.type(composer, 'Run task')
    await user.click(screen.getByRole('button', { name: '发送消息' }))
    await waitFor(() => expect(streamController).toBeDefined())

    // Neither the open stream nor the pending session-list refresh locks the
    // composer: the user can keep drafting the next message immediately.
    expect(composer).toBeEnabled()
    expect(document.querySelector<HTMLInputElement>('input.chat-file-input')).toBeEnabled()
    await user.type(composer, 'follow-up draft')
    expect(composer).toHaveValue('follow-up draft')

    await act(async () => streamController?.close())

    await waitFor(() => expect(sessionLoads).toBeGreaterThanOrEqual(3))
    expect(composer).toBeEnabled()
    expect(document.querySelector<HTMLInputElement>('input.chat-file-input')).toBeEnabled()
  })

  it('does not let a late rename success close the next session editor', async () => {
    const sessionA = { ...baseSession, id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', chat_id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', title: 'Session A' }
    const sessionB = { ...baseSession, id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', chat_id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', title: 'Session B' }
    let finishRename: ((response: Response) => void) | undefined
    const renameResponse = new Promise<Response>((resolve) => { finishRename = resolve })
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([sessionA, sessionB])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/messages?limit=200')) return jsonResponse(history())
      if (url === `/api/sessions/${sessionA.id}` && init?.method === 'PATCH') return renameResponse
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    const router = createMemoryRouter([
      { path: '/chat/:sessionId', element: <ChatPage pollIntervalMs={5} /> },
    ], { initialEntries: [`/chat/${sessionA.id}`] })
    render(<QueryClientProvider client={queryClient}><RouterProvider router={router} /></QueryClientProvider>)
    const user = userEvent.setup()

    await screen.findByRole('textbox', { name: '消息' })
    await user.click(screen.getByRole('button', { name: '重命名' }))
    await user.clear(screen.getByRole('textbox', { name: '会话标题' }))
    await user.type(screen.getByRole('textbox', { name: '会话标题' }), 'Renamed A')
    await user.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(
      `/api/sessions/${sessionA.id}`,
      expect.objectContaining({ method: 'PATCH' }),
    ))

    await act(async () => { await router.navigate(`/chat/${sessionB.id}`) })
    await user.click(screen.getByRole('button', { name: '重命名' }))
    const sessionBTitle = screen.getByRole('textbox', { name: '会话标题' })
    await user.clear(sessionBTitle)
    await user.type(sessionBTitle, 'Session B draft')
    await act(async () => { finishRename?.(jsonResponse({ ...sessionA, title: 'Renamed A' })) })

    expect(screen.getByRole('textbox', { name: '会话标题' })).toHaveValue('Session B draft')
  })

  it('does not surface a late rename failure after leaving its target session', async () => {
    const sessionA = { ...baseSession, id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', chat_id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', title: 'Session A' }
    const sessionB = { ...baseSession, id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', chat_id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', title: 'Session B' }
    let finishRename: ((response: Response) => void) | undefined
    const renameResponse = new Promise<Response>((resolve) => { finishRename = resolve })
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([sessionA, sessionB])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/messages?limit=200')) return jsonResponse(history())
      if (url === `/api/sessions/${sessionA.id}` && init?.method === 'PATCH') return renameResponse
      throw new Error(`Unexpected request: ${url}`)
    }))
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    const router = createMemoryRouter([
      { path: '/chat/:sessionId', element: <ChatPage pollIntervalMs={5} /> },
    ], { initialEntries: [`/chat/${sessionA.id}`] })
    render(<QueryClientProvider client={queryClient}><RouterProvider router={router} /></QueryClientProvider>)
    const user = userEvent.setup()

    await screen.findByRole('textbox', { name: '消息' })
    await user.click(screen.getByRole('button', { name: '重命名' }))
    await user.click(screen.getByRole('button', { name: '保存' }))
    await act(async () => { await router.navigate(`/chat/${sessionB.id}`) })
    await act(async () => {
      finishRename?.(jsonResponse({ code: 'session_conflict', message: 'Rename rejected.' }, 409))
      await Promise.resolve()
    })
    await act(async () => { await router.navigate(`/chat/${sessionA.id}`) })

    expect(screen.queryByText(/Rename rejected/)).not.toBeInTheDocument()
  })

  it('resets destructive confirmation when navigation changes the target session', async () => {
    const sessionA = { ...baseSession, id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', chat_id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa' }
    const sessionB = { ...baseSession, id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', chat_id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb' }
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([sessionA, sessionB])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/messages?limit=200')) return jsonResponse(history())
      throw new Error(`Unexpected request: ${url}`)
    }))
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    const router = createMemoryRouter([
      { path: '/chat/:sessionId', element: <ChatPage pollIntervalMs={5} /> },
    ], { initialEntries: [`/chat/${sessionA.id}`] })
    render(<QueryClientProvider client={queryClient}><RouterProvider router={router} /></QueryClientProvider>)
    const user = userEvent.setup()

    await screen.findByRole('textbox', { name: '消息' })
    await user.click(screen.getByRole('button', { name: '删除' }))
    expect(screen.getByRole('button', { name: '确认删除' })).toBeInTheDocument()

    await act(async () => { await router.navigate(`/chat/${sessionB.id}`) })

    expect(await screen.findByRole('button', { name: '删除' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '确认删除' })).not.toBeInTheDocument()
  })

  it('does not navigate away from a new session when an earlier deletion completes late', async () => {
    const sessionA = { ...baseSession, id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', chat_id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa' }
    const sessionB = { ...baseSession, id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', chat_id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb' }
    let finishDelete: ((response: Response) => void) | undefined
    const deleteResponse = new Promise<Response>((resolve) => { finishDelete = resolve })
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([sessionA, sessionB])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/messages?limit=200')) return jsonResponse(history())
      if (url === `/api/sessions/${sessionA.id}` && init?.method === 'DELETE') return deleteResponse
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    const router = createMemoryRouter([
      { path: '/chat', element: <ChatPage pollIntervalMs={5} /> },
      { path: '/chat/:sessionId', element: <ChatPage pollIntervalMs={5} /> },
    ], { initialEntries: [`/chat/${sessionA.id}`] })
    render(<QueryClientProvider client={queryClient}><RouterProvider router={router} /></QueryClientProvider>)
    const user = userEvent.setup()

    await screen.findByRole('textbox', { name: '消息' })
    await user.click(screen.getByRole('button', { name: '删除' }))
    await user.click(screen.getByRole('button', { name: '确认删除' }))
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(
      `/api/sessions/${sessionA.id}`,
      expect.objectContaining({ method: 'DELETE' }),
    ))
    await act(async () => { await router.navigate(`/chat/${sessionB.id}`) })
    await act(async () => { finishDelete?.(new Response(null, { status: 204 })) })

    expect(await screen.findByRole('button', { name: '删除' })).toBeEnabled()
    expect(router.state.location.pathname).toBe(`/chat/${sessionB.id}`)
  })

  it('treats an already absent conversation as a completed deletion', async () => {
    let deleteRequested = false
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse(deleteRequested ? [] : [baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/messages?limit=200')) return jsonResponse(history())
      if (url === `/api/sessions/${baseSession.id}` && init?.method === 'DELETE') {
        deleteRequested = true
        return jsonResponse({ code: 'session_not_found', message: 'Conversation not found.' }, 404)
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    const user = userEvent.setup()
    renderChat(`/chat/${baseSession.id}`)

    await screen.findByRole('textbox', { name: '消息' })
    await user.click(screen.getByRole('button', { name: '删除' }))
    await user.click(screen.getByRole('button', { name: '确认删除' }))

    expect(await screen.findByRole('heading', { name: '今天想让 OvO 做什么？' })).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('shows the stable Server code for Chat control errors', async () => {
    let deleteRequests = 0
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/messages?limit=200')) return jsonResponse(history())
      if (url === `/api/sessions/${baseSession.id}` && init?.method === 'DELETE') {
        deleteRequests += 1
        const message = deleteRequests === 1
          ? 'Delete the cron job first.'
          : 'Delete the cron job first. (session_has_cron_job)'
        return jsonResponse({ code: 'session_has_cron_job', message }, 409)
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    const user = userEvent.setup()
    renderChat(`/chat/${baseSession.id}`)

    await screen.findByRole('textbox', { name: '消息' })
    await user.click(screen.getByRole('button', { name: '删除' }))
    await user.click(screen.getByRole('button', { name: '确认删除' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Delete the cron job first. (session_has_cron_job)')
    await user.click(screen.getByRole('button', { name: '删除' }))
    await user.click(screen.getByRole('button', { name: '确认删除' }))
    await waitFor(() => {
      expect(deleteRequests).toBe(2)
      expect(screen.getByRole('alert').textContent).toBe('Delete the cron job first. (session_has_cron_job)')
    })
  })

  it('advances recovery with the last returned row instead of the session-global latest id', async () => {
    const messages = Array.from({ length: 200 }, (_, index) => ({
      id: `message-${index + 1}`,
      session_id: baseSession.id,
      role: 'assistant',
      message_kind: 'assistant',
      content: [{ type: 'text', text: `chunk ${index + 1}` }],
      delivery_refs: [],
      created_at: `2026-08-26T10:${String(Math.floor(index / 60)).padStart(2, '0')}:${String(index % 60).padStart(2, '0')}Z`,
    }))
    const fetchMock = vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        return jsonResponse(history({
          messages: [{ ...messages[0], id: 'anchor', content: [{ type: 'text', text: 'anchor' }] }],
          status: 'running',
          last_message_id: 'anchor',
        }))
      }
      if (url.includes('/messages?after=anchor')) {
        return jsonResponse(history({ messages, status: 'idle', last_message_id: 'message-400' }))
      }
      if (url.includes('/messages?after=message-200')) {
        return jsonResponse(history({
          messages: [{ ...messages[0], id: 'message-201', content: [{ type: 'text', text: 'caught up' }] }],
          status: 'idle',
          last_message_id: 'message-400',
        }))
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)

    renderChat(`/chat/${baseSession.id}`, 1)

    expect(await screen.findByText('caught up')).toBeInTheDocument()
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes('after=message-200'))).toBe(true)
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes('after=message-400'))).toBe(false)
  })

  it('marks the latest visible message as read and offers explicit recovery', async () => {
    let historyCalls = 0
    let revealLatest: (() => void) | undefined
    vi.stubGlobal('IntersectionObserver', class {
      constructor(callback: IntersectionObserverCallback) {
        revealLatest = () => callback([{ isIntersecting: true } as IntersectionObserverEntry], this as unknown as IntersectionObserver)
      }
      observe(): void {}
      disconnect(): void {}
    })
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([{ ...baseSession, unread: true }])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        historyCalls += 1
        return jsonResponse(history({
          messages: [{
            id: 'message-1', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
            content: [{ type: 'text', text: 'visible answer' }], delivery_refs: [],
            created_at: '2026-08-26T10:00:01Z',
          }],
          last_message_id: 'message-400',
        }))
      }
      if (url.includes('/messages?after=message-1')) {
        historyCalls += 1
        return jsonResponse(history({
          messages: [{
            id: 'message-400', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
            content: [{ type: 'text', text: 'latest answer' }], delivery_refs: [],
            created_at: '2026-08-26T10:00:02Z',
          }],
          last_message_id: 'message-400',
        }))
      }
      if (url === `/api/sessions/${baseSession.id}` && init?.method === 'PATCH') {
        return jsonResponse({ ...baseSession, unread: false })
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)

    renderChat(`/chat/${baseSession.id}`, 10_000)

    expect(await screen.findByText('visible answer')).toBeInTheDocument()
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === 'PATCH')).toBe(false)
    await act(async () => revealLatest?.())
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(
      `/api/sessions/${baseSession.id}`,
      expect.objectContaining({
        method: 'PATCH',
        body: JSON.stringify({ read_through_message_id: 'message-1' }),
      }),
    ))

    await userEvent.click(screen.getByRole('button', { name: '刷新' }))
    await waitFor(() => expect(historyCalls).toBe(2))
  })

  it('marks a shared channel session read for a non-managing member', async () => {
    let revealLatest: (() => void) | undefined
    vi.stubGlobal('IntersectionObserver', class {
      constructor(callback: IntersectionObserverCallback) {
        revealLatest = () => callback([{ isIntersecting: true } as IntersectionObserverEntry], this as unknown as IntersectionObserver)
      }
      observe(): void {}
      disconnect(): void {}
    })
    const channelSession = {
      ...baseSession,
      scope: 'channel',
      user_id: null,
      session_key: 'discord:channel-1',
      channel: 'discord',
      chat_id: 'channel-1',
      title: 'Team room',
      can_manage: false,
      unread: true,
    }
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([channelSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        return jsonResponse(history({
          messages: [{
            id: 'message-1', session_id: channelSession.id, role: 'assistant', message_kind: 'assistant',
            content: [{ type: 'text', text: 'channel answer' }], delivery_refs: [],
            created_at: '2026-08-26T10:00:01Z',
          }],
          last_message_id: 'message-1',
        }))
      }
      if (url === `/api/sessions/${channelSession.id}` && init?.method === 'PATCH') {
        return jsonResponse({ ...channelSession, unread: false })
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)

    renderChat(`/chat/${channelSession.id}`, 10_000)

    expect(await screen.findByText('channel answer')).toBeInTheDocument()
    await act(async () => revealLatest?.())
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(
      `/api/sessions/${channelSession.id}`,
      expect.objectContaining({
        method: 'PATCH',
        body: JSON.stringify({ read_through_message_id: 'message-1' }),
      }),
    ))
  })

  it('shows a clear ambiguous-send warning without retrying', async () => {
    const user = userEvent.setup()
    const sessionId = '22222222-2222-4222-8222-222222222222'
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/api/workspace/files/') && init?.method === 'PUT') return jsonResponse({ created: true })
      if (init?.method === 'POST' && url.includes('/messages')) throw new TypeError('network lost')
      if (url.includes('/messages?limit=200')) return jsonResponse(history())
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)

    renderChat('/chat', 5, () => sessionId)
    const textbox = await screen.findByRole('textbox', { name: '消息' })
    const fileInput = document.querySelector<HTMLInputElement>('input.chat-file-input')
    expect(fileInput).not.toBeNull()
    await user.upload(fileInput!, new File(['attachment'], 'report.txt', { type: 'text/plain' }))
    expect(await screen.findByText('就绪')).toBeInTheDocument()
    await user.type(textbox, 'hello')
    await user.click(screen.getByRole('button', { name: '发送消息' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Server 确认前连接中断')
    const postCalls = fetchMock.mock.calls.filter(([url, init]) => String(url).includes('/messages') && init?.method === 'POST')
    expect(postCalls).toHaveLength(1)
    await waitFor(() => expect(fetchMock.mock.calls.some(([url, init]) => (
      String(url).includes(`/api/sessions/${sessionId}/messages?limit=200`) && init?.method === undefined
    ))).toBe(true))
    expect(screen.getByRole('textbox', { name: '消息' })).toHaveValue('hello')
    expect(screen.getByText('report.txt')).toBeInTheDocument()
    expect(screen.getByText('就绪')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '发送消息' }))
    await waitFor(() => expect(fetchMock.mock.calls.filter(([url, init]) => (
      String(url).includes('/messages') && init?.method === 'POST'
    ))).toHaveLength(2))
    expect(fetchMock.mock.calls.filter(([url, init]) => (
      String(url).includes('/api/workspace/files/') && init?.method === 'PUT'
    ))).toHaveLength(1)
  })

  it('fences late stream events when the user navigates to another conversation', async () => {
    const sessionA = { ...baseSession, id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', chat_id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa' }
    const sessionB = { ...baseSession, id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', chat_id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb' }
    let streamController: ReadableStreamDefaultController<Uint8Array> | undefined
    const encoder = new TextEncoder()
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([sessionA, sessionB])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes(`/api/sessions/${sessionA.id}/messages?limit=200`)) return jsonResponse(history())
      if (url.includes(`/api/sessions/${sessionB.id}/messages?limit=200`)) {
        return jsonResponse(history({
          messages: [{
            id: 'message-b', session_id: sessionB.id, role: 'assistant', message_kind: 'assistant',
            content: [{ type: 'text', text: 'B canonical answer' }], delivery_refs: [],
            created_at: '2026-08-26T10:00:01Z',
          }],
          last_message_id: 'message-b',
        }))
      }
      if (url === `/api/sessions/${sessionA.id}/messages` && init?.method === 'POST') {
        return new Response(new ReadableStream<Uint8Array>({
          start(controller) { streamController = controller },
        }), { headers: { 'Content-Type': 'application/x-ndjson' } })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    const router = createMemoryRouter([
      { path: '/chat/:sessionId', element: <ChatPage pollIntervalMs={5} /> },
    ], { initialEntries: [`/chat/${sessionA.id}`] })
    render(<QueryClientProvider client={queryClient}><RouterProvider router={router} /></QueryClientProvider>)
    const user = userEvent.setup()

    await user.type(await screen.findByRole('textbox', { name: '消息' }), 'run A')
    await user.click(screen.getByRole('button', { name: '发送消息' }))
    await waitFor(() => expect(streamController).toBeDefined())
    await act(async () => {
      streamController?.enqueue(encoder.encode('{"type":"message_accepted","message_id":"message-a","disposition":"started","created_session":false}\n'))
    })
    await act(async () => { await router.navigate(`/chat/${sessionB.id}`) })
    expect(await screen.findByText('B canonical answer')).toBeInTheDocument()

    await act(async () => {
      streamController?.enqueue(encoder.encode('{"type":"token_delta","turn_id":"turn-a","channel":"text","text":"A leaked preview"}\n'))
      streamController?.enqueue(encoder.encode(`{"type":"message_persisted","turn_id":"turn-a","message":{"id":"assistant-a","session_id":"${sessionA.id}","role":"assistant","message_kind":"assistant","content":[{"type":"text","text":"A persisted answer"}],"attachment_refs":[],"delivery_refs":[],"created_at":"2026-08-26T10:00:02Z"}}\n`))
    })

    expect(screen.queryByText('A leaked preview')).not.toBeInTheDocument()
    expect(screen.queryByText('A persisted answer')).not.toBeInTheDocument()
    expect(screen.getByText('B canonical answer')).toBeInTheDocument()
    await act(async () => streamController?.close())
  })

  it('recovers from the last GET cursor so a promoted human message is not skipped', async () => {
    const user = userEvent.setup()
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        return jsonResponse(history({
          messages: [{
            id: 'anchor', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
            content: [{ type: 'text', text: 'Earlier answer' }], delivery_refs: [],
            created_at: '2026-08-26T10:00:00Z',
          }],
          last_message_id: 'anchor',
        }))
      }
      if (url.includes('/messages?after=anchor')) {
        return jsonResponse(history({
          messages: [
            {
              id: 'human-message', session_id: baseSession.id, role: 'user', message_kind: 'human',
              content: [{ type: 'text', text: 'Keep my question' }], delivery_refs: [],
              created_at: '2026-08-26T10:00:01Z',
            },
            {
              id: 'assistant-message', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
              content: [{ type: 'text', text: 'Canonical answer' }], attachment_refs: [], delivery_refs: [],
              created_at: '2026-08-26T10:00:02Z',
            },
          ],
          last_message_id: 'assistant-message',
        }))
      }
      if (url.includes('/messages?after=assistant-message')) return jsonResponse(history())
      if (url === `/api/sessions/${baseSession.id}/messages` && init?.method === 'POST') {
        const records = [
          { type: 'message_accepted', message_id: 'human-message', disposition: 'started', created_session: false },
          {
            type: 'message_persisted', turn_id: 'turn-1',
            message: {
              id: 'assistant-message', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
              content: [{ type: 'text', text: 'Canonical answer' }], attachment_refs: [], delivery_refs: [],
              created_at: '2026-08-26T10:00:02Z',
            },
          },
          { type: 'turn_finished', turn_id: 'turn-1', status: 'completed' },
        ]
        return new Response(records.map((record) => JSON.stringify(record)).join('\n') + '\n', {
          headers: { 'Content-Type': 'application/x-ndjson' },
        })
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)

    renderChat(`/chat/${baseSession.id}`)
    await user.type(await screen.findByRole('textbox', { name: '消息' }), 'Keep my question')
    await user.click(screen.getByRole('button', { name: '发送消息' }))

    await waitFor(() => expect(screen.getByText('Canonical answer')).toBeInTheDocument())
    await waitFor(() => expect(fetchMock.mock.calls.some(([url]) => String(url).includes('after=anchor'))).toBe(true))
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes('after=assistant-message'))).toBe(false)
    expect(await screen.findByText('Keep my question')).toBeInTheDocument()
  })

  it('shows online devices in a linked header menu', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([])
      if (url === '/api/devices') return jsonResponse([
        { id: 'device-1', name: 'laptop-cn', online: true },
        { id: 'device-2', name: 'devbox', online: false },
      ])
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderChat('/chat')

    expect(await screen.findByText('1 台设备在线')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /laptop-cn/ })).toHaveAttribute('href', '/devices/laptop-cn')
    expect(screen.getByRole('link', { name: /devbox/ })).toHaveAttribute('href', '/devices/devbox')
  })

  it('uses a client UUID for the first POST and reconciles repeated persisted snapshots', async () => {
    const user = userEvent.setup()
    const sessionId = '22222222-2222-4222-8222-222222222222'
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/messages?limit=200')) return jsonResponse(history())
      if (init?.method === 'POST' && url === `/api/sessions/${sessionId}/messages`) {
        const records = [
          { type: 'message_accepted', message_id: 'message-user', disposition: 'started', created_session: true },
          {
            type: 'message_persisted', turn_id: 'turn-1',
            message: {
              id: 'message-assistant', session_id: sessionId, role: 'assistant', message_kind: 'assistant',
              content: [{ type: 'text', text: 'draft answer' }], attachment_refs: [], delivery_refs: [],
              created_at: '2026-08-26T10:00:01Z',
            },
          },
          {
            type: 'message_persisted', turn_id: 'turn-1',
            message: {
              id: 'message-assistant', session_id: sessionId, role: 'assistant', message_kind: 'assistant',
              content: [{ type: 'text', text: 'final answer' }], attachment_refs: [], delivery_refs: [{ type: 'workspace_file', filename: 'report.txt' }],
              created_at: '2026-08-26T10:00:01Z',
            },
          },
          { type: 'turn_finished', turn_id: 'turn-1', status: 'completed' },
        ]
        const body = records.map((record) => JSON.stringify(record)).join('\n') + '\n'
        return new Response(body, { status: 200, headers: { 'Content-Type': 'application/x-ndjson' } })
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)

    renderChat('/chat', 5, () => sessionId)
    const scroll = document.querySelector<HTMLElement>('.chat-scroll')
    expect(scroll).not.toBeNull()
    Object.defineProperty(scroll, 'scrollHeight', { configurable: true, value: 720 })
    await user.type(await screen.findByRole('textbox', { name: '消息' }), 'hello')
    await user.click(screen.getByRole('button', { name: '发送消息' }))

    expect(await screen.findByText('final answer')).toBeInTheDocument()
    expect(screen.queryByText('draft answer')).not.toBeInTheDocument()
    await waitFor(() => expect(scroll?.scrollTop).toBe(720))
    expect(fetchMock.mock.calls.filter(([url, init]) => url === `/api/sessions/${sessionId}/messages` && init?.method === 'POST')).toHaveLength(1)
  })

  it('renders shared channel sessions with a personal resource toggle and hides manage controls for non-admins', async () => {
    await i18n.changeLanguage('en')
    let allowPersonal = false
    const channelSession = {
      ...baseSession,
      id: 'cccccccc-cccc-4ccc-8ccc-cccccccccccc',
      scope: 'channel' as const,
      user_id: null,
      channel_binding_id: 'dddddddd-dddd-4ddd-8ddd-dddddddddddd',
      channel: 'discord',
      chat_id: 'channel-99',
      session_key: 'discord:bot-1:channel-99',
      title: '#backend',
      can_manage: false,
      allow_personal_resources: false,
    }
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') {
        return jsonResponse([{ ...channelSession, allow_personal_resources: allowPersonal }])
      }
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes(`/api/sessions/${channelSession.id}/messages?limit=200`)) {
        return jsonResponse(history())
      }
      if (url === `/api/sessions/${channelSession.id}/settings` && init?.method === 'PUT') {
        const body = JSON.parse(String(init.body)) as { allow_personal_resources: boolean }
        allowPersonal = body.allow_personal_resources
        return jsonResponse({
          session_id: channelSession.id,
          allow_personal_resources: allowPersonal,
        })
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    const user = userEvent.setup()

    renderChat(`/chat/${channelSession.id}`)

    expect(await screen.findByText('This shared discord channel conversation is read-only in the browser.')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Rename' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Delete' })).not.toBeInTheDocument()

    const toggle = screen.getByRole('checkbox', {
      name: 'Allow @OvO to access my personal resources in this group',
    })
    expect(toggle).not.toBeChecked()

    await user.click(toggle)
    await waitFor(() => expect(toggle).toBeChecked())
    expect(
      fetchMock.mock.calls.some(
        ([url, init]) => url === `/api/sessions/${channelSession.id}/settings` && init?.method === 'PUT',
      ),
    ).toBe(true)
  })

  it('shows Stop inside the composer while running or sending and keeps the header free of Stop', async () => {
    await i18n.changeLanguage('en')
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/cancel') && init?.method === 'POST') return jsonResponse({ cancel_requested: true })
      if (url.includes('/messages?limit=200')) {
        return jsonResponse(history({ status: 'running', active_turn_id: 'turn-1' }))
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    const user = userEvent.setup()

    renderChat(`/chat/${baseSession.id}`, 10_000)

    const stopButton = await screen.findByRole('button', { name: 'Stop' })
    expect(stopButton.closest('header')).toBeNull()
    expect(stopButton.closest('form')).not.toBeNull()

    await user.click(stopButton)
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith(`/api/sessions/${baseSession.id}/cancel`))).toBe(true)

    // With typed content while the agent still works, Stop stays visible AND
    // the send button becomes an explicit queue-follow-up action.
    await user.type(screen.getByRole('textbox', { name: 'Message' }), 'Follow up')
    expect(screen.getByRole('button', { name: 'Stop' })).toBeEnabled()
    expect(screen.getByRole('button', { name: /Queue follow-up/ })).toBeEnabled()
  })

  it('replaces the sending spinner with an enabled Stop button during an in-flight POST', async () => {
    await i18n.changeLanguage('en')
    let resolveStream: (() => void) | null = null
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/cancel') && init?.method === 'POST') return jsonResponse({ cancel_requested: true })
      if (url.includes('/messages?limit=200')) return jsonResponse(history())
      if (url.endsWith(`/api/sessions/${baseSession.id}/messages`) && init?.method === 'POST') {
        return await new Promise<Response>((resolve) => {
          resolveStream = () => resolve(new Response('', { status: 200 }))
        })
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    const user = userEvent.setup()

    renderChat(`/chat/${baseSession.id}`, 10_000)

    await user.type(await screen.findByRole('textbox', { name: 'Message' }), 'Run long task')
    await user.click(screen.getByRole('button', { name: 'Send message' }))

    const stopButton = await screen.findByRole('button', { name: 'Stop' })
    expect(stopButton).toBeEnabled()
    expect(stopButton.closest('form')).not.toBeNull()
    await user.click(stopButton)
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith(`/api/sessions/${baseSession.id}/cancel`))).toBe(true)
    resolveStream?.()
  })

  it('shows only the sender username on personal web messages without UUID or Owner badge', async () => {
    await i18n.changeLanguage('en')
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    })
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        return jsonResponse(history({
          messages: [{
            id: 'human-web-1',
            session_id: baseSession.id,
            role: 'user',
            message_kind: 'human',
            content: [{ type: 'text', text: 'Create my report' }],
            delivery_refs: [],
            sender: {
              id: '6234a522-4877-47f9-96ac-5423bce25558',
              display_name: 'Yucheng',
              openoctopus_username: 'Yucheng',
              classification: 'owner',
            },
            created_at: '2026-08-26T10:00:01Z',
          }],
          last_message_id: 'human-web-1',
        }))
      }
      throw new Error(`Unexpected request: ${url}`)
    }))

    render(
      <QueryClientProvider client={queryClient}>
        <AuthenticatedUserContext.Provider value={{
          id: '6234a522-4877-47f9-96ac-5423bce25558',
          email: 'yucheng@example.com',
          name: 'Yucheng',
          timezone: 'UTC',
          is_admin: false, email_verified: true,
          created_at: '2026-08-26T00:00:00Z',
        }}
        >
          <MemoryRouter initialEntries={[`/chat/${baseSession.id}`]}>
            <Routes>
              <Route path="/chat/:sessionId" element={<ChatPage pollIntervalMs={10_000} />} />
            </Routes>
          </MemoryRouter>
        </AuthenticatedUserContext.Provider>
      </QueryClientProvider>,
    )

    expect(await screen.findByText('Yucheng')).toBeInTheDocument()
    expect(screen.queryByText('6234a522-4877-47f9-96ac-5423bce25558')).not.toBeInTheDocument()
    expect(screen.queryByText('Owner')).not.toBeInTheDocument()
  })

  it('prefers openoctopus_username in group chats and falls back cleanly without duplicating platform id', async () => {
    await i18n.changeLanguage('en')
    const groupSession = {
      ...baseSession,
      scope: 'channel' as const,
      user_id: null,
      channel: 'discord',
      session_key: 'discord:bot-1:room-1',
      chat_id: 'room-1',
      title: '#backend',
    }
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([groupSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        return jsonResponse(history({
          messages: [
            {
              id: 'human-linked',
              session_id: groupSession.id,
              role: 'user',
              message_kind: 'human',
              content: [{ type: 'text', text: 'Hi from linked user' }],
              delivery_refs: [],
              sender: {
                id: 'discord-u-1',
                display_name: 'Alice (Discord)',
                openoctopus_username: 'AliceOO',
                classification: 'owner',
              },
              created_at: '2026-08-26T10:00:01Z',
            },
            {
              id: 'human-id-only',
              session_id: groupSession.id,
              role: 'user',
              message_kind: 'human',
              content: [{ type: 'text', text: 'Hi from id fallback' }],
              delivery_refs: [],
              sender: {
                id: 'discord-raw-9',
                display_name: null,
                classification: 'allowed_non_owner',
              },
              created_at: '2026-08-26T10:00:02Z',
            },
          ],
          last_message_id: 'human-id-only',
        }))
      }
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderChat(`/chat/${groupSession.id}`, 10_000)

    expect(await screen.findByText('AliceOO')).toBeInTheDocument()
    expect(screen.getByText('(Alice (Discord))')).toBeInTheDocument()
    expect(screen.getAllByText('discord-raw-9')).toHaveLength(1)
  })

  it('opens an in-chat Tasks drawer for delegates and supports direct child route fallback with Back to parent chat', async () => {
    await i18n.changeLanguage('en')
    const childId = '33333333-3333-4333-8333-333333333333'
    const childSession = {
      ...baseSession,
      id: childId,
      parent_session_id: baseSession.id,
      session_key: `agent:${childId}`,
      title: 'Delegate: Create 7 skills',
    }
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([baseSession])
      if (url === '/api/devices') return jsonResponse([])
      if (url === `/api/sessions/${baseSession.id}/messages?limit=200`) {
        return jsonResponse(history({ delegate_count: 1, active_delegate_count: 0 }))
      }
      if (url === `/api/sessions/${baseSession.id}/delegates`) {
        return jsonResponse([
          {
            session_id: childId,
            parent_session_id: baseSession.id,
            title: 'Delegate: Create 7 skills',
            status: 'completed',
            background: true,
            created_at: '2026-08-26T10:00:05Z',
            last_inbound_at: '2026-08-26T10:00:06Z',
          },
        ])
      }
      if (url === `/api/sessions/${childId}`) return jsonResponse(childSession)
      if (url === `/api/sessions/${childId}/messages?limit=200`) {
        return jsonResponse(history({
          messages: [{
            id: 'child-msg-1',
            session_id: childId,
            role: 'assistant',
            message_kind: 'assistant',
            content: [{ type: 'text', text: 'Created all 7 skill files.' }],
            delivery_refs: [],
            created_at: '2026-08-26T10:00:06Z',
          }],
          last_message_id: 'child-msg-1',
        }))
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    const user = userEvent.setup()

    renderChat(`/chat/${baseSession.id}`, 10_000)

    const tasksButton = await screen.findByRole('button', { name: /Tasks\s*1/ })
    await user.click(tasksButton)

    const dialog = await screen.findByRole('dialog', { name: 'Delegated subagent tasks' })
    const taskItem = await within(dialog).findByRole('button', { name: /Create 7 skills/ })
    expect(within(taskItem).getByText('Completed')).toBeInTheDocument()
    expect(within(taskItem).getByText('Background')).toBeInTheDocument()

    await user.click(taskItem)
    expect(await within(dialog).findByText('Created all 7 skill files.')).toBeInTheDocument()

    await user.click(within(dialog).getByRole('link', { name: 'Open full view' }))
    expect(await screen.findByRole('link', { name: 'Back to parent chat' })).toHaveAttribute(
      'href',
      `/chat/${baseSession.id}`,
    )
    expect(screen.getByText('This delegate runs independently. Continue the task in its parent conversation.')).toBeInTheDocument()
  })

  it('defaults Reasoning effort to Default (omitting effort) and sends effort=off only when selected', async () => {
    await i18n.changeLanguage('en')
    const postedBodies: unknown[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([])
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes('/messages?limit=200')) return jsonResponse(history())
      if (url.endsWith('/messages') && init?.method === 'POST') {
        postedBodies.push(JSON.parse(String(init.body)))
        return new Response([
          '{"type":"message_accepted","message_id":"message-1","disposition":"started","created_session":true}',
          '{"type":"turn_finished","turn_id":"turn-1","status":"completed"}',
          '',
        ].join('\n'), { headers: { 'Content-Type': 'application/x-ndjson' } })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    const user = userEvent.setup()

    renderChat('/chat', 10_000, () => '11111111-1111-4111-8111-111111111111')

    const effortSelect = await screen.findByRole('combobox', { name: 'Reasoning effort' })
    expect(effortSelect).toHaveValue('')

    const textbox = screen.getByRole('textbox', { name: 'Message' })
    await user.type(textbox, 'Default effort test')
    await user.click(screen.getByRole('button', { name: 'Send message' }))

    await waitFor(() => expect(postedBodies).toHaveLength(1))
    expect(postedBodies[0]).toEqual({
      content: [{ type: 'text', text: 'Default effort test' }],
      attachments: [],
    })

    await user.selectOptions(screen.getByRole('combobox', { name: 'Reasoning effort' }), 'off')
    await user.type(screen.getByRole('textbox', { name: 'Message' }), 'Explicit off test')
    await user.click(screen.getByRole('button', { name: 'Send message' }))

    await waitFor(() => expect(postedBodies).toHaveLength(2))
    expect(postedBodies[1]).toEqual({
      effort: 'off',
      content: [{ type: 'text', text: 'Explicit off test' }],
      attachments: [],
    })
  })

  it('opens @capability autocomplete on @mention and inserts the chosen handle', async () => {
    await i18n.changeLanguage('en')
    let capabilitiesRequests = 0
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([])
      if (url === '/api/devices') return jsonResponse([])
      if (url === '/api/capabilities') {
        capabilitiesRequests += 1
        return jsonResponse([
          {
            kind: 'mcp',
            handle: 'composio',
            title: 'composio',
            description: 'MCP (personal_server): https://connect.composio.dev/mcp',
            source: 'personal_server',
            tool_count: 14,
          },
          {
            kind: 'skill',
            handle: 'deep_research',
            title: 'deep_research',
            description: 'Built-in research guide',
            source: 'builtin',
          },
        ])
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    const user = userEvent.setup()

    renderChat('/chat', 10_000, () => '11111111-1111-4111-8111-111111111111')

    const textbox = await screen.findByRole('textbox', { name: 'Message' })
    await user.type(textbox, 'check mail via @comp')
    const listbox = await screen.findByRole('listbox', { name: 'Mention @capability' })
    expect(capabilitiesRequests).toBeGreaterThanOrEqual(1)
    expect(within(listbox).getByText('@composio')).toBeInTheDocument()
    expect(within(listbox).getByText('14 tools')).toBeInTheDocument()
    expect(within(listbox).queryByText('@deep_research')).not.toBeInTheDocument()

    await user.keyboard('{Enter}')
    expect(textbox).toHaveValue('check mail via @composio ')
    expect(screen.queryByRole('listbox', { name: 'Mention @capability' })).not.toBeInTheDocument()
  })

  it('labels capability kinds in the @mention menu', async () => {
    await i18n.changeLanguage('en')
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([])
      if (url === '/api/devices') return jsonResponse([])
      if (url === '/api/capabilities') {
        return jsonResponse([
          {
            kind: 'plugin',
            handle: 'exa',
            title: 'Exa AI Search',
            description: 'Neural web research via the Exa API (@exa).',
            source: 'plugin',
          },
          {
            kind: 'browser',
            handle: 'browser',
            title: 'Cloud Browser',
            description: 'Cloud Chromium browser (@browser).',
            source: 'server',
            tool_count: 18,
          },
          {
            kind: 'skill_group',
            handle: 'cloudflare',
            title: 'cloudflare',
            description: '48 skills: workers, d1, r2',
            source: 'skill_group',
          },
        ])
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    const user = userEvent.setup()

    renderChat('/chat', 10_000, () => '11111111-1111-4111-8111-111111111111')

    const textbox = await screen.findByRole('textbox', { name: 'Message' })
    await user.type(textbox, '@')
    const listbox = await screen.findByRole('listbox', { name: 'Mention @capability' })
    expect(within(listbox).getByText('@exa')).toBeInTheDocument()
    expect(within(listbox).getByText('Plugin')).toBeInTheDocument()
    expect(within(listbox).getByText('@browser')).toBeInTheDocument()
    expect(within(listbox).getByText('Browser')).toBeInTheDocument()
    expect(within(listbox).getByText('@cloudflare')).toBeInTheDocument()
    expect(within(listbox).getByText('Group')).toBeInTheDocument()
  })

  it('patches the session permission mode from the composer dropdown', async () => {
    await i18n.changeLanguage('en')
    const patches: Array<Record<string, unknown>> = []
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') {
        return jsonResponse([{ ...baseSession, permission_mode: 'request_review' }])
      }
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes(`/api/sessions/${baseSession.id}/messages?`)) {
        return jsonResponse(history())
      }
      if (url.includes(`/api/sessions/${baseSession.id}/interactions/pending`)) {
        return jsonResponse([])
      }
      if (url === `/api/sessions/${baseSession.id}` && init?.method === 'PATCH') {
        patches.push(JSON.parse(String(init.body)))
        return jsonResponse({ ...baseSession, permission_mode: 'turbo' })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    const user = userEvent.setup()

    renderChat(`/chat/${baseSession.id}`, 60_000)
    const dropdown = await screen.findByTestId('permission-mode-select')
    expect(dropdown).toHaveValue('request_review')
    await user.selectOptions(dropdown, 'turbo')

    await waitFor(() => expect(patches).toHaveLength(1))
    expect(patches[0]).toEqual({ permission_mode: 'turbo' })
  })

  it('renders approval cards from stream events and responds to them', async () => {
    await i18n.changeLanguage('en')
    let streamController: ReadableStreamDefaultController<Uint8Array> | undefined
    const respondBodies: Array<Record<string, unknown>> = []
    const encoder = new TextEncoder()
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') {
        return jsonResponse([{ ...baseSession, permission_mode: 'request_review' }])
      }
      if (url === '/api/devices') return jsonResponse([])
      if (url.includes(`/api/sessions/${baseSession.id}/messages?`)) {
        return jsonResponse(history())
      }
      if (url.includes(`/api/sessions/${baseSession.id}/interactions/pending`)) {
        return jsonResponse([])
      }
      if (url.endsWith('/interactions/interaction-1/respond') && init?.method === 'POST') {
        respondBodies.push(JSON.parse(String(init.body)))
        return jsonResponse({
          id: 'interaction-1',
          session_id: baseSession.id,
          turn_id: 'turn-1',
          kind: 'tool_approval',
          status: 'resolved',
          payload: {},
          response: { decision: 'approve' },
          expires_at: new Date().toISOString(),
          created_at: new Date().toISOString(),
          resolved_at: new Date().toISOString(),
        })
      }
      if (url === `/api/sessions/${baseSession.id}/messages` && init?.method === 'POST') {
        return new Response(new ReadableStream<Uint8Array>({
          start(controller) { streamController = controller },
        }), { headers: { 'Content-Type': 'application/x-ndjson' } })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
    const user = userEvent.setup()

    renderChat(`/chat/${baseSession.id}`, 60_000)
    await user.type(await screen.findByRole('textbox', { name: 'Message' }), 'run something')
    await user.click(screen.getByRole('button', { name: 'Send message' }))
    await waitFor(() => expect(streamController).toBeDefined())

    await act(async () => {
      streamController?.enqueue(encoder.encode([
        '{"type":"message_accepted","message_id":"message-user","disposition":"started","created_session":false}',
        '{"type":"turn_started","turn_id":"turn-1","message_ids":["message-user"]}',
        '',
      ].join('\n')))
    })
    await act(async () => {
      streamController?.enqueue(encoder.encode([
        JSON.stringify({
          type: 'interaction_requested',
          turn_id: 'turn-1',
          interaction_id: 'interaction-1',
          kind: 'tool_approval',
          payload: {
            tool_use_id: 'tool-1',
            tool_name: 'exec',
            device: 'laptop',
            command: 'git status',
            cwd: '/home/user/repo',
            prefix: { kind: 'safe', prefix: 'git status', tokens: ['git', 'status'] },
          },
          expires_at: new Date(Date.now() + 1_800_000).toISOString(),
        }),
        '',
      ].join('\n')))
    })

    expect(await screen.findByTestId('tool-approval-card')).toBeInTheDocument()
    expect(screen.getByText('git status')).toBeInTheDocument()
    expect(screen.getByText('laptop')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Allow git status* for this session' })).toBeInTheDocument()

    await user.click(screen.getByTestId('approval-approve-once'))
    await waitFor(() => expect(respondBodies).toHaveLength(1))
    expect(respondBodies[0]).toEqual({ decision: 'approve' })
    await waitFor(() => expect(screen.queryByTestId('tool-approval-card')).not.toBeInTheDocument())
    await act(async () => streamController?.close())
  })

  it('offers three one-click starter cards on the empty chat page', async () => {
    await i18n.changeLanguage('en')
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([])
      if (url === '/api/devices') return jsonResponse([])
      throw new Error(`Unexpected request: ${url}`)
    }))
    const user = userEvent.setup()

    renderChat('/chat', 5, () => '11111111-1111-4111-8111-111111111111')

    await user.click(await screen.findByTestId('starter-browser'))
    const composer = screen.getByRole('textbox', { name: 'Message' })
    expect(composer).toHaveValue('@browser open a webpage and summarize its key points')
  })

  // --- Bug 1: the unread dot must always clear on an actively viewed session ---

  // Simulates the bottom marker staying visible: the reader is pinned to the
  // latest message, exactly like a user watching the conversation bottom.
  function stubAlwaysVisibleMarker(): void {
    vi.stubGlobal('IntersectionObserver', class {
      constructor(callback: IntersectionObserverCallback) {
        callback([{ isIntersecting: true } as IntersectionObserverEntry], this as unknown as IntersectionObserver)
      }
      observe(): void {}
      disconnect(): void {}
    })
  }

  it('clears a channel unread dot by catching up with the server and re-marking', async () => {
    await i18n.changeLanguage('en')
    const channelSession = {
      ...baseSession,
      scope: 'channel',
      user_id: null,
      session_key: 'discord:bot-1:channel-general',
      channel: 'discord',
      chat_id: 'channel-general',
      title: '#general',
      can_manage: false,
      unread: true,
    }
    stubAlwaysVisibleMarker()
    let unread = true
    let patchCount = 0
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([{ ...channelSession, unread }])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        return jsonResponse(history({
          messages: [{
            id: 'message-1', session_id: channelSession.id, role: 'user', message_kind: 'human',
            content: [{ type: 'text', text: 'hello from discord' }], delivery_refs: [],
            created_at: '2026-08-26T10:00:01Z',
          }],
          last_message_id: 'message-1',
        }))
      }
      if (url.includes('/messages?after=message-1')) {
        return jsonResponse(history({
          messages: [{
            id: 'message-2', session_id: channelSession.id, role: 'user', message_kind: 'human',
            content: [{ type: 'text', text: 'second discord message' }], delivery_refs: [],
            created_at: '2026-08-26T10:00:02Z',
          }],
          last_message_id: 'message-2',
        }))
      }
      if (url === `/api/sessions/${channelSession.id}` && init?.method === 'PATCH') {
        patchCount += 1
        const body = JSON.parse(String(init.body)) as { read_through_message_id: string }
        // The server only clears unread once the newest message is covered.
        if (body.read_through_message_id === 'message-2') unread = false
        return jsonResponse({ ...channelSession, unread })
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)

    renderChat(`/chat/${channelSession.id}`, 10_000)

    await waitFor(() => expect(patchCount).toBe(1), { timeout: 3_000 })
    // The first marker only covered message-1 while the server still reports
    // unread: the page must pull the newest message and advance the cursor
    // instead of leaving the dot stuck.
    await waitFor(() => expect(patchCount).toBe(2), { timeout: 6_000 })
    expect(fetchMock).toHaveBeenCalledWith(
      `/api/sessions/${channelSession.id}`,
      expect.objectContaining({
        method: 'PATCH',
        body: JSON.stringify({ read_through_message_id: 'message-2' }),
      }),
    )
    expect(await screen.findByText('second discord message')).toBeInTheDocument()
  })

  it('retries a failed read-marker PATCH with backoff instead of sticking', async () => {
    await i18n.changeLanguage('en')
    stubAlwaysVisibleMarker()
    let unread = true
    let patchAttempts = 0
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([{ ...baseSession, unread }])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        return jsonResponse(history({
          messages: [{
            id: 'message-1', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
            content: [{ type: 'text', text: 'latest answer' }], delivery_refs: [],
            created_at: '2026-08-26T10:00:01Z',
          }],
          last_message_id: 'message-1',
        }))
      }
      if (url === `/api/sessions/${baseSession.id}` && init?.method === 'PATCH') {
        patchAttempts += 1
        if (patchAttempts === 1) return jsonResponse({ code: 'request_failed', message: 'boom' }, 500)
        unread = false
        return jsonResponse({ ...baseSession, unread })
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)

    renderChat(`/chat/${baseSession.id}`, 10_000)

    await waitFor(() => expect(patchAttempts).toBe(1), { timeout: 3_000 })
    // The failed PATCH must be retried on backoff without any further action.
    await waitFor(() => expect(patchAttempts).toBe(2), { timeout: 5_000 })
    expect(patchAttempts).toBe(2)
  })

  it('sends a single read marker while a PATCH is still in flight', async () => {
    await i18n.changeLanguage('en')
    stubAlwaysVisibleMarker()
    const gate = deferred<Response>()
    let patchAttempts = 0
    let historyCalls = 0
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([{ ...baseSession, unread: true }])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        historyCalls += 1
        return jsonResponse(history({
          messages: [{
            id: 'message-1', session_id: baseSession.id, role: 'assistant', message_kind: 'assistant',
            content: [{ type: 'text', text: 'latest answer' }], delivery_refs: [],
            created_at: '2026-08-26T10:00:01Z',
          }],
          last_message_id: 'message-1',
        }))
      }
      if (url === `/api/sessions/${baseSession.id}` && init?.method === 'PATCH') {
        patchAttempts += 1
        return gate.promise
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)

    renderChat(`/chat/${baseSession.id}`, 10_000)
    await waitFor(() => expect(patchAttempts).toBe(1), { timeout: 3_000 })

    // A manual refresh re-runs the read effect while the first marker PATCH is
    // still pending; the in-flight guard must deduplicate it.
    await userEvent.click(screen.getByRole('button', { name: 'Refresh' }))
    await waitFor(() => expect(historyCalls).toBeGreaterThan(1))
    expect(patchAttempts).toBe(1)

    gate.resolve(jsonResponse({ ...baseSession, unread: false }))
  })

  it('clears the unread dot immediately for a short conversation without scrolling', async () => {
    await i18n.changeLanguage('en')
    stubAlwaysVisibleMarker()
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([{ ...baseSession, unread: true }])
      if (url === '/api/devices') return jsonResponse([])
      if (url.endsWith('/messages?limit=200')) {
        return jsonResponse(history({
          messages: [{
            id: 'message-1', session_id: baseSession.id, role: 'user', message_kind: 'human',
            content: [{ type: 'text', text: 'the only message' }], delivery_refs: [],
            created_at: '2026-08-26T10:00:01Z',
          }],
          last_message_id: 'message-1',
        }))
      }
      if (url === `/api/sessions/${baseSession.id}` && init?.method === 'PATCH') {
        return jsonResponse({ ...baseSession, unread: false })
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)

    renderChat(`/chat/${baseSession.id}`, 10_000)

    // No scrollHeight stub and no scroll manipulation: a conversation shorter
    // than the viewport shows its bottom marker immediately, and opening the
    // session must clear the dot without any extra action.
    expect(await screen.findByText('the only message')).toBeInTheDocument()
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(
      `/api/sessions/${baseSession.id}`,
      expect.objectContaining({
        method: 'PATCH',
        body: JSON.stringify({ read_through_message_id: 'message-1' }),
      }),
    ), { timeout: 3_000 })
  })

  // --- Bug 2: manual scrolling must never be fought by auto-follow ---

  it('does not yank a scrolled-up reader back to the bottom while following a send', async () => {
    await i18n.changeLanguage('en')
    const sessionId = '33333333-3333-4333-8333-333333333333'
    const streamBody = [
      JSON.stringify({ type: 'message_accepted', message_id: 'message-1', disposition: 'started', created_session: false }),
      JSON.stringify({ type: 'turn_started', turn_id: 'turn-1', message_ids: ['message-1'] }),
      '',
    ].join('\n')
    let historyCalls = 0
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([])
      if (url === '/api/devices') return jsonResponse([])
      if (url === `/api/sessions/${sessionId}/messages` && init?.method === 'POST') {
        return new Response(streamBody, { status: 200, headers: { 'Content-Type': 'application/x-ndjson' } })
      }
      if (url.includes(`/api/sessions/${sessionId}/messages`)) {
        historyCalls += 1
        return jsonResponse(history({
          messages: [
            {
              id: 'message-1', session_id: sessionId, role: 'user', message_kind: 'human',
              content: [{ type: 'text', text: 'hello' }], delivery_refs: [],
              created_at: '2026-08-26T10:00:01Z',
            },
            ...(historyCalls > 1 ? [{
              id: 'message-2', session_id: sessionId, role: 'assistant', message_kind: 'assistant',
              content: [{ type: 'text', text: 'working answer' }], delivery_refs: [],
              created_at: '2026-08-26T10:00:02Z',
            }] : []),
          ],
          status: 'running', active_turn_id: 'turn-1',
          last_message_id: historyCalls > 1 ? 'message-2' : 'message-1',
        }))
      }
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderChat('/chat', 5, () => sessionId)
    const scroll = document.querySelector<HTMLElement>('.chat-scroll')
    expect(scroll).not.toBeNull()
    Object.defineProperty(scroll, 'scrollHeight', { configurable: true, value: 640 })

    const user = userEvent.setup()
    await user.type(await screen.findByRole('textbox', { name: 'Message' }), 'hello')
    await user.click(screen.getByRole('button', { name: 'Send message' }))

    // The send is followed to the bottom.
    await waitFor(() => expect(scroll?.scrollTop).toBe(640))

    // The reader scrolls up to review earlier messages.
    if (scroll) {
      scroll.scrollTop = 120
      scroll.dispatchEvent(new Event('scroll'))
    }
    // The turn keeps running and new content arrives (the viewport grows),
    // but the reader must not be pulled back to the bottom.
    Object.defineProperty(scroll, 'scrollHeight', { configurable: true, value: 800 })
    await waitFor(() => expect(historyCalls).toBeGreaterThan(1))
    await waitFor(() => expect(historyCalls).toBeGreaterThan(2))
    expect(scroll?.scrollTop).toBe(120)
  })

  it('resumes bottom-following after the reader returns to the bottom', async () => {
    await i18n.changeLanguage('en')
    const sessionId = '44444444-4444-4444-8444-444444444444'
    const streamBody = [
      JSON.stringify({ type: 'message_accepted', message_id: 'message-1', disposition: 'started', created_session: false }),
      JSON.stringify({ type: 'turn_started', turn_id: 'turn-1', message_ids: ['message-1'] }),
      '',
    ].join('\n')
    let historyCalls = 0
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url === '/api/sessions?limit=200') return jsonResponse([])
      if (url === '/api/devices') return jsonResponse([])
      if (url === `/api/sessions/${sessionId}/messages` && init?.method === 'POST') {
        return new Response(streamBody, { status: 200, headers: { 'Content-Type': 'application/x-ndjson' } })
      }
      if (url.includes(`/api/sessions/${sessionId}/messages`)) {
        historyCalls += 1
        return jsonResponse(history({
          messages: [
            {
              id: 'message-1', session_id: sessionId, role: 'user', message_kind: 'human',
              content: [{ type: 'text', text: 'hello' }], delivery_refs: [],
              created_at: '2026-08-26T10:00:01Z',
            },
            ...(historyCalls > 1 ? [{
              id: 'message-2', session_id: sessionId, role: 'assistant', message_kind: 'assistant',
              content: [{ type: 'text', text: 'working answer' }], delivery_refs: [],
              created_at: '2026-08-26T10:00:02Z',
            }] : []),
          ],
          status: 'running', active_turn_id: 'turn-1',
          last_message_id: historyCalls > 1 ? 'message-2' : 'message-1',
        }))
      }
      throw new Error(`Unexpected request: ${url}`)
    }))

    renderChat('/chat', 5, () => sessionId)
    const scroll = document.querySelector<HTMLElement>('.chat-scroll')
    expect(scroll).not.toBeNull()
    Object.defineProperty(scroll, 'scrollHeight', { configurable: true, value: 640 })

    const user = userEvent.setup()
    await user.type(await screen.findByRole('textbox', { name: 'Message' }), 'hello')
    await user.click(screen.getByRole('button', { name: 'Send message' }))
    await waitFor(() => expect(scroll?.scrollTop).toBe(640))

    // Scrolled away: following pauses and stays paused while content grows.
    if (scroll) {
      scroll.scrollTop = 120
      scroll.dispatchEvent(new Event('scroll'))
    }
    Object.defineProperty(scroll, 'scrollHeight', { configurable: true, value: 800 })
    await waitFor(() => expect(historyCalls).toBeGreaterThan(1))
    expect(scroll?.scrollTop).toBe(120)

    // The reader returns to the bottom: following resumes on new content.
    if (scroll) {
      scroll.scrollTop = 800
      scroll.dispatchEvent(new Event('scroll'))
    }
    Object.defineProperty(scroll, 'scrollHeight', { configurable: true, value: 960 })
    await waitFor(() => expect(scroll?.scrollTop).toBe(960), { timeout: 3_000 })
  })
})
