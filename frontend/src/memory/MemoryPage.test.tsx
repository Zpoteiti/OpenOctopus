import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import i18n from '../i18n'
import { MemoryPage } from './MemoryPage'

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
  status, headers: { 'Content-Type': 'application/json' },
})

beforeEach(async () => { await i18n.changeLanguage('en') })
afterEach(() => { vi.unstubAllGlobals() })

describe('MemoryPage persona entry', () => {
  it('edits and saves the SOUL.md persona from the top bar', async () => {
    let soul = '# OvO\n\nBe helpful.'
    const writes: { body: string; ifMatch: string | null }[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      if (input === '/api/memory') return json({ paths: ['MEMORY.md'], next_offset: null })
      if (input === '/api/memory/MEMORY.md') return json({ path: 'MEMORY.md', content: '', version: null })
      if (input === '/api/workspace/files/SOUL.md?openoctopus_device=server') {
        if (init?.method === 'PUT') {
          writes.push({ body: String(init.body), ifMatch: String(new Headers(init.headers).get('If-Match')) })
          soul = String(init.body)
          return new Response(JSON.stringify({ path: 'SOUL.md', size: soul.length, etag: '"soul-2"', created: false }), {
            status: 200, headers: { 'Content-Type': 'application/json', ETag: '"soul-2"' },
          })
        }
        return new Response(soul, { status: 200, headers: { ETag: '"soul-1"', 'Content-Length': String(soul.length) } })
      }
      throw new Error(`Unexpected fetch: ${init?.method ?? 'GET'} ${input}`)
    }))

    const actor = userEvent.setup()
    render(<MemoryPage />)
    await actor.click(await screen.findByRole('button', { name: 'Agent Persona (SOUL)' }))

    const personaCard = (await screen.findByRole('heading', { name: 'Agent Persona (SOUL)' }))
      .closest('section') as HTMLElement
    const personaEditor = await screen.findByRole('textbox', { name: 'Agent Persona (SOUL)' })
    await waitFor(() => expect(personaEditor).toHaveValue('# OvO\n\nBe helpful.'))

    await actor.clear(personaEditor)
    await actor.type(personaEditor, '# OvO\n\nBe concise and kind.')
    await actor.click(within(personaCard).getByRole('button', { name: 'Save' }))

    expect(await screen.findByText('Persona saved.')).toBeInTheDocument()
    await waitFor(() => expect(writes).toHaveLength(1))
    expect(writes[0]).toEqual({ body: '# OvO\n\nBe concise and kind.', ifMatch: '"soul-1"' })
  })

  it('starts a fresh persona when SOUL.md does not exist yet', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      if (input === '/api/memory') return json({ paths: ['MEMORY.md'], next_offset: null })
      if (input === '/api/memory/MEMORY.md') return json({ path: 'MEMORY.md', content: '', version: null })
      if (input === '/api/workspace/files/SOUL.md?openoctopus_device=server') {
        if (init?.method === 'PUT') {
          return new Response(JSON.stringify({ path: 'SOUL.md', size: String(init.body).length, etag: '"soul-new"', created: true }), {
            status: 200, headers: { 'Content-Type': 'application/json', ETag: '"soul-new"' },
          })
        }
        return json({ code: 'workspace_not_found', message: 'missing' }, 404)
      }
      throw new Error(`Unexpected fetch: ${init?.method ?? 'GET'} ${input}`)
    }))

    const actor = userEvent.setup()
    render(<MemoryPage />)
    await actor.click(await screen.findByRole('button', { name: 'Agent Persona (SOUL)' }))

    const personaCard = (await screen.findByRole('heading', { name: 'Agent Persona (SOUL)' }))
      .closest('section') as HTMLElement
    const personaEditor = await screen.findByRole('textbox', { name: 'Agent Persona (SOUL)' })
    await waitFor(() => expect(personaEditor).toHaveValue(''))
    await actor.type(personaEditor, '# New persona')
    await actor.click(within(personaCard).getByRole('button', { name: 'Save' }))
    expect(await screen.findByText('Persona saved.')).toBeInTheDocument()
  })
})

it('keeps an unsaved draft when the agent updated the same note', async () => {
  let current = { path: 'MEMORY.md', content: 'Original', version: 'v1' }
  const writes: unknown[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    if (input === '/api/memory') return json({ paths: ['MEMORY.md'], next_offset: null })
    if (init?.method === 'PUT') {
      writes.push(JSON.parse(String(init.body)))
      current = { ...current, content: 'Agent update', version: 'v2' }
      return json({ code: 'workspace_file_changed', message: 'changed' }, 409)
    }
    return json(current)
  }))
  render(<MemoryPage />)
  const actor = userEvent.setup()
  const editor = await screen.findByRole('textbox', { name: 'Note content' })
  await actor.clear(editor)
  await actor.type(editor, 'My draft')
  await actor.click(screen.getByRole('button', { name: 'Save' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('Your draft is kept here')
  expect(editor).toHaveValue('My draft')
  expect(writes).toEqual([{ content: 'My draft', expected_version: 'v1' }])
  await act(async () => { await i18n.changeLanguage('zh-CN') })
  expect(editor).toHaveValue('My draft')
  await act(async () => { await i18n.changeLanguage('en') })
  await actor.click(screen.getByRole('button', { name: 'Reload saved version' }))
  await waitFor(() => expect(editor).toHaveValue('Agent update'))
})
