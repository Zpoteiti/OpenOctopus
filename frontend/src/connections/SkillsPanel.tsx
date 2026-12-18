import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  BookOpen,
  Eye,
  FileUp,
  Pencil,
  Plus,
  Sparkles,
  Trash2,
  Users,
} from 'lucide-react'
import { type FormEvent, useMemo, useState, type ReactNode } from 'react'
import { useTranslation } from 'react-i18next'

import { apiJson } from '../api/client'
import type { components } from '../api/openapi'
import { useAuthenticatedUser } from '../auth/context'
import { Card, ErrorNotice, StatusBadge } from '../components/Page'
import { listWorkspaces } from '../workspace/api'

type SkillItem = components['schemas']['SkillItem']
type SkillDetail = components['schemas']['SkillDetailResponse']
type SkillSaveRequest = components['schemas']['SkillSaveRequest']
type Workspace = components['schemas']['Workspace']

interface SkillFormState {
  /** null means "create a new skill"; otherwise the skill being edited. */
  editing: SkillItem | null
  name: string
  description: string
  group: string
  alwaysOn: boolean
  body: string
  workspaceRef: string
}

function emptyForm(): SkillFormState {
  return {
    editing: null,
    name: '',
    description: '',
    group: '',
    alwaysOn: false,
    body: '',
    workspaceRef: '',
  }
}

function skillKey(skill: Pick<SkillItem, 'origin' | 'name' | 'workspace_ref'>): string {
  return `${skill.origin}:${skill.workspace_ref ?? ''}:${skill.name}`
}

function skillQuery(skill: Pick<SkillItem, 'origin' | 'name' | 'workspace_ref'>): string {
  const params = new URLSearchParams()
  if (skill.workspace_ref) params.set('workspace_ref', skill.workspace_ref)
  else params.set('origin', skill.origin)
  const query = params.toString()
  return query ? `?${query}` : ''
}

