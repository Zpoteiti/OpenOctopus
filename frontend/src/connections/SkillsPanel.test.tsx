import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { AuthenticatedUserContext } from '../auth/context'
import i18n from '../i18n'
import { SkillsPanel } from './SkillsPanel'

const user = { id: 'A', email: 'a@test.com', name: 'A', is_admin: false, email_verified: true, timezone: 'UTC', created_at: '' }

interface SkillFixture {
  name: string
  description: string
  group: string
  always_on: boolean
  origin: 'builtin' | 'personal' | 'shared'
  path: string
  workspace_ref: string | null
  editable: boolean
}

const builtinSkill: SkillFixture = {
  name: 'create-skill',
  description: 'Guide for creating a personal skill.',
  group: 'general',
  always_on: false,
  origin: 'builtin',
  path: '/builtin/skills/create-skill/SKILL.md',
  workspace_ref: null,
  editable: false,
}

const personalSkill: SkillFixture = {
  name: 'weekly-summary',
  description: 'Summarize weekly project status.',
  group: 'reporting',
  always_on: false,
  origin: 'personal',
  path: 'skills/weekly-summary/SKILL.md',
  workspace_ref: null,
  editable: true,
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status, headers: { 'Content-Type': 'application/json' },
  })
}

function skillDetail(skill: SkillFixture, content: string) {
  return { ...skill, content, etag: '"etag-1"' }
}

function setup(initialSkills: SkillFixture[] = [builtinSkill, personalSkill]) {
  let skills = [...initialSkills]
  const requests: { url: string; method?: string; body?: unknown }[] = []
  const fetcher = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
    const url = String(input)
    if (init?.method) {
      requests.push({ url, method: init.method, body: init.body ? JSON.parse(String(init.body)) : undefined })
    }
    if (url === '/api/workspaces?limit=200&offset=0') {
      return json({ items: [], limit: 200, offset: 0, next_offset: null, truncated: false })
    }
    if (url === '/api/skills' && !init?.method) return json({ items: skills })
    const detailMatch = /^\/api\/skills\/([^?]+)(?:\?.*)?$/.exec(url)
    if (detailMatch && !init?.method) {
      const name = decodeURIComponent(detailMatch[1] ?? '')
      const found = skills.find((item) => item.name === name)
      if (!found) return json({ code: 'workspace_not_found', message: 'Skill not found' }, 404)
      return json(skillDetail(found, `---\nname: ${found.name}\ndescription: ${found.description}\nalways_on: false\n---\n# ${found.name}\n\nBody text.`))
    }
    if (url.startsWith('/api/skills/') && init?.method === 'PUT') {
      const name = decodeURIComponent(url.slice('/api/skills/'.length).split('?')[0] ?? '')
      const body = JSON.parse(String(init.body))
      const updated: SkillFixture = {
        name,
        description: body.description,
        group: body.group ?? 'general',
        always_on: body.always_on ?? false,
        origin: body.workspace_ref ? 'shared' : 'personal',
        path: body.workspace_ref ? `/${body.workspace_ref}/skills/${name}/SKILL.md` : `skills/${name}/SKILL.md`,
        workspace_ref: body.workspace_ref ?? null,
        editable: true,
      }
      skills = [...skills.filter((item) => item.name !== name), updated]
      return json({ item: updated, etag: '"etag-2"' })
    }
    if (url.startsWith('/api/skills/') && init?.method === 'DELETE') {
      const name = decodeURIComponent(url.slice('/api/skills/'.length).split('?')[0] ?? '')
      skills = skills.filter((item) => item.name !== name)
      return new Response(null, { status: 204 })
    }
    throw new Error(`Unexpected fetch: ${init?.method ?? 'GET'} ${url}`)
  })
  vi.stubGlobal('fetch', fetcher)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  const tree = render(
    <QueryClientProvider client={client}>
      <AuthenticatedUserContext.Provider value={user}>
        <SkillsPanel />
      </AuthenticatedUserContext.Provider>
    </QueryClientProvider>,
  )
  return { ...tree, client, requests, fetcher, getSkills: () => skills }
}

beforeEach(async () => { await i18n.changeLanguage('en') })
afterEach(() => { vi.unstubAllGlobals() })

