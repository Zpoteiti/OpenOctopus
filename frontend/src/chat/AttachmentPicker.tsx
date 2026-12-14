import { ArrowLeft, FileText, Folder, Laptop, Server, X } from 'lucide-react'
import { useEffect, useRef, useState, type ReactNode } from 'react'
import { useTranslation } from 'react-i18next'

import type { Device } from '../api/types'
import { cn } from '../ui/cn'
import {
  listDirectory,
  listWorkspaces,
  type ListDirEntry,
  type Workspace,
} from '../workspace/api'
import type { MessageAttachmentRef } from './chatApi'

export type AttachmentPickerSource =
  | { kind: 'server' }
  | { kind: 'device'; device: Device }

interface PickerLocation {
  key: string
  name: string
  device: string
  root: string
  deviceId?: string
}

export function AttachmentPicker({
  source,
  onSelect,
  onClose,
}: {
  source: AttachmentPickerSource
  onSelect: (attachment: MessageAttachmentRef) => void
  onClose: () => void
}): ReactNode {
  const { t } = useTranslation()
  const initialDeviceLocation = source.kind === 'device' ? deviceLocation(source.device) : null
  const [locations, setLocations] = useState<PickerLocation[]>(initialDeviceLocation ? [initialDeviceLocation] : [])
  const [selectedLocation, setSelectedLocation] = useState<PickerLocation | null>(initialDeviceLocation)
  const [currentPath, setCurrentPath] = useState('.')
  const [entries, setEntries] = useState<ListDirEntry[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const directoryRequest = useRef(0)

  useEffect(() => {
    let active = true
    const request = ++directoryRequest.current
    const current = (): boolean => active && request === directoryRequest.current
    if (source.kind === 'device') {
      void listDirectory('.', source.device.name, source.device.id)
        .then((page) => {
          if (current()) setEntries(page.items)
        })
        .catch((caught: unknown) => {
          if (current()) setError(errorMessage(caught))
        })
        .finally(() => {
          if (current()) setLoading(false)
        })
      return () => {
        active = false
        if (directoryRequest.current === request) directoryRequest.current += 1
      }
    }
    void listWorkspaces()
      .then(async (page) => {
        if (!current()) return
        const nextLocations = page.items.map(workspaceLocation)
        const initial = page.items.find((workspace) => workspace.type === 'personal') ?? page.items[0]
        const initialLocation = initial ? workspaceLocation(initial) : null
        setLocations(nextLocations)
        setSelectedLocation(initialLocation)
        if (!initialLocation) {
          setLoading(false)
          return
        }
        setCurrentPath(initialLocation.root)
        const directory = await listDirectory(
          initialLocation.root,
          initialLocation.device,
          initialLocation.deviceId,
        )
        if (current()) setEntries(directory.items)
      })
      .catch((caught: unknown) => {
        if (!current()) return
        setError(errorMessage(caught))
        setLoading(false)
      })
      .finally(() => {
        if (current()) setLoading(false)
      })
    return () => {
      active = false
      if (directoryRequest.current === request) directoryRequest.current += 1
    }
  }, [source])

  async function activateLocation(location: PickerLocation): Promise<void> {
    const request = ++directoryRequest.current
    setSelectedLocation(location)
    setCurrentPath(location.root)
    setEntries([])
    setLoading(true)
    setError(null)
    try {
      const page = await listDirectory(location.root, location.device, location.deviceId)
      if (request !== directoryRequest.current) return
      setEntries(page.items)
    } catch (caught) {
      if (request !== directoryRequest.current) return
      setError(errorMessage(caught))
    } finally {
      if (request === directoryRequest.current) setLoading(false)
    }
  }

  async function openDirectory(path: string): Promise<void> {
    if (!selectedLocation) return
    const request = ++directoryRequest.current
    setLoading(true)
    setError(null)
    try {
      const page = await listDirectory(path, selectedLocation.device, selectedLocation.deviceId)
      if (request !== directoryRequest.current) return
      setEntries(page.items)
      setCurrentPath(path)
    } catch (caught) {
      if (request !== directoryRequest.current) return
      setError(errorMessage(caught))
    } finally {
      if (request === directoryRequest.current) setLoading(false)
    }
  }

  function selectFile(entry: ListDirEntry): void {
    if (!selectedLocation || entry.kind !== 'file') return
    onSelect(selectedLocation.deviceId
      ? {
          openoctopus_device: selectedLocation.device,
          device_id: selectedLocation.deviceId,
          path: entry.path,
        }
      : { openoctopus_device: 'server', path: entry.path })
  }

  return (
    <div
      className="chat-attachment-backdrop fixed inset-0 z-40 flex items-center justify-center bg-black/35 p-2.5 backdrop-blur-[2px] sm:p-6"
      role="presentation"
    >
      <section
        aria-label={t('chat.chooseExistingAttachment', { defaultValue: 'Choose an existing file' })}
        aria-modal="true"
        className="chat-attachment-picker flex max-h-[min(660px,88dvh)] w-full max-w-[780px] flex-col overflow-hidden rounded-2xl border border-[var(--border-strong)] bg-[var(--surface)] shadow-[var(--shadow-lg)]"
        onKeyDown={(event) => {
          if (event.key !== 'Escape') return
          event.preventDefault()
          onClose()
        }}
        role="dialog"
      >
        <header className="flex shrink-0 items-center justify-between gap-3 border-b border-[var(--border)] px-3.5 py-3 sm:px-5 sm:py-3.5">
          <div className="flex items-center gap-2.5">
            {source.kind === 'server' ? (
              <Server className="h-4 w-4 text-[var(--brand-ink)]" aria-hidden="true" />
            ) : (
              <Laptop className="h-4 w-4 text-[var(--brand-ink)]" aria-hidden="true" />
            )}
            <strong className="text-[14.5px] font-semibold text-[var(--ink)]">
              {source.kind === 'server'
                ? t('chat.serverWorkspaces', { defaultValue: 'Server Workspaces' })
                : source.device.name}
            </strong>
          </div>
          <button
            autoFocus
            type="button"
            className="inline-flex items-center gap-1 rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2.5 py-1.5 text-[12.5px] font-medium text-[var(--ink-secondary)] hover:bg-[var(--surface-subtle)] hover:text-[var(--ink)]"
            onClick={onClose}
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
            <span>{t('common.close', { defaultValue: 'Close' })}</span>
          </button>
        </header>

        <div
          className={cn(
            'chat-attachment-picker-body grid min-h-0 flex-1 overflow-hidden',
            source.kind === 'device'
              ? 'chat-attachment-picker-body-device grid-cols-1'
              : 'grid-cols-1 sm:grid-cols-[200px_minmax(0,1fr)]',
          )}
        >
          {source.kind === 'server' ? (
            <nav
              aria-label={t('workspace.locations', { defaultValue: 'Workspace locations' })}
              className="flex gap-1 overflow-x-auto border-b border-[var(--border)] bg-[var(--sidebar)] p-2.5 sm:flex-col sm:overflow-y-auto sm:border-b-0 sm:border-r"
            >
              {locations.map((location) => {
                const active = location.key === selectedLocation?.key
                return (
                  <button
                    aria-pressed={active}
                    key={location.key}
                    type="button"
                    className={cn(
                      'shrink-0 rounded-lg px-3 py-2 text-left text-[13px] font-medium transition-colors',
                      active
                        ? 'bg-[var(--surface)] text-[var(--ink)] shadow-[var(--shadow-sm)] ring-1 ring-[var(--border)]'
                        : 'text-[var(--ink-secondary)] hover:bg-[var(--surface-hover)] hover:text-[var(--ink)]',
                    )}
                    onClick={() => void activateLocation(location)}
                  >
                    {location.name}
                  </button>
                )
              })}
            </nav>
          ) : null}

          <div className="chat-attachment-picker-files flex min-h-0 min-w-0 flex-col overflow-y-auto p-3 sm:p-4">
            <div className="chat-attachment-picker-toolbar mb-3 flex items-center gap-2.5">
              <button
                type="button"
                className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-strong)] bg-[var(--surface)] px-2.5 py-1.5 text-[12.5px] font-medium text-[var(--ink)] hover:bg-[var(--surface-subtle)] disabled:opacity-45"
                disabled={!selectedLocation || currentPath === selectedLocation.root || loading}
                onClick={() => void openDirectory(parentPath(currentPath, selectedLocation?.root ?? '.'))}
              >
                <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{t('workspace.up', { defaultValue: 'Up' })}</span>
              </button>
              <code className="min-w-0 flex-1 truncate rounded-lg bg-[var(--sidebar)] px-2.5 py-1 text-[12.5px] text-[var(--ink-secondary)]">
                {currentPath}
              </code>
            </div>

            {error ? <p className="form-error mb-3" role="alert">{error}</p> : null}
            {loading ? <p className="py-8 text-center text-[13px] text-[var(--ink-muted)]">{t('common.loading', { defaultValue: 'Loading…' })}</p> : null}
            {!loading && !entries.length ? (
              <p className="py-8 text-center text-[13px] text-[var(--ink-muted)]">
                {t('workspace.emptyDirectory', { defaultValue: 'This directory is empty.' })}
              </p>
            ) : null}

            <ul className="m-0 divide-y divide-[var(--border)] list-none p-0">
              {entries.filter((entry) => entry.kind === 'file' || entry.kind === 'directory').map((entry) => (
                <li key={entry.path}>
                  <button
                    type="button"
                    className="grid w-full grid-cols-[auto_minmax(0,1fr)_auto] items-center gap-3 rounded-lg px-2.5 py-2.5 text-left text-[13.5px] transition-colors hover:bg-[var(--surface-subtle)]"
                    onClick={() => entry.kind === 'directory'
                      ? void openDirectory(entry.path)
                      : selectFile(entry)}
                  >
                    {entry.kind === 'directory' ? (
                      <Folder className="h-4 w-4 text-[var(--brand-ink)]" aria-hidden="true" />
                    ) : (
                      <FileText className="h-4 w-4 text-[var(--ink-muted)]" aria-hidden="true" />
                    )}
                    <span className="truncate font-medium text-[var(--ink)]">{entry.name}</span>
                    <small className="text-[12px] text-[var(--ink-muted)]">
                      {entry.kind === 'directory'
                        ? t('workspace.kindDirectory', { defaultValue: 'Folder' })
                        : t('workspace.kindFile', { defaultValue: 'File' })}
                    </small>
                  </button>
                </li>
              ))}
            </ul>
          </div>
        </div>
      </section>
    </div>
  )
}

function workspaceLocation(workspace: Workspace): PickerLocation {
  return {
    key: `workspace:${workspace.id}`,
    name: workspace.name,
    device: 'server',
    root: workspace.type === 'shared' && workspace.ref ? `/${workspace.ref}` : '.',
  }
}

function deviceLocation(device: Device): PickerLocation {
  return {
    key: `device:${device.id}`,
    name: device.name,
    device: device.name,
    deviceId: device.id,
    root: '.',
  }
}

function parentPath(path: string, root: string): string {
  if (path === root) return root
  const separator = path.lastIndexOf('/')
  if (separator < 0) return root
  const parent = path.slice(0, separator)
  return parent.length < root.length ? root : parent
}

function errorMessage(caught: unknown): string {
  return caught instanceof Error ? caught.message : 'Request failed'
}
