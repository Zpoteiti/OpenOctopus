import type { TFunction } from 'i18next'
import {
  ArrowLeft,
  ArrowRightLeft,
  Download,
  FilePlus2,
  FileText,
  Folder,
  FolderPlus,
  HardDrive,
  Laptop,
  Save,
  Shield,
  Sparkles,
  Trash2,
  Upload,
  UserPlus,
  Users,
} from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { useTranslation } from 'react-i18next'
import { Link, useParams, useSearchParams } from 'react-router-dom'

import { ApiError } from '../api/client'
import { useAuthenticatedUser } from '../auth/context'
import { loadChannelBindings, type ChannelBinding } from '../channels/api'
import { StatusBadge } from '../components/Page'
import i18n from '../i18n'
import { cn } from '../ui/cn'
import {
  MAX_TEXT_PREVIEW_BYTES,
  addMember,
  createSharedWorkspace,
  deleteFile,
  deleteWorkspace,
  deleteWorkspaceGrant,
  fileUrl,
  listDevices,
  listDirectory,
  listMembers,
  listWorkspaceGrants,
  listWorkspaces,
  readTextFile,
  removeMember,
  saveTextFile,
  transferWorkspace,
  uploadFile,
  upsertWorkspaceGrant,
  type Device,
  type GrantRole,
  type ListDirEntry,
  type ResourceGrant,
  type Workspace,
  type WorkspaceMember,
} from './api'
import './workspace.css'

interface Location {
  key: string
  name: string
  device: string
  root: string
  workspace?: Workspace
  deviceObj?: Device
  builtin?: boolean
}

interface EditorState {
  content: string
  etag: string | null
}

type SpecialEntryKind = 'attachments' | 'skills' | 'soul' | 'skill-definition'

interface SpecialEntry {
  kind: SpecialEntryKind
  tag: string
}

const TEXT_EXTENSIONS = new Set([
  'c', 'conf', 'cpp', 'css', 'csv', 'go', 'h', 'html', 'ini', 'java', 'js', 'json',
  'jsx', 'log', 'md', 'markdown', 'properties', 'ps1', 'py', 'rb', 'rs', 'sh', 'sql',
  'toml', 'ts', 'tsx', 'tsv', 'txt', 'xml', 'yaml', 'yml',
])