export function SkillsPanel(): ReactNode {
  const { t } = useTranslation()
  const user = useAuthenticatedUser()
  const client = useQueryClient()
  const [form, setForm] = useState<SkillFormState | null>(null)
  const [expanded, setExpanded] = useState<string | null>(null)
  const [confirmDelete, setConfirmDelete] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  const skills = useQuery({
    queryKey: ['skills', user.id],
    queryFn: ({ signal }) =>
      apiJson<{ items: SkillItem[] }>('/api/skills', { signal }),
  })
  const workspaces = useQuery({
    queryKey: ['workspaces', user.id],
    queryFn: () => listWorkspaces(),
  })

  const items = useMemo(() => skills.data?.items ?? [], [skills.data])
  const builtin = items.filter((item) => item.origin === 'builtin')
  const personal = items.filter((item) => item.origin === 'personal')
  const sharedGroups = useMemo(() => {
    const groups = new Map<string, SkillItem[]>()
    for (const item of items) {
      if (item.origin !== 'shared' || !item.workspace_ref) continue
      const existing = groups.get(item.workspace_ref)
      if (existing) existing.push(item)
      else groups.set(item.workspace_ref, [item])
    }
    return [...groups.entries()]
  }, [items])

  const sharedWorkspaces = (workspaces.data?.items ?? []).filter(
    (workspace) =>
      workspace.type === 'shared' &&
      workspace.ref &&
      (workspace.role === 'owner' || workspace.role === 'editor'),
  )

  const onChanged = (): void => {
    void client.invalidateQueries({ queryKey: ['skills', user.id] })
    void client.invalidateQueries({ queryKey: ['capabilities', user.id] })
  }

  const startCreate = (): void => {
    setConfirmDelete(null)
    setNotice(null)
    setForm(emptyForm())
  }

  const startEdit = async (skill: SkillItem): Promise<void> => {
    setConfirmDelete(null)
    setNotice(null)
    try {
      const detail = await apiJson<SkillDetail>(
        `/api/skills/${encodeURIComponent(skill.name)}${skillQuery(skill)}`,
      )
      setForm({
        editing: skill,
        name: detail.name,
        description: detail.description,
        group: detail.group === 'general' ? '' : detail.group,
        alwaysOn: detail.always_on,
        body: stripFrontmatter(detail.content),
        workspaceRef: detail.workspace_ref ?? '',
      })
    } catch {
      setForm({
        editing: skill,
        name: skill.name,
        description: skill.description,
        group: skill.group === 'general' ? '' : skill.group,
        alwaysOn: skill.always_on,
        body: '',
        workspaceRef: skill.workspace_ref ?? '',
      })
    }
  }

  const save = useMutation({
    mutationFn: async (state: SkillFormState) => {
      const payload: SkillSaveRequest = {
        description: state.description.trim(),
        body: state.body,
        always_on: state.alwaysOn,
        ...(state.group.trim() ? { group: state.group.trim() } : {}),
        ...(state.workspaceRef ? { workspace_ref: state.workspaceRef } : {}),
      }
      const name = state.editing ? state.editing.name : state.name.trim()
      return apiJson<{ item: SkillItem }>(`/api/skills/${encodeURIComponent(name)}`, {
        method: 'PUT',
        body: JSON.stringify(payload),
      })
    },
    onSuccess: () => {
      setForm(null)
      setNotice(t('skills.saved'))
      onChanged()
    },
  })

  const remove = useMutation({
    mutationFn: (skill: SkillItem) =>
      apiJson<void>(`/api/skills/${encodeURIComponent(skill.name)}${skillQuery(skill)}`, {
        method: 'DELETE',
      }),
    onSuccess: () => {
      setConfirmDelete(null)
      setNotice(t('skills.deleted'))
      onChanged()
    },
  })

  const loadError = skills.error ?? workspaces.error

  return (
    <section className="space-y-4" data-testid="skills-panel">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="m-0 max-w-[640px] text-[13px] leading-relaxed text-[var(--ink-secondary)]">
          {t('skills.description')}
        </p>
        <div className="flex items-center gap-2">
          <label className="secondary-button h-8 cursor-pointer px-3 text-[12.5px]">
            <FileUp className="h-3.5 w-3.5" aria-hidden="true" />
            <span>{t('skills.importMd')}</span>
            <input
              type="file"
              accept=".md,text/markdown"
              className="hidden"
              onChange={(event) => {
                const file = event.target.files?.[0]
                event.target.value = ''
                if (!file) return
                void file.text().then((content) => {
                  setForm({
                    ...emptyForm(),
                    name: file.name.replace(/\.md$/i, ''),
                    body: content,
                  })
                })
              }}
            />
          </label>
          <button type="button" className="primary-button h-8 px-3 text-[12.5px]" onClick={startCreate}>
            <Plus className="h-3.5 w-3.5" aria-hidden="true" />
            <span>{t('skills.newSkill')}</span>
          </button>
        </div>
      </div>

      <ErrorNotice error={loadError ?? save.error ?? remove.error} />
      {notice ? <p className="form-notice" role="status">{notice}</p> : null}

      {form ? (
        <Card title={form.editing ? t('skills.editTitle', { name: form.editing.name }) : t('skills.newSkill')}>
          <SkillForm
            key={form.editing ? skillKey(form.editing) : 'new'}
            state={form}
            onChange={setForm}
            sharedWorkspaces={sharedWorkspaces}
            pending={save.isPending}
            onCancel={() => { setForm(null); save.reset() }}
            onSave={(state) => save.mutate(state)}
          />
        </Card>
      ) : null}

      {skills.isPending ? (
        <p className="page-status">{t('common.loading')}</p>
      ) : null}

      <SkillGroupSection
        title={t('skills.builtin')}
        hint={t('skills.builtinHint')}
        icon={<Sparkles className="h-4 w-4 text-[var(--brand-ink)]" aria-hidden="true" />}
        skills={builtin}
        expanded={expanded}
        confirmDelete={confirmDelete}
        onToggle={(key) => setExpanded((current) => (current === key ? null : key))}
        onEdit={(skill) => void startEdit(skill)}
        onDelete={(skill) => setConfirmDelete(skillKey(skill))}
        onConfirmDelete={(skill) => remove.mutate(skill)}
        removing={remove.isPending}
      />

      <SkillGroupSection
        title={t('skills.personal')}
        icon={<BookOpen className="h-4 w-4 text-[var(--brand-ink)]" aria-hidden="true" />}
        skills={personal}
        empty={t('skills.emptyPersonal')}
        expanded={expanded}
        confirmDelete={confirmDelete}
        onToggle={(key) => setExpanded((current) => (current === key ? null : key))}
        onEdit={(skill) => void startEdit(skill)}
        onDelete={(skill) => setConfirmDelete(skillKey(skill))}
        onConfirmDelete={(skill) => remove.mutate(skill)}
        removing={remove.isPending}
      />

      {sharedGroups.map(([workspaceRef, group]) => (
        <SkillGroupSection
          key={workspaceRef}
          title={`${t('skills.shared')} · ${workspaceRef}`}
          icon={<Users className="h-4 w-4 text-[var(--brand-ink)]" aria-hidden="true" />}
          skills={group}
          expanded={expanded}
          confirmDelete={confirmDelete}
          onToggle={(key) => setExpanded((current) => (current === key ? null : key))}
          onEdit={(skill) => void startEdit(skill)}
          onDelete={(skill) => setConfirmDelete(skillKey(skill))}
          onConfirmDelete={(skill) => remove.mutate(skill)}
          removing={remove.isPending}
        />
      ))}
    </section>
  )
}