describe('Skills panel', () => {
  it('groups built-in, personal, and shared skills with read-only flags', async () => {
    setup([
      builtinSkill,
      personalSkill,
      {
        name: 'team-notes',
        description: 'Shared team notes.',
        group: 'general',
        always_on: false,
        origin: 'shared',
        path: '/市场协作@a4f7e2d1/skills/team-notes/SKILL.md',
        workspace_ref: '市场协作@a4f7e2d1',
        editable: true,
      },
    ])
    await screen.findByText('create-skill')
    expect(screen.getByText('Personal skills')).toBeInTheDocument()
    expect(screen.getByText(/Shared workspace skills · 市场协作@a4f7e2d1/)).toBeInTheDocument()
    expect(screen.getByText('Read-only')).toBeInTheDocument()
    // Built-in has no edit/delete actions; personal does.
    const builtinRow = screen.getByText('create-skill').closest('li')
    expect(within(builtinRow as HTMLElement).queryByRole('button', { name: /Edit/ })).not.toBeInTheDocument()
    const personalRow = screen.getByText('weekly-summary').closest('li')
    expect(within(personalRow as HTMLElement).getByRole('button', { name: /Edit/ })).toBeInTheDocument()
  })

  it('creates a personal skill from the form', async () => {
    const { requests } = setup([builtinSkill])
    const actor = userEvent.setup()
    await screen.findByText('create-skill')

    await actor.click(screen.getByRole('button', { name: 'New skill' }))
    await actor.type(screen.getByRole('textbox', { name: 'Name' }), 'daily-standup')
    await actor.type(screen.getByLabelText('Description'), 'Draft the daily standup note.')
    await actor.type(screen.getByLabelText('Group'), 'reporting')
    await actor.type(screen.getByLabelText('Instructions (Markdown)'), '# Standup\n\nList yesterday and today.')
    await actor.click(screen.getByRole('button', { name: 'Save' }))

    await waitFor(() => expect(requests.some((request) => request.method === 'PUT' && request.url === '/api/skills/daily-standup')).toBe(true))
    const put = requests.find((request) => request.method === 'PUT')
    expect(put?.body).toEqual({
      description: 'Draft the daily standup note.',
      body: '# Standup\n\nList yesterday and today.',
      always_on: false,
      group: 'reporting',
    })
    expect(await screen.findByText('Skill saved.')).toBeInTheDocument()
    expect(await screen.findByText('daily-standup')).toBeInTheDocument()
  })

  it('edits an existing personal skill and prefills its body', async () => {
    setup()
    const actor = userEvent.setup()
    await screen.findByText('weekly-summary')

    const row = screen.getByText('weekly-summary').closest('li') as HTMLElement
    await actor.click(within(row).getByRole('button', { name: /Edit/ }))
    const bodyField = await screen.findByLabelText('Instructions (Markdown)')
    await waitFor(() => expect(bodyField).toHaveValue('# weekly-summary\n\nBody text.'))
    expect(screen.getByLabelText('Description')).toHaveValue('Summarize weekly project status.')

    await actor.clear(bodyField)
    await actor.type(bodyField, '# Weekly summary\n\nUpdated body.')
    await actor.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(screen.findByText('Skill saved.')).resolves.toBeInTheDocument())
  })

  it('deletes a personal skill after confirmation', async () => {
    const { requests } = setup()
    const actor = userEvent.setup()
    await screen.findByText('weekly-summary')

    const row = screen.getByText('weekly-summary').closest('li') as HTMLElement
    await actor.click(within(row).getByRole('button', { name: /Delete/ }))
    await actor.click(await screen.findByRole('button', { name: 'Confirm delete weekly-summary' }))

    await waitFor(() => expect(requests.some((request) => request.method === 'DELETE' && request.url.startsWith('/api/skills/weekly-summary'))).toBe(true))
    expect(await screen.findByText('Skill deleted.')).toBeInTheDocument()
  })

  it('shows the raw SKILL.md when viewing a skill', async () => {
    setup()
    const actor = userEvent.setup()
    await screen.findByText('weekly-summary')

    const row = screen.getByText('weekly-summary').closest('li') as HTMLElement
    await actor.click(within(row).getByRole('button', { name: /View/ }))
    expect(await screen.findByText(/SKILL\.md · skills\/weekly-summary\/SKILL\.md/)).toBeInTheDocument()
    expect(await screen.findByText(/# weekly-summary/)).toBeInTheDocument()
  })
})