export function WorkspacePage(): ReactNode {
  const { t } = useTranslation()
  const currentUser = useAuthenticatedUser()
  const { workspaceRef } = useParams<{ workspaceRef: string }>()
  const [searchParams] = useSearchParams()
  const requestedAgentFile = searchParams.get('path')
  const [workspaces, setWorkspaces] = useState<Workspace[]>([])
  const [devices, setDevices] = useState<Device[]>([])
  const [selectedKey, setSelectedKey] = useState('')
  const [currentPath, setCurrentPath] = useState('.')
  const [entries, setEntries] = useState<ListDirEntry[]>([])
  const [selectedEntry, setSelectedEntry] = useState<ListDirEntry | null>(null)
  const [editor, setEditor] = useState<EditorState | null>(null)
  const [members, setMembers] = useState<WorkspaceMember[]>([])
  const [channelGrants, setChannelGrants] = useState<ResourceGrant[]>([])
  const [channelBindings, setChannelBindings] = useState<ChannelBinding[]>([])
  const [loading, setLoading] = useState(true)
  const [directoryLoading, setDirectoryLoading] = useState(false)
  const [directoryTruncated, setDirectoryTruncated] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [upload, setUpload] = useState<File | null>(null)
  const [showNewFile, setShowNewFile] = useState(false)
  const [newFileName, setNewFileName] = useState('')
  const [pendingFileDelete, setPendingFileDelete] = useState(false)
  const [showCreate, setShowCreate] = useState(false)
  const [createName, setCreateName] = useState('')
  const [createQuota, setCreateQuota] = useState('500')
  const [memberEmail, setMemberEmail] = useState('')
  const [memberRole, setMemberRole] = useState<GrantRole>('editor')
  const [channelGrantId, setChannelGrantId] = useState('')
  const [channelGrantRole, setChannelGrantRole] = useState<GrantRole>('viewer')
  const [transferTargetId, setTransferTargetId] = useState('')
  const [pendingMemberRemoval, setPendingMemberRemoval] = useState<string | null>(null)
  const [pendingWorkspaceDelete, setPendingWorkspaceDelete] = useState(false)
  const [busy, setBusy] = useState(false)
  const locationRequest = useRef(0)
  const fileReadRequest = useRef(0)
  const operationRequest = useRef(0)
  const detailsRef = useRef<HTMLElement | null>(null)

  const locations = useMemo<Location[]>(() => [
    ...workspaces.map(workspaceLocation),
    builtinSkillsLocation(),
    ...devices.filter((device) => device.online).map(deviceLocation),
  ], [devices, workspaces])
  const selectedLocation = locations.find((location) => location.key === selectedKey)

  const invalidateOperations = useCallback(() => {
    operationRequest.current += 1
    setBusy(false)
  }, [])

  const activateLocation = useCallback((location: Location, agentFile?: string | null) => {
    const request = ++locationRequest.current
    fileReadRequest.current += 1
    invalidateOperations()
    setSelectedKey(location.key)
    setCurrentPath(location.root)
    setSelectedEntry(null)
    setEditor(null)
    setShowNewFile(false)
    setNewFileName('')
    setPendingFileDelete(false)
    setEntries([])
    setMembers([])
    setChannelGrants([])
    setPendingMemberRemoval(null)
    setPendingWorkspaceDelete(false)
    setTransferTargetId('')
    setDirectoryTruncated(false)
    setError(null)
    setNotice(null)
    setDirectoryLoading(true)

    const tasks: Promise<unknown>[] = [
      listDirectory(location.root, location.device).then(async (page) => {
        if (request !== locationRequest.current) return
        setEntries(page.items)
        setDirectoryTruncated(page.truncated)
        if (
          location.workspace?.type !== 'personal'
          || agentFile !== 'SOUL.md'
        ) return
        const existing = page.items.find((candidate) => candidate.path === agentFile)
        const entry = existing ?? {
          name: agentFile as string,
          path: agentFile as string,
          kind: 'file' as const,
          size: 0,
        }
        const fileRequest = ++fileReadRequest.current
        setSelectedEntry(entry)
        if (!existing) {
          setEditor({ content: '', etag: null })
          return
        }
        if (entry.size > MAX_TEXT_PREVIEW_BYTES) {
          setError(textPreviewTooLarge())
          return
        }
        const nextEditor = await readTextFile(entry.path, location.device)
        if (request === locationRequest.current && fileRequest === fileReadRequest.current) {
          setEditor(nextEditor)
        }
      }),
    ]
    const shared = location.workspace?.type === 'shared' ? location.workspace : undefined
    if (shared?.ref) {
      tasks.push(listMembers(shared.ref).then((page) => {
        if (request === locationRequest.current) setMembers(page.items)
      }))
      if (shared.can_manage) {
        tasks.push(
          listWorkspaceGrants(shared.ref)
            .then((rows) => {
              if (request === locationRequest.current) {
                setChannelGrants(rows.filter((grant) => grant.subject_kind === 'channel'))
              }
            })
            .catch(() => undefined),
        )
        tasks.push(
          loadChannelBindings()
            .then((rows) => {
              if (request === locationRequest.current) setChannelBindings(rows)
            })
            .catch(() => undefined),
        )
      }
    }
    Promise.all(tasks)
      .catch((caught: unknown) => {
        if (request === locationRequest.current) setError(errorMessage(caught))
      })
      .finally(() => {
        if (request === locationRequest.current) setDirectoryLoading(false)
      })
  }, [invalidateOperations])

  useEffect(() => {
    let active = true
    Promise.all([listWorkspaces(), listDevices()])
      .then(([workspacePage, deviceList]) => {
        if (!active) return
        setWorkspaces(workspacePage.items)
        setDevices(deviceList)
        const requested = workspaceRef
          ? workspacePage.items.find((workspace) => workspace.ref === workspaceRef)
          : undefined
        const initial = requested ?? workspacePage.items.find((workspace) => workspace.type === 'personal') ?? workspacePage.items[0]
        if (initial) activateLocation(workspaceLocation(initial), requestedAgentFile)
      })
      .catch((caught: unknown) => {
        if (active) setError(errorMessage(caught))
      })
      .finally(() => {
        if (active) setLoading(false)
      })
    return () => {
      active = false
      locationRequest.current += 1
      fileReadRequest.current += 1
      operationRequest.current += 1
    }
  }, [activateLocation, requestedAgentFile, workspaceRef])

  async function openDirectory(path: string): Promise<void> {
    if (!selectedLocation) return
    const request = ++locationRequest.current
    fileReadRequest.current += 1
    invalidateOperations()
    setDirectoryLoading(true)
    setError(null)
    setNotice(null)
    setSelectedEntry(null)
    setEditor(null)
    setShowNewFile(false)
    setNewFileName('')
    setPendingFileDelete(false)
    try {
      const page = await listDirectory(path, selectedLocation.device)
      if (request !== locationRequest.current) return
      setEntries(page.items)
      setDirectoryTruncated(page.truncated)
      setCurrentPath(path)
    } catch (caught) {
      if (request === locationRequest.current) setError(errorMessage(caught))
    } finally {
      if (request === locationRequest.current) setDirectoryLoading(false)
    }
  }

  async function selectEntry(entry: ListDirEntry): Promise<void> {
    if (entry.kind === 'directory') {
      await openDirectory(entry.path)
      return
    }
    const request = ++fileReadRequest.current
    invalidateOperations()
    setSelectedEntry(entry)
    setEditor(null)
    setPendingFileDelete(false)
    setNotice(null)
    setError(null)
    if (typeof window !== 'undefined' && window.innerWidth < 1024 && entry.kind === 'file') {
      requestAnimationFrame(() => {
        if (typeof detailsRef.current?.scrollIntoView === 'function') {
          detailsRef.current.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
        }
      })
    }
    if (entry.kind !== 'file' || !isTextFile(entry.name) || !selectedLocation) return
    if (entry.size > MAX_TEXT_PREVIEW_BYTES) {
      setError(textPreviewTooLarge())
      return
    }
    try {
      const nextEditor = await readTextFile(entry.path, selectedLocation.device)
      if (request !== fileReadRequest.current) return
      setEditor(nextEditor)
    } catch (caught) {
      if (request !== fileReadRequest.current) return
      if (caught instanceof ApiError && caught.code === 'file_preview_too_large') {
        setError(withApiCode(caught, textPreviewTooLarge()))
      } else if (caught instanceof ApiError && caught.code === 'file_not_utf8') {
        setError(withApiCode(caught, i18n.t('workspace.previewNotUtf8', {
          defaultValue: 'This file is not valid UTF-8 and cannot be edited as text. You can still download it.',
        })))
      } else {
        setError(errorMessage(caught))
      }
    }
  }

  async function saveEditor(): Promise<void> {
    if (!selectedEntry || !selectedLocation || !editor) return
    const request = ++operationRequest.current
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      const saved = await saveTextFile(
        selectedEntry.path,
        selectedLocation.device,
        editor.content,
        editor.etag,
      )
      if (request !== operationRequest.current) return
      setEditor({ content: editor.content, etag: saved.etag })
      setSelectedEntry({ ...selectedEntry, size: saved.mutation.size })
      setEntries((current) => current.some((entry) => entry.path === selectedEntry.path)
        ? current.map((entry) => (
            entry.path === selectedEntry.path ? { ...entry, size: saved.mutation.size } : entry
          ))
        : [...current, { ...selectedEntry, size: saved.mutation.size }])
      setNotice(i18n.t('workspace.saveSuccess', { defaultValue: 'File saved.' }))
    } catch (caught) {
      if (request !== operationRequest.current) return
      if (caught instanceof ApiError && caught.code === 'workspace_file_changed') {
        setError(withApiCode(caught, i18n.t('workspace.fileChanged', {
          defaultValue: 'The file changed elsewhere. Reload it before trying again.',
        })))
      } else {
        setError(errorMessage(caught))
      }
    } finally {
      if (request === operationRequest.current) setBusy(false)
    }
  }

  async function submitUpload(): Promise<void> {
    if (!upload || !selectedLocation) return
    const request = ++operationRequest.current
    setBusy(true)
    setError(null)
    setNotice(null)
    const filename = safeFilename(upload.name)
    const path = currentPath === '.' ? filename : `${currentPath.replace(/\/$/, '')}/${filename}`
    try {
      await uploadFile(path, selectedLocation.device, upload)
      if (request !== operationRequest.current) return
      setUpload(null)
      const page = await listDirectory(currentPath, selectedLocation.device)
      if (request !== operationRequest.current) return
      setEntries(page.items)
      setDirectoryTruncated(page.truncated)
      setNotice(i18n.t('workspace.uploadSuccess', { defaultValue: 'File uploaded.' }))
    } catch (caught) {
      if (request !== operationRequest.current) return
      setError(errorMessage(caught))
    } finally {
      if (request === operationRequest.current) setBusy(false)
    }
  }

  async function submitNewFile(event: FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault()
    if (!selectedLocation) return
    const filename = newFileName.trim()
    if (safeFilename(filename) !== filename || !isTextFile(filename)) {
      setError(i18n.t('workspace.invalidNewFile', {
        defaultValue: 'Enter a text filename such as notes.md without any path separators.',
      }))
      return
    }
    const request = ++operationRequest.current
    const path = currentPath === '.' ? filename : `${currentPath.replace(/\/$/, '')}/${filename}`
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      const saved = await saveTextFile(path, selectedLocation.device, '', null)
      if (request !== operationRequest.current) return
      const entry: ListDirEntry = { name: filename, path, kind: 'file', size: saved.mutation.size }
      setEntries((current) => [...current.filter((item) => item.path !== path), entry])
      setSelectedEntry(entry)
      setEditor({ content: '', etag: saved.etag })
      setShowNewFile(false)
      setNewFileName('')
      setNotice(i18n.t('workspace.createFileSuccess', { defaultValue: 'File created.' }))
    } catch (caught) {
      if (request === operationRequest.current) setError(errorMessage(caught))
    } finally {
      if (request === operationRequest.current) setBusy(false)
    }
  }

  async function deleteSelectedFile(): Promise<void> {
    if (!selectedEntry || selectedEntry.kind !== 'file' || !selectedLocation) return
    const request = ++operationRequest.current
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      await deleteFile(selectedEntry.path, selectedLocation.device, editor?.etag ?? null)
      if (request !== operationRequest.current) return
      setEntries((current) => current.filter((entry) => entry.path !== selectedEntry.path))
      setSelectedEntry(null)
      setEditor(null)
      setPendingFileDelete(false)
      setNotice(i18n.t('workspace.deleteFileSuccess', { defaultValue: 'File deleted.' }))
    } catch (caught) {
      if (request === operationRequest.current) setError(errorMessage(caught))
    } finally {
      if (request === operationRequest.current) setBusy(false)
    }
  }

  async function submitCreate(event: FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault()
    const quotaMiB = Number(createQuota)
    if (!createName.trim() || !Number.isFinite(quotaMiB) || quotaMiB <= 0) {
      setError(i18n.t('workspace.invalidCreate', {
        defaultValue: 'Enter a Workspace name and a quota greater than 0.',
      }))
      return
    }
    setBusy(true)
    setError(null)
    try {
      const created = await createSharedWorkspace(createName.trim(), Math.round(quotaMiB * 1024 * 1024))
      setWorkspaces((current) => [...current, created])
      setCreateName('')
      setCreateQuota('500')
      setShowCreate(false)
      setNotice(i18n.t('workspace.createSuccess', { defaultValue: 'Shared Workspace created.' }))
    } catch (caught) {
      setError(errorMessage(caught))
    } finally {
      setBusy(false)
    }
  }

  async function submitMember(event: FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault()
    const shared = selectedLocation?.workspace
    if (!shared?.ref || !memberEmail.trim()) return
    const request = ++operationRequest.current
    setBusy(true)
    setError(null)
    try {
      const member = await addMember(shared.ref, memberEmail.trim(), memberRole)
      if (request !== operationRequest.current) return
      setMembers((current) => [...current.filter((item) => item.user_id !== member.user_id), member])
      setMemberEmail('')
    } catch (caught) {
      if (request !== operationRequest.current) return
      setError(errorMessage(caught))
    } finally {
      if (request === operationRequest.current) setBusy(false)
    }
  }

  async function submitChannelGrant(event: FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault()
    const shared = selectedLocation?.workspace
    if (!shared?.ref || !channelGrantId.trim()) return
    const request = ++operationRequest.current
    setBusy(true)
    setError(null)
    try {
      const grant = await upsertWorkspaceGrant(shared.ref, {
        subject_kind: 'channel',
        subject_id: channelGrantId.trim(),
        role: channelGrantRole,
      })
      if (request !== operationRequest.current) return
      setChannelGrants((current) => [
        ...current.filter((item) => item.subject_id !== grant.subject_id),
        grant,
      ])
      setChannelGrantId('')
    } catch (caught) {
      if (request !== operationRequest.current) return
      setError(errorMessage(caught))
    } finally {
      if (request === operationRequest.current) setBusy(false)
    }
  }

  async function revokeChannelGrant(grant: ResourceGrant): Promise<void> {
    const shared = selectedLocation?.workspace
    if (!shared?.ref) return
    const request = ++operationRequest.current
    setBusy(true)
    setError(null)
    try {
      await deleteWorkspaceGrant(shared.ref, grant.subject_kind, grant.subject_id)
      if (request !== operationRequest.current) return
      setChannelGrants((current) => current.filter((item) => item.subject_id !== grant.subject_id))
    } catch (caught) {
      if (request !== operationRequest.current) return
      setError(errorMessage(caught))
    } finally {
      if (request === operationRequest.current) setBusy(false)
    }
  }

  async function submitTransfer(): Promise<void> {
    const shared = selectedLocation?.workspace
    if (!shared?.ref || !transferTargetId) return
    const request = ++operationRequest.current
    setBusy(true)
    setError(null)
    try {
      const updated = await transferWorkspace(shared.ref, transferTargetId)
      if (request !== operationRequest.current) return
      setWorkspaces((current) => current.map((ws) => (ws.id === updated.id ? updated : ws)))
      setTransferTargetId('')
      setChannelGrants([])
      if (updated.ref) {
        const page = await listMembers(updated.ref)
        if (request === operationRequest.current) setMembers(page.items)
      }
      setNotice(i18n.t('workspace.transferSuccess', { defaultValue: 'Ownership transferred.' }))
    } catch (caught) {
      if (request !== operationRequest.current) return
      setError(errorMessage(caught))
    } finally {
      if (request === operationRequest.current) setBusy(false)
    }
  }

  async function removeSharedWorkspace(): Promise<void> {
    const shared = selectedLocation?.workspace
    if (!shared?.ref) return
    const request = ++operationRequest.current
    setBusy(true)
    setError(null)
    try {
      await deleteWorkspace(shared.ref)
      const remaining = workspaces.filter((workspace) => workspace.id !== shared.id)
      setWorkspaces(remaining)
      if (request === operationRequest.current) {
        setPendingWorkspaceDelete(false)
        const replacement = remaining.find((workspace) => workspace.type === 'personal') ?? remaining[0]
        if (replacement) activateLocation(workspaceLocation(replacement))
      }
    } catch (caught) {
      if (request !== operationRequest.current) return
      setError(errorMessage(caught))
    } finally {
      if (request === operationRequest.current) setBusy(false)
    }
  }

  async function deleteMember(member: WorkspaceMember): Promise<void> {
    const shared = selectedLocation?.workspace
    if (!shared?.ref) return
    const request = ++operationRequest.current
    setBusy(true)
    setError(null)
    try {
      await removeMember(shared.ref, member.user_id)
      if (member.user_id === currentUser.id) {
        const remaining = workspaces.filter((workspace) => workspace.id !== shared.id)
        setWorkspaces(remaining)
        if (request === operationRequest.current) {
          setPendingMemberRemoval(null)
          const replacement = remaining.find((workspace) => workspace.type === 'personal') ?? remaining[0]
          if (replacement) activateLocation(workspaceLocation(replacement))
        }
        return
      }
      if (request !== operationRequest.current) return
      setPendingMemberRemoval(null)
      setMembers((current) => current.filter((item) => item.user_id !== member.user_id))
    } catch (caught) {
      if (request !== operationRequest.current) return
      setError(errorMessage(caught))
    } finally {
      if (request === operationRequest.current) setBusy(false)
    }
  }

  const canGoUp = Boolean(selectedLocation && currentPath !== selectedLocation.root)
  const sharedWorkspace = selectedLocation?.workspace?.type === 'shared'
    ? selectedLocation.workspace
    : undefined
  const isReadOnly = Boolean(
    selectedLocation?.builtin
    || (sharedWorkspace && sharedWorkspace.role === 'viewer')
    || selectedLocation?.deviceObj?.role === 'viewer',
  )
  const eligibleTransferTargets = members.filter((member) => member.role === 'editor')

  const showSystemFiles = Boolean(
    selectedLocation
    && !selectedLocation.builtin
    && selectedLocation.device === 'server'
    && currentPath === selectedLocation.root
  )
  const systemEntries = showSystemFiles ? entries.filter(isAgentSystemEntry) : []
  const userEntries = showSystemFiles
    ? entries.filter((entry) => !isAgentSystemEntry(entry))
    : entries

  return (
    <div className="flex h-full min-h-0 flex-col bg-[var(--canvas)]">
      {/* Slim Workspace top bar */}
      <header className="flex h-12 shrink-0 items-center justify-between gap-2 border-b border-[var(--border)] bg-[var(--canvas)]/90 px-3.5 backdrop-blur-sm sm:h-13 sm:gap-4 sm:px-5">
        <div className="flex min-w-0 items-center gap-2 text-[13.5px]">
          <span className="hidden text-[var(--ink-muted)] sm:inline">{t('workspace.title', { defaultValue: 'Cloud Workspace' })}</span>
          <span className="hidden text-[var(--ink-muted)]/60 sm:inline" aria-hidden="true">/</span>
          <strong className="truncate font-semibold text-[var(--ink)]">
            {selectedLocation ? locationName(selectedLocation, t) : t('common.loading', { defaultValue: 'Loading…' })}
          </strong>
        </div>
        {selectedLocation?.builtin ? null : (
          <button
            className="primary-button h-8 shrink-0 px-2.5 text-[12.5px] sm:px-3 sm:text-[13px]"
            type="button"
            onClick={() => setShowCreate((value) => !value)}
          >
            <FolderPlus className="h-3.5 w-3.5" aria-hidden="true" />
            <span>{t('workspace.newShared', { defaultValue: 'New shared Workspace' })}</span>
          </button>
        )}
      </header>

      <div className="flex min-h-0 flex-1 flex-col overflow-y-auto">
        <h1 className="sr-only">
          {t('workspace.title', { defaultValue: 'Cloud Workspace' })} — {selectedLocation ? locationName(selectedLocation, t) : t('common.loading')}
        </h1>

        <p className="mx-3.5 mt-3 rounded-xl border border-[var(--border)] bg-[var(--sidebar)]/60 px-3.5 py-2.5 text-[12.5px] leading-relaxed text-[var(--ink-secondary)] sm:mx-5">
          {t('workspace.cloudDescription', {
            defaultValue: 'Temporary cloud storage and artifact area: chat attachments, cross-device relay files, and reports OvO produces.',
          })}
        </p>

        {showCreate ? (
          <form
            className="mx-3.5 mt-4 grid grid-cols-1 items-end gap-3 rounded-2xl border border-[var(--border-strong)] bg-[var(--surface)] p-4 shadow-[var(--shadow-sm)] sm:mx-5 sm:grid-cols-[minmax(180px,1fr)_minmax(140px,0.5fr)_auto]"
            onSubmit={(event) => void submitCreate(event)}
          >
            <label className="grid gap-1.5 text-[12.5px] font-medium text-[var(--ink)]">
              <span>{t('workspace.name', { defaultValue: 'Workspace name' })}</span>
              <input
                className="h-9 rounded-lg border border-[var(--border-strong)] bg-[var(--field)] px-3 text-[13.5px] font-normal text-[var(--ink)] outline-none focus:border-[var(--brand)] focus:ring-3 focus:ring-[var(--brand-soft)]"
                value={createName}
                onChange={(event) => setCreateName(event.target.value)}
              />
            </label>
            <label className="grid gap-1.5 text-[12.5px] font-medium text-[var(--ink)]">
              <span>{t('workspace.quotaMiB', { defaultValue: 'Quota (MiB)' })}</span>
              <input
                type="number"
                min="1"
                className="h-9 rounded-lg border border-[var(--border-strong)] bg-[var(--field)] px-3 text-[13.5px] font-normal text-[var(--ink)] outline-none focus:border-[var(--brand)] focus:ring-3 focus:ring-[var(--brand-soft)]"
                value={createQuota}
                onChange={(event) => setCreateQuota(event.target.value)}
              />
            </label>
            <button className="primary-button h-9" disabled={busy}>
              {t('workspace.create', { defaultValue: 'Create Workspace' })}
            </button>
          </form>
        ) : null}

        {error ? <p className="form-error mx-3.5 mt-3 sm:mx-5" role="alert">{error}</p> : null}
        {notice ? <p className="form-notice mx-3.5 mt-3 sm:mx-5" role="status">{notice}</p> : null}

        {/* 3-pane Workspace studio */}
        <div className="grid min-h-[540px] flex-1 grid-cols-1 border-b border-[var(--border)] lg:grid-cols-[232px_minmax(0,1fr)_340px]">
          {/* Locations rail */}
          <aside
            className="border-b border-[var(--border)] bg-[var(--sidebar)] p-2.5 lg:border-b-0 lg:border-r lg:p-3"
            aria-label={t('workspace.locations', { defaultValue: 'Workspace locations' })}
          >
            <h2 className="mb-1.5 mt-1 px-2 text-[11px] font-semibold uppercase tracking-[0.07em] text-[var(--ink-muted)]">
              {t('workspace.serverLocations', { defaultValue: 'Server Workspaces' })}
            </h2>
            <div className="flex gap-1.5 overflow-x-auto pb-1 lg:block lg:space-y-1 lg:overflow-visible lg:pb-0">
              {locations.filter((location) => location.device === 'server' && !location.builtin).map((location) => (
                <LocationButton key={location.key} location={location} active={location.key === selectedKey} onSelect={activateLocation} />
              ))}
            </div>

            <h2 className="mb-1.5 mt-3 px-2 text-[11px] font-semibold uppercase tracking-[0.07em] text-[var(--ink-muted)] lg:mt-5">
              {t('workspace.builtIn', { defaultValue: 'Built-in' })}
            </h2>
            <div className="flex gap-1.5 overflow-x-auto pb-1 lg:block lg:space-y-1 lg:overflow-visible lg:pb-0">
              {locations.filter((location) => location.builtin).map((location) => (
                <LocationButton key={location.key} location={location} active={location.key === selectedKey} onSelect={activateLocation} />
              ))}
            </div>

            <h2 className="mb-1.5 mt-3 px-2 text-[11px] font-semibold uppercase tracking-[0.07em] text-[var(--ink-muted)] lg:mt-5">
              {t('workspace.devices', { defaultValue: 'Devices' })}
            </h2>
            <div className="flex gap-1.5 overflow-x-auto pb-1 lg:block lg:space-y-1 lg:overflow-visible lg:pb-0">
              {locations.filter((location) => location.device !== 'server').map((location) => (
                <LocationButton key={location.key} location={location} active={location.key === selectedKey} onSelect={activateLocation} />
              ))}
            </div>

            {!loading && locations.length === 0 ? (
              <p className="px-2 py-4 text-[12.5px] text-[var(--ink-muted)]">
                {t('workspace.noLocations', { defaultValue: 'No locations are available.' })}
              </p>
            ) : null}
          </aside>

          {/* Center file browser */}
          <section className="flex min-w-0 flex-col bg-[var(--canvas)]" aria-label={t('workspace.filesRegion', { defaultValue: 'Workspace files' })}>
            <div className="flex flex-wrap items-center justify-between gap-2.5 border-b border-[var(--border)] px-4 py-2.5">
              <div className="flex min-w-0 items-center gap-2">
                <button
                  type="button"
                  className="secondary-button h-8 px-2.5 text-[12.5px]"
                  disabled={!canGoUp || directoryLoading}
                  onClick={() => void openDirectory(parentPath(currentPath, selectedLocation?.root ?? '.'))}
                >
                  <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>{t('workspace.up', { defaultValue: 'Up' })}</span>
                </button>
                <code className="min-w-0 truncate rounded-lg bg-[var(--sidebar)] px-2.5 py-1 text-[12.5px] text-[var(--ink-secondary)]">
                  {currentPath}
                </code>
              </div>

              {!isReadOnly ? (
                <div className="oo-workspace-upload flex flex-wrap items-center gap-1.5">
                  <button
                    type="button"
                    className="secondary-button h-8 px-2.5 text-[12.5px]"
                    disabled={busy}
                    onClick={() => setShowNewFile((current) => !current)}
                  >
                    <FilePlus2 className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>{t('workspace.newFile', { defaultValue: 'New file' })}</span>
                  </button>
                  <label className="secondary-button h-8 cursor-pointer px-2.5 text-[12.5px]">
                    <Upload className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>{t('workspace.chooseUpload', { defaultValue: 'Choose file' })}</span>
                    <input type="file" onChange={(event) => setUpload(event.target.files?.[0] ?? null)} />
                  </label>
                  <button
                    type="button"
                    className="primary-button h-8 px-3 text-[12.5px]"
                    disabled={!upload || busy}
                    onClick={() => void submitUpload()}
                  >
                    {t('workspace.upload', { defaultValue: 'Upload file' })}
                  </button>
                </div>
              ) : (
                <StatusBadge tone="neutral">{t('workspace.readOnly', { defaultValue: 'Read-only access' })}</StatusBadge>
              )}
            </div>

            {showNewFile && !isReadOnly ? (
              <form
                className="grid grid-cols-1 items-end gap-2 border-b border-[var(--border)] bg-[var(--sidebar)]/70 px-4 py-3 sm:grid-cols-[minmax(160px,1fr)_auto_auto]"
                onSubmit={(event) => void submitNewFile(event)}
              >
                <label className="grid gap-1 text-[12px] font-medium text-[var(--ink-secondary)]">
                  <span>{t('workspace.fileName', { defaultValue: 'File name' })}</span>
                  <input
                    autoFocus
                    className="h-8 rounded-lg border border-[var(--border-strong)] bg-[var(--field)] px-2.5 text-[13px] text-[var(--ink)] outline-none focus:border-[var(--brand)]"
                    value={newFileName}
                    onChange={(event) => setNewFileName(event.target.value)}
                    placeholder="notes.md"
                  />
                </label>
                <button type="submit" className="primary-button h-8 px-3 text-[12.5px]" disabled={busy}>
                  {t('workspace.createFile', { defaultValue: 'Create file' })}
                </button>
                <button
                  type="button"
                  className="secondary-button h-8 px-3 text-[12.5px]"
                  disabled={busy}
                  onClick={() => { setShowNewFile(false); setNewFileName('') }}
                >
                  {t('common.cancel')}
                </button>
              </form>
            ) : null}

            <div className="oo-workspace-file-header border-b border-[var(--border)] px-4 py-2 text-[11.5px] font-medium uppercase tracking-[0.04em] text-[var(--ink-muted)]">
              <span>{t('workspace.nameColumn', { defaultValue: 'Name' })}</span>
              <span>{t('workspace.type', { defaultValue: 'Type' })}</span>
              <span>{t('workspace.size', { defaultValue: 'Size' })}</span>
            </div>

            {directoryLoading ? (
              <p className="py-10 text-center text-[13px] text-[var(--ink-muted)]">
                {t('workspace.loadingDirectory', { defaultValue: 'Loading directory…' })}
              </p>
            ) : null}
            {directoryTruncated ? (
              <p className="form-error m-3">
                {t('workspace.directoryTruncated', { defaultValue: 'The Server scan limit was reached. This list may be incomplete.' })}
              </p>
            ) : null}
            {!directoryLoading && entries.length === 0 ? (
              <p className="py-12 text-center text-[13.5px] text-[var(--ink-muted)]">
                {t('workspace.emptyDirectory', { defaultValue: 'This directory is empty.' })}
              </p>
            ) : null}

            <ul className="oo-workspace-file-list m-0 divide-y divide-[var(--border)] list-none p-0" aria-label={t('workspace.fileList', { defaultValue: 'Workspace files' })}>
              {userEntries.map((entry) => (
                <FileEntryRow
                  key={entry.path}
                  entry={entry}
                  isSelected={selectedEntry?.path === entry.path}
                  onSelect={() => void selectEntry(entry)}
                />
              ))}
            </ul>

            {systemEntries.length > 0 ? (
              <details
                className="border-t border-[var(--border)] bg-[var(--sidebar)]/45 px-4 py-3"
                data-testid="agent-system-files"
              >
                <summary className="flex cursor-pointer items-center gap-2 text-[12.5px] font-semibold uppercase tracking-[0.05em] text-[var(--ink-muted)] hover:text-[var(--ink-secondary)]">
                  <Folder className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                  <span>{t('workspace.systemFiles', { defaultValue: 'Agent system files' })}</span>
                  <span className="font-mono tabular-nums">{systemEntries.length}</span>
                </summary>
                <p className="m-0 mt-2 text-[12px] leading-relaxed text-[var(--ink-muted)]">
                  {t('workspace.systemFilesHint', {
                    defaultValue: 'Persona and skill definitions live here.',
                  })}{' '}
                  <Link className="font-medium text-[var(--brand-ink)] hover:underline" to="/memory">
                    {t('workspace.personaLink', { defaultValue: 'Edit persona' })}
                  </Link>
                  {' · '}
                  <Link className="font-medium text-[var(--brand-ink)] hover:underline" to="/plugins">
                    {t('workspace.skillsLink', { defaultValue: 'Open Skills center' })}
                  </Link>
                </p>
                <ul className="m-0 mt-2 divide-y divide-[var(--border)] rounded-xl border border-[var(--border)] bg-[var(--surface)] list-none p-0">
                  {systemEntries.map((entry) => (
                    <FileEntryRow
                      key={entry.path}
                      entry={entry}
                      isSelected={selectedEntry?.path === entry.path}
                      onSelect={() => void selectEntry(entry)}
                    />
                  ))}
                </ul>
              </details>
            ) : null}
          </section>

          {/* Right file inspector & editor */}
          <aside
            ref={detailsRef}
            className="border-t border-[var(--border)] bg-[var(--sidebar)]/55 p-3.5 sm:p-4 lg:border-l lg:border-t-0"
            aria-label={t('workspace.fileDetails', { defaultValue: 'File details' })}
          >
            {!selectedEntry ? (
              <div className="flex h-full min-h-[200px] flex-col items-center justify-center text-center text-[13px] text-[var(--ink-muted)]">
                <FileText className="mb-2.5 h-7 w-7 opacity-40" strokeWidth={1.4} aria-hidden="true" />
                <p className="m-0 max-w-[220px] leading-relaxed">
                  {t('workspace.selectFile', { defaultValue: 'Select a file to view its details.' })}
                </p>
              </div>
            ) : (
              <div className="space-y-4">
                <div className="flex items-start gap-3">
                  <span
                    aria-hidden="true"
                    className="inline-flex h-10 w-10 shrink-0 items-center justify-center rounded-xl border border-[var(--brand-border)] bg-[var(--brand-soft)] text-[var(--brand-ink)]"
                  >
                    {selectedEntry.kind === 'file' ? <FileText className="h-5 w-5" /> : <Folder className="h-5 w-5" />}
                  </span>
                  <div className="min-w-0">
                    <h2 className="m-0 break-words text-[15.5px] font-semibold text-[var(--ink)]">{selectedEntry.name}</h2>
                    <p className="mb-0 mt-0.5 font-mono text-[12px] text-[var(--ink-muted)]">
                      {kindLabel(selectedEntry.kind, t)} · {selectedEntry.kind === 'file' ? formatBytes(selectedEntry.size) : '—'}
                    </p>
                  </div>
                </div>

                <dl className="m-0 space-y-2 rounded-xl border border-[var(--border)] bg-[var(--surface)] p-3 text-[12.5px]">
                  <div className="flex items-center justify-between gap-2">
                    <dt className="text-[var(--ink-muted)]">{t('workspace.type', { defaultValue: 'Type' })}</dt>
                    <dd className="m-0 font-medium text-[var(--ink)]">{kindLabel(selectedEntry.kind, t)}</dd>
                  </div>
                  <div className="flex items-center justify-between gap-2">
                    <dt className="text-[var(--ink-muted)]">{t('workspace.size', { defaultValue: 'Size' })}</dt>
                    <dd className="m-0 font-mono text-[var(--ink)] tabular-nums">
                      {selectedEntry.kind === 'file' ? formatBytes(selectedEntry.size) : '—'}
                    </dd>
                  </div>
                  <div className="flex items-start justify-between gap-2">
                    <dt className="shrink-0 text-[var(--ink-muted)]">{t('workspace.location', { defaultValue: 'Location' })}</dt>
                    <dd className="m-0 break-all text-right font-mono text-[11.5px] text-[var(--ink-secondary)]">
                      <code>{selectedEntry.path}</code>
                    </dd>
                  </div>
                </dl>

                {selectedEntry.kind === 'file' ? (
                  <div className="flex flex-wrap gap-2">
                    <a
                      className="secondary-button h-8 flex-1 px-3 text-[12.5px]"
                      href={fileUrl(selectedEntry.path, selectedLocation?.device ?? 'server')}
                      download
                    >
                      <Download className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>{t('workspace.download', { defaultValue: 'Download file' })}</span>
                    </a>
                    {!isReadOnly ? (
                      <button
                        className="danger-button h-8 px-3 text-[12.5px]"
                        type="button"
                        disabled={busy}
                        onClick={() => {
                          if (pendingFileDelete) void deleteSelectedFile()
                          else setPendingFileDelete(true)
                        }}
                      >
                        <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                        <span>
                          {pendingFileDelete
                            ? t('workspace.confirmDeleteFile', { defaultValue: 'Confirm deletion' })
                            : t('workspace.deleteFile', { defaultValue: 'Delete file' })}
                        </span>
                      </button>
                    ) : null}
                  </div>
                ) : null}

                {selectedEntry.kind === 'file' && !isTextFile(selectedEntry.name) ? (
                  <p className="m-0 rounded-xl border border-[var(--border)] bg-[var(--surface)] p-3 text-[12.5px] leading-relaxed text-[var(--ink-secondary)]">
                    {t('workspace.notText', { defaultValue: 'This file is not opened as text. You can download it instead.' })}
                  </p>
                ) : null}

                {editor ? (
                  <div className="space-y-2.5">
                    <label className="grid gap-1.5 text-[12.5px] font-medium text-[var(--ink-secondary)]">
                      <span>{t('workspace.fileContent', { defaultValue: 'File content' })}</span>
                      <textarea
                        readOnly={isReadOnly}
                        disabled={busy}
                        value={editor.content}
                        onChange={(event) => setEditor({ ...editor, content: event.target.value })}
                        className="min-h-[260px] w-full resize-y rounded-xl border border-[var(--border-strong)] bg-[var(--field)] p-3 font-mono text-[16px] leading-[1.6] text-[var(--ink)] outline-none focus:border-[var(--brand)] focus:ring-3 focus:ring-[var(--brand-soft)] sm:text-[12.5px]"
                      />
                    </label>
                    {!isReadOnly ? (
                      <button
                        className="primary-button h-9 w-full text-[13px]"
                        type="button"
                        disabled={busy}
                        onClick={() => void saveEditor()}
                      >
                        <Save className="h-3.5 w-3.5" aria-hidden="true" />
                        <span>{t('workspace.saveFile', { defaultValue: 'Save file' })}</span>
                      </button>
                    ) : null}
                  </div>
                ) : null}
              </div>
            )}
          </aside>
        </div>

        {/* Shared Workspace ACL & Members Card */}
        {sharedWorkspace?.ref ? (
          <section
            className="mx-3.5 my-4 rounded-2xl border border-[var(--border)] bg-[var(--surface)] p-4 shadow-[var(--shadow-sm)] sm:mx-5 sm:my-5 sm:p-5"
            aria-labelledby="workspace-members-title"
          >
            <div className="flex flex-wrap items-start justify-between gap-4 border-b border-[var(--border)] pb-4">
              <div className="flex items-center gap-2.5">
                <span className="inline-flex h-8 w-8 items-center justify-center rounded-lg bg-[var(--brand-soft)] text-[var(--brand-ink)]">
                  <Shield className="h-4 w-4" aria-hidden="true" />
                </span>
                <div>
                  <h2 id="workspace-members-title" className="m-0 text-[15.5px] font-semibold text-[var(--ink)]">
                    {t('workspace.members', { defaultValue: 'Shared members' })}
                  </h2>
                  <p className="mb-0 mt-0.5 text-[12.5px] text-[var(--ink-secondary)]">
                    <strong className="font-medium text-[var(--ink)]">
                      {t('workspace.ownerLabel', {
                        defaultValue: 'Owner: {{owner}}',
                        owner: sharedWorkspace.owner_name ?? sharedWorkspace.owner_id,
                      })}
                    </strong>{' '}
                    ·{' '}
                    <span>
                      {t('workspace.roleBadge', {
                        defaultValue: 'Your role: {{role}}',
                        role: t(`acl.grantRoles.${sharedWorkspace.role}`),
                      })}
                    </span>
                  </p>
                </div>
              </div>
            </div>

            {sharedWorkspace.can_manage ? (
              <form
                className="mt-4 grid grid-cols-1 items-end gap-3 sm:grid-cols-[minmax(220px,1fr)_160px_auto]"
                onSubmit={(event) => void submitMember(event)}
              >
                <label className="grid gap-1.5 text-[12.5px] font-medium text-[var(--ink)]">
                  <span>{t('workspace.memberEmail', { defaultValue: 'Member email' })}</span>
                  <input
                    type="email"
                    className="h-9 rounded-lg border border-[var(--border-strong)] bg-[var(--field)] px-3 text-[13.5px] font-normal text-[var(--ink)] outline-none focus:border-[var(--brand)]"
                    value={memberEmail}
                    onChange={(event) => setMemberEmail(event.target.value)}
                  />
                </label>
                <label className="grid gap-1.5 text-[12.5px] font-medium text-[var(--ink)]">
                  <span>{t('acl.grantRole', { defaultValue: 'Permission' })}</span>
                  <select
                    className="h-9 rounded-lg border border-[var(--border-strong)] bg-[var(--field)] px-3 text-[13.5px] font-normal text-[var(--ink)] outline-none focus:border-[var(--brand)]"
                    value={memberRole}
                    onChange={(event) => setMemberRole(event.target.value as GrantRole)}
                  >
                    <option value="editor">{t('acl.grantRoles.editor')}</option>
                    <option value="viewer">{t('acl.grantRoles.viewer')}</option>
                  </select>
                </label>
                <button type="submit" className="primary-button h-9" disabled={busy || !memberEmail.trim()}>
                  <UserPlus className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>{t('workspace.addMember', { defaultValue: 'Add member' })}</span>
                </button>
              </form>
            ) : null}

            <ul className="m-0 mt-4 divide-y divide-[var(--border)] list-none p-0">
              {members.map((member) => {
                const isCurrentUser = member.user_id === currentUser.id
                const isPending = pendingMemberRemoval === member.user_id
                const canRemoveOrLeave = (sharedWorkspace.can_manage && member.role !== 'owner')
                  || (isCurrentUser && !sharedWorkspace.can_manage)
                return (
                  <li key={member.user_id} className="flex flex-wrap items-center justify-between gap-3 py-3">
                    <span className="min-w-0">
                      <strong className="block text-[13.5px] font-medium text-[var(--ink)]">{member.name}</strong>
                      <small className="block text-[12.5px] text-[var(--ink-muted)]">
                        {member.email} · {t(`acl.grantRoles.${member.role}`)}
                      </small>
                    </span>
                    {canRemoveOrLeave ? (
                      isPending ? (
                        <span className="flex items-center gap-2">
                          <button type="button" className="danger-button h-8 px-3 text-[12.5px]" disabled={busy} onClick={() => void deleteMember(member)}>
                            {isCurrentUser
                              ? t('workspace.confirmLeave', { defaultValue: 'Confirm leave' })
                              : t('workspace.confirmMemberRemoval', { defaultValue: 'Confirm removal' })}
                          </button>
                          <button type="button" className="secondary-button h-8 px-3 text-[12.5px]" disabled={busy} onClick={() => setPendingMemberRemoval(null)}>
                            {t('common.cancel', { defaultValue: 'Cancel' })}
                          </button>
                        </span>
                      ) : (
                        <button type="button" className="secondary-button h-8 px-3 text-[12.5px]" disabled={busy} onClick={() => setPendingMemberRemoval(member.user_id)}>
                          {isCurrentUser
                            ? t('workspace.leave', { defaultValue: 'Leave Workspace' })
                            : t('workspace.removeMember', { defaultValue: 'Remove {{name}}', name: member.name })}
                        </button>
                      )
                    ) : null}
                  </li>
                )
              })}
            </ul>

            {sharedWorkspace.can_manage ? (
              <div className="mt-6 space-y-6 border-t border-[var(--border)] pt-5">
                <div>
                  <h3 className="mb-3 mt-0 text-[14px] font-semibold text-[var(--ink)]">
                    {t('acl.grantsTitle', { defaultValue: 'Shared access grants' })}
                  </h3>
                  <form
                    className="grid grid-cols-1 items-end gap-3 sm:grid-cols-[minmax(200px,1fr)_160px_auto]"
                    onSubmit={(event) => void submitChannelGrant(event)}
                  >
                    {channelBindings.length > 0 ? (
                      <label className="grid gap-1.5 text-[12.5px] font-medium text-[var(--ink)]">
                        <span>{t('acl.subjectChannel', { defaultValue: 'Channel' })}</span>
                        <select
                          className="h-9 rounded-lg border border-[var(--border-strong)] bg-[var(--field)] px-3 text-[13.5px] font-normal text-[var(--ink)]"
                          value={channelGrantId}
                          onChange={(event) => setChannelGrantId(event.target.value)}
                        >
                          <option value="">{t('acl.selectChannel', { defaultValue: 'Select channel…' })}</option>
                          {channelBindings.map((binding) => (
                            <option key={binding.id} value={binding.id}>
                              {binding.display_name || `${binding.platform}:${binding.chat_id}`}
                            </option>
                          ))}
                        </select>
                      </label>
                    ) : (
                      <label className="grid gap-1.5 text-[12.5px] font-medium text-[var(--ink)]">
                        <span>{t('acl.subjectChannel', { defaultValue: 'Channel binding ID' })}</span>
                        <input
                          className="h-9 rounded-lg border border-[var(--border-strong)] bg-[var(--field)] px-3 text-[13.5px] font-normal text-[var(--ink)]"
                          value={channelGrantId}
                          onChange={(event) => setChannelGrantId(event.target.value)}
                          placeholder={t('acl.subjectIdPlaceholder')}
                        />
                      </label>
                    )}
                    <label className="grid gap-1.5 text-[12.5px] font-medium text-[var(--ink)]">
                      <span>{t('acl.grantRole', { defaultValue: 'Permission' })}</span>
                      <select
                        className="h-9 rounded-lg border border-[var(--border-strong)] bg-[var(--field)] px-3 text-[13.5px] font-normal text-[var(--ink)]"
                        value={channelGrantRole}
                        onChange={(event) => setChannelGrantRole(event.target.value as GrantRole)}
                      >
                        <option value="viewer">{t('acl.grantRoles.viewer')}</option>
                        <option value="editor">{t('acl.grantRoles.editor')}</option>
                      </select>
                    </label>
                    <button type="submit" className="secondary-button h-9" disabled={busy || !channelGrantId.trim()}>
                      {t('acl.addGrant')}
                    </button>
                  </form>

                  {channelGrants.length > 0 ? (
                    <ul className="m-0 mt-3 divide-y divide-[var(--border)] list-none p-0">
                      {channelGrants.map((grant) => (
                        <li key={grant.subject_id} className="flex items-center justify-between gap-3 py-2.5">
                          <span>
                            <strong className="block text-[13.5px] font-medium text-[var(--ink)]">
                              {grant.subject_label ?? grant.subject_id}
                            </strong>
                            <small className="text-[12px] text-[var(--ink-muted)]">
                              {t('acl.subject.channel')} · {t(`acl.grantRoles.${grant.role}`)}
                            </small>
                          </span>
                          <button type="button" className="danger-button h-8 px-3 text-[12.5px]" disabled={busy} onClick={() => void revokeChannelGrant(grant)}>
                            {t('acl.revokeGrant')}
                          </button>
                        </li>
                      ))}
                    </ul>
                  ) : null}
                </div>

                {eligibleTransferTargets.length > 0 ? (
                  <div className="flex flex-wrap items-end gap-3 border-t border-[var(--border)] pt-5">
                    <label className="grid w-full min-w-0 flex-1 gap-1.5 text-[12.5px] font-medium text-[var(--ink)] sm:min-w-[220px]">
                      <span>{t('acl.transferOwner')}</span>
                      <select
                        className="h-9 rounded-lg border border-[var(--border-strong)] bg-[var(--field)] px-3 text-[13.5px] font-normal text-[var(--ink)]"
                        value={transferTargetId}
                        onChange={(event) => setTransferTargetId(event.target.value)}
                      >
                        <option value="">{t('acl.selectEditor')}</option>
                        {eligibleTransferTargets.map((member) => (
                          <option key={member.user_id} value={member.user_id}>{member.name} ({member.email})</option>
                        ))}
                      </select>
                    </label>
                    <button type="button" className="secondary-button h-9" disabled={busy || !transferTargetId} onClick={() => void submitTransfer()}>
                      <ArrowRightLeft className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>{t('acl.confirmTransfer')}</span>
                    </button>
                  </div>
                ) : null}

                <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[color-mix(in_srgb,var(--danger),transparent_72%)] bg-[var(--danger-soft)]/50 p-3.5">
                  {pendingWorkspaceDelete ? (
                    <>
                      <span className="text-[13px] font-medium text-[var(--danger)]">
                        {t('workspace.confirmDeleteWorkspace', { defaultValue: 'Permanently delete this Workspace and all of its files?' })}
                      </span>
                      <div className="flex items-center gap-2">
                        <button type="button" className="danger-button h-8 px-3 text-[12.5px]" disabled={busy} onClick={() => void removeSharedWorkspace()}>
                          {t('workspace.deleteWorkspace', { defaultValue: 'Delete Workspace' })}
                        </button>
                        <button type="button" className="secondary-button h-8 px-3 text-[12.5px]" disabled={busy} onClick={() => setPendingWorkspaceDelete(false)}>
                          {t('common.cancel', { defaultValue: 'Cancel' })}
                        </button>
                      </div>
                    </>
                  ) : (
                    <>
                      <span className="text-[13px] text-[var(--ink-secondary)]">
                        {t('workspace.confirmDeleteWorkspace', { defaultValue: 'Permanently delete this Workspace and all of its files?' })}
                      </span>
                      <button type="button" className="danger-button h-8 px-3 text-[12.5px]" disabled={busy} onClick={() => setPendingWorkspaceDelete(true)}>
                        <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                        <span>{t('workspace.deleteWorkspace', { defaultValue: 'Delete Workspace' })}</span>
                      </button>
                    </>
                  )}
                </div>
              </div>
            ) : null}
          </section>
        ) : null}
      </div>
    </div>
  )
}