function SkillGroupSection({
  title,
  hint,
  icon,
  skills,
  empty,
  expanded,
  confirmDelete,
  onToggle,
  onEdit,
  onDelete,
  onConfirmDelete,
  removing,
}: {
  title: string
  hint?: string
  icon: ReactNode
  skills: SkillItem[]
  empty?: string
  expanded: string | null
  confirmDelete: string | null
  onToggle: (key: string) => void
  onEdit: (skill: SkillItem) => void
  onDelete: (skill: SkillItem) => void
  onConfirmDelete: (skill: SkillItem) => void
  removing: boolean
}): ReactNode {
  const { t } = useTranslation()
  if (!skills.length && empty !== undefined && !hint) {
    return (
      <section className="space-y-2">
        <h2 className="m-0 flex items-center gap-2 text-[14px] font-semibold text-[var(--ink)]">
          {icon}
          {title}
        </h2>
        <p className="m-0 rounded-xl border border-dashed border-[var(--border-strong)] bg-[var(--surface)]/50 px-4 py-5 text-center text-[13px] text-[var(--ink-muted)]">
          {empty}
        </p>
      </section>
    )
  }
  return (
    <section className="space-y-2" data-testid={`skills-group-${title}`}>
      <div className="flex flex-wrap items-baseline gap-2">
        <h2 className="m-0 flex items-center gap-2 text-[14px] font-semibold text-[var(--ink)]">
          {icon}
          {title}
        </h2>
        {hint ? <p className="m-0 text-[12.5px] text-[var(--ink-muted)]">{hint}</p> : null}
      </div>
      <ul className="m-0 divide-y divide-[var(--border)] rounded-2xl border border-[var(--border)] bg-[var(--surface)] list-none p-0">
        {skills.map((skill) => {
          const key = skillKey(skill)
          const isExpanded = expanded === key
          const isConfirming = confirmDelete === key
          return (
            <li key={key} className="px-4 py-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex min-w-0 flex-wrap items-center gap-2">
                  <strong className="truncate font-mono text-[13.5px] font-semibold text-[var(--ink)]">
                    {skill.name}
                  </strong>
                  <StatusBadge tone="neutral">{skill.group}</StatusBadge>
                  {skill.always_on ? (
                    <StatusBadge tone="brand">{t('skills.alwaysOnBadge')}</StatusBadge>
                  ) : null}
                  {!skill.editable ? (
                    <StatusBadge tone="neutral">{t('skills.readOnly')}</StatusBadge>
                  ) : null}
                </div>
                <div className="flex shrink-0 items-center gap-1.5">
                  <button
                    type="button"
                    className="secondary-button h-7 px-2.5 text-[12px]"
                    onClick={() => onToggle(key)}
                  >
                    <Eye className="h-3 w-3" aria-hidden="true" />
                    <span>{isExpanded ? t('skills.hide') : t('skills.view')}</span>
                  </button>
                  {skill.editable ? (
                    <>
                      <button
                        type="button"
                        className="secondary-button h-7 px-2.5 text-[12px]"
                        onClick={() => onEdit(skill)}
                      >
                        <Pencil className="h-3 w-3" aria-hidden="true" />
                        <span>{t('common.edit')}</span>
                      </button>
                      {isConfirming ? (
                        <button
                          type="button"
                          className="danger-button h-7 px-2.5 text-[12px]"
                          disabled={removing}
                          onClick={() => onConfirmDelete(skill)}
                        >
                          {t('skills.confirmDelete', { name: skill.name })}
                        </button>
                      ) : (
                        <button
                          type="button"
                          className="danger-button h-7 px-2.5 text-[12px]"
                          onClick={() => onDelete(skill)}
                        >
                          <Trash2 className="h-3 w-3" aria-hidden="true" />
                          <span>{t('common.delete')}</span>
                        </button>
                      )}
                    </>
                  ) : null}
                </div>
              </div>
              <p className="m-0 mt-1 text-[12.5px] leading-relaxed text-[var(--ink-secondary)]">
                {skill.description}
              </p>
              {isExpanded ? (
                <SkillDetailViewer skill={skill} />
              ) : null}
            </li>
          )
        })}
      </ul>
    </section>
  )
}