function LocationButton({
  location,
  active,
  onSelect,
}: {
  location: Location
  active: boolean
  onSelect: (location: Location) => void
}): ReactNode {
  const { t } = useTranslation()
  const detail = location.workspace?.type === 'personal'
    ? t('workspace.personalUsage', {
        defaultValue: 'Personal · {{used}} / {{quota}}',
        used: formatBytes(location.workspace.bytes_used),
        quota: formatBytes(location.workspace.quota_bytes),
      })
    : location.workspace?.type === 'shared'
      ? t('workspace.sharedUsage', {
          defaultValue: 'Shared · {{used}} / {{quota}}',
          used: formatBytes(location.workspace.bytes_used),
          quota: formatBytes(location.workspace.quota_bytes),
        })
      : location.builtin
        ? t('workspace.builtIn', { defaultValue: 'Built-in' })
        : t('workspace.onlineDevice', { defaultValue: 'Device · Online' })

  const Icon = location.builtin
    ? Sparkles
    : location.device !== 'server'
      ? Laptop
      : location.workspace?.type === 'shared'
        ? Users
        : HardDrive

  return (
    <button
      aria-pressed={active}
      className={cn(
        'flex max-w-[220px] shrink-0 items-center gap-2.5 rounded-xl px-2.5 py-2 text-left transition-colors lg:w-full lg:max-w-none',
        active
          ? 'active bg-[var(--surface)] text-[var(--ink)] shadow-[var(--shadow-sm)] ring-1 ring-[var(--border)]'
          : 'text-[var(--ink-secondary)] hover:bg-[var(--surface-hover)] hover:text-[var(--ink)]',
      )}
      type="button"
      onClick={() => onSelect(location)}
    >
      <span
        aria-hidden="true"
        className={cn(
          'inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-lg border',
          active
            ? 'border-[var(--brand-border)] bg-[var(--brand-soft)] text-[var(--brand-ink)]'
            : 'border-[var(--border)] bg-[var(--surface)] text-[var(--ink-muted)]',
        )}
      >
        <Icon className="h-3.5 w-3.5" aria-hidden="true" />
      </span>
      <span className="min-w-0 flex-1 leading-tight">
        <strong className="block truncate text-[13px] font-medium text-[var(--ink)]">{locationName(location, t)}</strong>
        <small className="mt-0.5 block truncate text-[11.5px] text-[var(--ink-muted)]">{detail}</small>
      </span>
    </button>
  )
}

function specialEntry(entry: ListDirEntry, t: TFunction): SpecialEntry | null {
  if (entry.name === 'SOUL.md' && entry.kind === 'file') return { kind: 'soul', tag: t('workspace.specialSoul', { defaultValue: 'Agent identity' }) }
  if (entry.name === 'skills' && entry.kind === 'directory') return { kind: 'skills', tag: t('workspace.specialSkills', { defaultValue: 'Skills' }) }
  if (entry.name === '.attachments' && entry.kind === 'directory') return { kind: 'attachments', tag: t('workspace.specialAttachments', { defaultValue: 'Attachments' }) }
  if (entry.name === 'SKILL.md' && entry.kind === 'file') return { kind: 'skill-definition', tag: t('workspace.specialSkillDefinition', { defaultValue: 'Skill definition' }) }
  return null
}

function isAgentSystemEntry(entry: ListDirEntry): boolean {
  return (entry.name === 'SOUL.md' && entry.kind === 'file')
    || (entry.name === 'skills' && entry.kind === 'directory')
}

function FileEntryRow({
  entry,
  isSelected,
  onSelect,
}: {
  entry: ListDirEntry
  isSelected: boolean
  onSelect: () => void
}): ReactNode {
  const { t } = useTranslation()
  const special = specialEntry(entry, t)
  const entryType = kindLabel(entry.kind, t)
  const entrySize = entry.kind === 'file' ? formatBytes(entry.size) : '—'
  const accessibleName = [
    entry.name,
    special?.tag,
    `${t('workspace.type', { defaultValue: 'Type' })}: ${entryType}`,
    `${t('workspace.size', { defaultValue: 'Size' })}: ${entrySize}`,
  ].filter(Boolean).join(', ')
  return (
    <li data-special={special?.kind}>
      <button
        type="button"
        aria-label={accessibleName}
        aria-pressed={entry.kind === 'file' ? isSelected : undefined}
        className={cn(
          'w-full items-center px-4 py-2.5 text-left transition-colors disabled:cursor-default disabled:opacity-60',
          isSelected
            ? 'selected bg-[var(--brand-soft)]'
            : 'hover:bg-[var(--sidebar)]/80',
        )}
        disabled={!['file', 'directory'].includes(entry.kind)}
        onClick={onSelect}
      >
        <span
          aria-hidden="true"
          className={cn(
            'oo-workspace-file-icon inline-flex h-7 w-7 items-center justify-center rounded-lg border',
            entry.kind,
            entry.kind === 'directory'
              ? 'border-[var(--brand-border)] bg-[var(--brand-soft)] text-[var(--brand-ink)]'
              : 'border-[var(--border)] bg-[var(--surface)] text-[var(--ink-muted)]',
          )}
        >
          {entry.kind === 'directory' ? (
            <Folder className="h-3.5 w-3.5" aria-hidden="true" />
          ) : (
            <FileText className="h-3.5 w-3.5" aria-hidden="true" />
          )}
        </span>
        <span className="flex min-w-0 items-center gap-2">
          <span className="truncate text-[13.5px] font-medium text-[var(--ink)]">{entry.name}</span>
          {special ? (
            <span className="shrink-0 rounded-full border border-[var(--brand-border)] bg-[var(--brand-soft)] px-2 py-0.5 text-[11px] font-medium text-[var(--brand-ink)]">
              {special.tag}
            </span>
          ) : null}
        </span>
        <span className="oo-workspace-file-kind text-right text-[12.5px] text-[var(--ink-muted)]">{entryType}</span>
        <span className="oo-workspace-file-size text-right font-mono text-[12px] text-[var(--ink-muted)] tabular-nums">{entrySize}</span>
      </button>
    </li>
  )
}