function SkillDetailViewer({ skill }: { skill: SkillItem }): ReactNode {
  const { t } = useTranslation()
  const detail = useQuery({
    queryKey: ['skill-detail', skill.origin, skill.workspace_ref, skill.name],
    queryFn: ({ signal }) =>
      apiJson<SkillDetail>(
        `/api/skills/${encodeURIComponent(skill.name)}${skillQuery(skill)}`,
        { signal },
      ),
    retry: false,
  })
  if (detail.isPending) return <p className="page-status mt-2">{t('common.loading')}</p>
  if (detail.error) return <ErrorNotice error={detail.error} />
  return (
    <details className="mt-2.5 rounded-xl border border-[var(--border)] bg-[var(--sidebar)]/60 px-3 py-2" open>
      <summary className="cursor-pointer text-[12px] font-medium text-[var(--ink-secondary)]">
        {t('skills.rawFile', { path: skill.path })}
      </summary>
      <pre className="m-0 mt-2 max-h-72 overflow-auto whitespace-pre-wrap rounded-lg bg-[var(--canvas)] p-3 font-mono text-[12px] leading-relaxed text-[var(--ink)]">
        {detail.data?.content}
      </pre>
    </details>
  )
}

function SkillForm({
  state,
  onChange,
  sharedWorkspaces,
  pending,
  onCancel,
  onSave,
}: {
  state: SkillFormState
  onChange: (state: SkillFormState) => void
  sharedWorkspaces: Workspace[]
  pending: boolean
  onCancel: () => void
  onSave: (state: SkillFormState) => void
}): ReactNode {
  const { t } = useTranslation()
  const editing = state.editing !== null

  const submit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    onSave({
      ...state,
      name: editing ? state.name : String(form.get('name') ?? '').trim(),
      description: String(form.get('description') ?? ''),
      group: String(form.get('group') ?? ''),
      alwaysOn: Boolean(form.get('always_on')),
      body: String(form.get('body') ?? ''),
      workspaceRef: editing ? state.workspaceRef : String(form.get('workspace_ref') ?? ''),
    })
  }

  return (
    <form className="form-grid" onSubmit={submit}>
      {!editing ? (
        <label>
          {t('skills.name')} <span aria-hidden="true">*</span>
          <input
            name="name"
            aria-label={t('skills.name')}
            defaultValue={state.name}
            placeholder="weekly-summary"
            required
          />
          <small>{t('skills.nameHint')}</small>
        </label>
      ) : (
        <label>
          {t('skills.name')}
          <input readOnly value={state.name} />
        </label>
      )}

      {!editing && sharedWorkspaces.length > 0 ? (
        <label>
          {t('skills.location')}
          <select
            name="workspace_ref"
            aria-label={t('skills.location')}
            value={state.workspaceRef}
            onChange={(event) => onChange({ ...state, workspaceRef: event.target.value })}
          >
            <option value="">{t('skills.personalWorkspace')}</option>
            {sharedWorkspaces.map((workspace) => (
              <option key={workspace.id} value={workspace.ref ?? ''}>
                {t('skills.sharedWorkspaceOption', { name: workspace.name })}
              </option>
            ))}
          </select>
        </label>
      ) : null}

      <label className="full-row">
        {t('skills.descriptionLabel')} <span aria-hidden="true">*</span>
        <input
          name="description"
          aria-label={t('skills.descriptionLabel')}
          defaultValue={state.description}
          maxLength={1024}
          required
        />
        <small>{t('skills.descriptionHint')}</small>
      </label>

      <label>
        {t('skills.group')}
        <input
          name="group"
          aria-label={t('skills.group')}
          defaultValue={state.group}
          maxLength={64}
          placeholder="general"
        />
        <small>{t('skills.groupHint')}</small>
      </label>

      <label className="toggle-field">
        <input
          type="checkbox"
          name="always_on"
          defaultChecked={state.alwaysOn}
        />
        <span>{t('skills.alwaysOn')}</span>
      </label>
      <p className="full-row field-help -mt-2">{t('skills.alwaysOnHint')}</p>

      <label className="full-row">
        {t('skills.body')} <span aria-hidden="true">*</span>
        <textarea
          name="body"
          aria-label={t('skills.body')}
          rows={10}
          defaultValue={state.body}
          required
        />
      </label>

      <div className="form-actions full-row">
        <button type="button" className="secondary-button" onClick={onCancel}>
          {t('common.cancel')}
        </button>
        <button className="primary-button" disabled={pending}>
          {t('common.save')}
        </button>
      </div>
    </form>
  )
}

function stripFrontmatter(content: string): string {
  const match = /^---\n[\s\S]*?\n---\n/.exec(content)
  return match ? content.slice(match[0].length) : content
}