function isTextFile(name: string): boolean {
  const extension = name.includes('.') ? name.split('.').pop()?.toLowerCase() : undefined
  return extension ? TEXT_EXTENSIONS.has(extension) : false
}

function parentPath(path: string, root: string): string {
  if (path === root) return root
  const separator = path.lastIndexOf('/')
  if (separator < 0) return root
  const parent = path.slice(0, separator)
  return parent.length < root.length ? root : parent
}

function safeFilename(name: string): string {
  const safe = Array.from(name, (character) => {
    const code = character.charCodeAt(0)
    return character === '/' || character === '\\' || code < 32 || code === 127 ? '_' : character
  }).join('').trim()
  return safe && safe !== '.' && safe !== '..' ? safe : 'upload'
}

function workspaceLocation(workspace: Workspace): Location {
  return {
    key: `workspace:${workspace.id}`,
    name: workspace.name,
    device: 'server',
    root: workspace.type === 'shared' && workspace.ref ? `/${workspace.ref}` : '.',
    workspace,
  }
}

function builtinSkillsLocation(): Location {
  return { key: 'builtin-skills', name: 'Built-in skills', device: 'server', root: '/builtin/skills', builtin: true }
}

function deviceLocation(device: Device): Location {
  return {
    key: `device:${device.id}`,
    name: device.name,
    device: device.name,
    root: '.',
    deviceObj: device,
  }
}

function kindLabel(kind: ListDirEntry['kind'], t: TFunction): string {
  if (kind === 'file') return t('workspace.kindFile', { defaultValue: 'File' })
  if (kind === 'directory') return t('workspace.kindDirectory', { defaultValue: 'Folder' })
  if (kind === 'symlink') return t('workspace.kindSymlink', { defaultValue: 'Symbolic link' })
  return t('workspace.kindOther', { defaultValue: 'Other' })
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MiB`
}

function locationName(location: Location, t: TFunction): string {
  return location.builtin ? t('workspace.builtInSkills', { defaultValue: 'Built-in skills' }) : location.name
}

function errorMessage(caught: unknown): string {
  if (caught instanceof ApiError) {
    if (caught.code === 'tool_device_unreachable') {
      return withApiCode(caught, i18n.t('workspace.deviceUnreachable', {
        defaultValue: 'This device is unreachable. Make sure its Client is online and try again.',
      }))
    }
    if (caught.code === 'workspace_soft_locked') {
      return withApiCode(caught, i18n.t('workspace.softLocked', {
        defaultValue: 'This Workspace is over quota. Delete files before writing more data.',
      }))
    }
    return withApiCode(caught, caught.message)
  }
  return caught instanceof Error
    ? caught.message
    : i18n.t('workspace.requestFailed', { defaultValue: 'Request failed. Try again.' })
}

function withApiCode(error: ApiError, message: string): string {
  return message.includes(error.code) ? message : `${message} (${error.code})`
}

function textPreviewTooLarge(): string {
  return i18n.t('workspace.previewTooLarge', {
    defaultValue: 'This file exceeds the 1 MiB text preview limit. You can still download it.',
  })
}
