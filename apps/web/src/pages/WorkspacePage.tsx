/**
 * Workspace page (v2.1) — a 3-pane explorer:
 *
 * 1. **Tree**: workspaces grouped Personal / Shared with me / Org · {name}
 *    (sorted by owner), plus an inline "+ New" creation form. Graceful
 *    fallback to the team's cloud files when `listWorkspaces` is empty or
 *    unmocked; paired devices remain browsable.
 * 2. **Folder & file explorer**: breadcrumb trail, Upload + "+ New file"
 *    (viewer role disables write actions), a Name / Size / Modified table
 *    where folders drill in and files select for preview.
 * 3. **Rich preview + bottom-right fullscreen**: markdown (md/xlsx/docx/pptx/
 *    csv rendered via renderMarkdown with a Raw toggle), authenticated PDF /
 *    image blobs (object URLs revoked on cleanup), monospace text and binary
 *    metadata — each with Download, plus a native <dialog> fullscreen mode
 *    (Esc closes).
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { IconUpload } from "../components/Icons";
import { ModalDialog } from "../components/ModalDialog";
import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import { renderMarkdown } from "../lib/markdown";
import type {
  Device,
  FileEntry,
  ResourceShare,
  WorkspaceFilePreview,
  WorkspaceItem,
} from "../lib/types";
import { useTeams } from "../state/teams";

type Mode =
  | { kind: "workspace"; workspace: WorkspaceItem }
  | { kind: "device"; device: Device };

function joinPath(base: string, name: string): string {
  return base ? `${base}/${name}` : name;
}

function formatSize(size: number): string {
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

export function WorkspacePage() {
  const { t } = useI18n();
  const { activeTeam, teams } = useTeams();
  const orgTeams = useMemo(() => teams.filter((team) => !team.is_personal), [teams]);

  const [workspaces, setWorkspaces] = useState<WorkspaceItem[] | null>(null);
  const [devices, setDevices] = useState<Device[]>([]);
  const [mode, setMode] = useState<Mode | null>(null);

  const [path, setPath] = useState("");
  const [entries, setEntries] = useState<FileEntry[]>([]);
  const [loading, setLoading] = useState(false);

  const [selectedFile, setSelectedFile] = useState<string | null>(null);
  const [preview, setPreview] = useState<WorkspaceFilePreview | null>(null);
  const [blobUrl, setBlobUrl] = useState<string | null>(null);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [showRaw, setShowRaw] = useState(false);
  const [fullscreen, setFullscreen] = useState(false);

  const [showNewWorkspace, setShowNewWorkspace] = useState(false);
  const [newWorkspaceName, setNewWorkspaceName] = useState("");
  const [showNewFile, setShowNewFile] = useState(false);
  const [newFileName, setNewFileName] = useState("");
  const [showNewFolder, setShowNewFolder] = useState(false);
  const [newFolderName, setNewFolderName] = useState("");
  const [dragOver, setDragOver] = useState(false);
  const [clipboard, setClipboard] = useState<{
    mode: "copy" | "cut";
    workspaceId: string;
    path: string;
    name: string;
    isDir: boolean;
  } | null>(null);
  const [contextMenu, setContextMenu] = useState<{
    x: number;
    y: number;
    entry: FileEntry | null;
  } | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Owner-only workspace Share / Transfer / Delete modals
  const [shareOpen, setShareOpen] = useState(false);
  const [shares, setShares] = useState<ResourceShare[]>([]);
  const [shareGranteeType, setShareGranteeType] = useState<"user" | "org">("user");
  const [shareEmail, setShareEmail] = useState("");
  const [shareOrgId, setShareOrgId] = useState("");
  const [shareRole, setShareRole] = useState<"viewer" | "editor">("viewer");
  const [transferOpen, setTransferOpen] = useState(false);
  const [transferEmail, setTransferEmail] = useState("");
  const [deleteWsOpen, setDeleteWsOpen] = useState(false);
  const [searchFilter, setSearchFilter] = useState("");
  const [miniChatOpen, setMiniChatOpen] = useState(false);
  const [miniChatInput, setMiniChatInput] = useState("");
  const [miniChatSending, setMiniChatSending] = useState(false);
  const [miniChatLog, setMiniChatLog] = useState<
    Array<{ id: string; role: "user" | "assistant"; text: string }>
  >([]);

  const uploadInputRef = useRef<HTMLInputElement | null>(null);
  const fullscreenRef = useRef<HTMLDialogElement | null>(null);
  const blobUrlRef = useRef<string | null>(null);

  // -- data loading --------------------------------------------------------------
  const loadWorkspaces = useCallback(async () => {
    try {
      const list = await api.listWorkspaces();
      if (Array.isArray(list) && list.length > 0) {
        setWorkspaces(list);
        setMode((current) => {
          if (current !== null) return current;
          const preferred =
            list.find((ws) => ws.is_default && ws.org_id === null) ??
            list.find((ws) => ws.org_id === null) ??
            list[0];
          return preferred ? { kind: "workspace", workspace: preferred } : null;
        });
      } else {
        setWorkspaces([]);
      }
    } catch {
      setWorkspaces([]);
    }
  }, []);

  const loadDevices = useCallback(async () => {
    if (!activeTeam) return;
    try {
      const list = await api.listDevices(activeTeam.id);
      setDevices(Array.isArray(list) ? list : []);
    } catch {
      setDevices([]);
    }
  }, [activeTeam]);

  useEffect(() => {
    void loadWorkspaces();
    void loadDevices();
  }, [loadWorkspaces, loadDevices]);

  // Revoke any outstanding object URL on unmount.
  useEffect(() => {
    return () => {
      if (blobUrlRef.current) URL.revokeObjectURL(blobUrlRef.current);
    };
  }, []);

  const setBlob = useCallback((url: string | null) => {
    if (blobUrlRef.current && blobUrlRef.current !== url) {
      URL.revokeObjectURL(blobUrlRef.current);
    }
    blobUrlRef.current = url;
    setBlobUrl(url);
  }, []);

  const loadEntries = useCallback(async () => {
    if (!mode) return;
    setLoading(true);
    try {
      if (mode.kind === "workspace") {
        const result = await api.listWorkspaceFiles(mode.workspace.id, path);
        const list = Array.isArray(result) ? result : (result?.entries ?? []);
        setEntries(list);
      } else {
        if (!activeTeam) return;
        const listing = await api.listDeviceFiles(activeTeam.id, mode.device.id, path);
        setEntries(listing.entries ?? []);
      }
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setEntries([]);
    } finally {
      // The loading flag ALWAYS clears — never stuck on "Loading…".
      setLoading(false);
    }
  }, [mode, path, activeTeam]);

  useEffect(() => {
    void loadEntries();
    setSelectedFile(null);
    setPreview(null);
    setPreviewError(null);
    setBlob(null);
  }, [loadEntries, setBlob]);

  // -- tree grouping ---------------------------------------------------------------
  const groups = useMemo(() => {
    const personal: WorkspaceItem[] = [];
    const shared: WorkspaceItem[] = [];
    const orgBuckets = new Map<string, WorkspaceItem[]>();
    for (const workspace of workspaces ?? []) {
      const category =
        workspace.category ?? (workspace.org_id ? "org" : "personal");
      if (category === "personal") {
        personal.push(workspace);
      } else if (category === "shared") {
        shared.push(workspace);
      } else {
        const key = workspace.org_name ?? workspace.org_id ?? "Org";
        orgBuckets.set(key, [...(orgBuckets.get(key) ?? []), workspace]);
      }
    }
    shared.sort((a, b) => (a.owner_name ?? "").localeCompare(b.owner_name ?? ""));
    return { personal, shared, orgs: [...orgBuckets.entries()] };
  }, [workspaces]);

  const readonly =
    mode?.kind === "workspace" && mode.workspace.effective_role === "viewer";
  const isWorkspaceOwner =
    mode?.kind === "workspace" && mode.workspace.effective_role === "owner";
  const filteredEntries = useMemo(() => {
    const q = searchFilter.trim().toLowerCase();
    if (!q) return entries;
    return entries.filter((entry) => entry.path.toLowerCase().includes(q));
  }, [entries, searchFilter]);

  const sendMiniChat = useCallback(async () => {
    const prompt = miniChatInput.trim();
    if (!prompt || !activeTeam || miniChatSending) return;
    setMiniChatSending(true);
    setMiniChatInput("");
    const wsLabel =
      mode?.kind === "workspace"
        ? mode.workspace.name
        : mode?.kind === "device"
          ? mode.device.name
          : "workspace";
    const ctxParts = [`[Workspace: ${wsLabel}]`];
    if (path) ctxParts.push(`[Folder: /${path}]`);
    if (selectedFile) ctxParts.push(`[File: ${selectedFile}]`);
    const fullContent = `${ctxParts.join(" ")}\n${prompt}`;
    setMiniChatLog((prev) => [
      ...prev,
      { id: `u-${Date.now()}`, role: "user", text: prompt },
    ]);
    try {
      const sessions = await api.listSessions(activeTeam.id);
      const targetSession = Array.isArray(sessions) && sessions.length > 0 ? sessions[0] : null;
      if (!targetSession) {
        setMiniChatLog((prev) => [
          ...prev,
          {
            id: `a-${Date.now()}`,
            role: "assistant",
            text: "No active chat session yet — open Chat to start a conversation.",
          },
        ]);
      } else {
        await api.postMessage(activeTeam.id, targetSession.id, fullContent);
        setMiniChatLog((prev) => [
          ...prev,
          {
            id: `a-${Date.now()}`,
            role: "assistant",
            text: "Sent to OvO with current workspace context. Open Chat to follow live progress, or refresh files when done.",
          },
        ]);
      }
    } catch (err) {
      setMiniChatLog((prev) => [
        ...prev,
        {
          id: `e-${Date.now()}`,
          role: "assistant",
          text: err instanceof Error ? err.message : String(err),
        },
      ]);
    } finally {
      setMiniChatSending(false);
    }
  }, [activeTeam, miniChatInput, miniChatSending, mode, path, selectedFile]);

  const openShareModal = useCallback(async () => {
    if (mode?.kind !== "workspace") return;
    setError(null);
    setShareOpen(true);
    setShareEmail("");
    if (!shareOrgId && orgTeams[0]) setShareOrgId(orgTeams[0].id);
    try {
      const list = await api.listWorkspaceShares(mode.workspace.id);
      setShares(Array.isArray(list) ? list : []);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [mode, orgTeams, shareOrgId]);

  const submitShare = useCallback(async () => {
    if (mode?.kind !== "workspace") return;
    try {
      const body =
        shareGranteeType === "user"
          ? { grantee_type: "user", grantee_email: shareEmail.trim(), role: shareRole }
          : { grantee_type: "org", grantee_id: shareOrgId, role: shareRole };
      await api.shareWorkspace(mode.workspace.id, body);
      setShareEmail("");
      const list = await api.listWorkspaceShares(mode.workspace.id);
      setShares(Array.isArray(list) ? list : []);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [mode, shareEmail, shareGranteeType, shareOrgId, shareRole]);

  const revokeShare = useCallback(
    async (shareId: string) => {
      if (mode?.kind !== "workspace") return;
      try {
        await api.deleteWorkspaceShare(mode.workspace.id, shareId);
        const list = await api.listWorkspaceShares(mode.workspace.id);
        setShares(Array.isArray(list) ? list : []);
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      }
    },
    [mode],
  );

  const submitTransfer = useCallback(async () => {
    if (mode?.kind !== "workspace" || !transferEmail.trim()) return;
    try {
      await api.transferWorkspace(mode.workspace.id, {
        new_owner_email: transferEmail.trim(),
      });
      setTransferEmail("");
      setTransferOpen(false);
      const list = await api.listWorkspaces();
      setWorkspaces(Array.isArray(list) ? list : []);
      const updated = (Array.isArray(list) ? list : []).find((w) => w.id === mode.workspace.id);
      if (updated) setMode({ kind: "workspace", workspace: updated });
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [mode, transferEmail]);

  const submitDeleteWorkspace = useCallback(async () => {
    if (mode?.kind !== "workspace") return;
    const targetId = mode.workspace.id;
    try {
      await api.deleteWorkspace(targetId);
      setDeleteWsOpen(false);
      const list = await api.listWorkspaces();
      const nextList = Array.isArray(list) ? list : [];
      setWorkspaces(nextList);
      const fallback = nextList.find((w) => w.id !== targetId) ?? null;
      setMode(fallback ? { kind: "workspace", workspace: fallback } : null);
      setPath("");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [mode]);

  // -- file operations --------------------------------------------------------------
  const openFile = useCallback(
    async (entryPath: string) => {
      setSelectedFile(entryPath);
      setPreviewError(null);
      setShowRaw(false);
      setBlob(null);
      try {
        let result: WorkspaceFilePreview | null = null;
        if (mode?.kind === "workspace") {
          result = await api.previewWorkspaceFile(mode.workspace.id, entryPath);
        } else if (mode?.kind === "device" && activeTeam) {
          const read = await api.readDeviceFile(activeTeam.id, mode.device.id, entryPath);
          result = {
            kind: read.content === null ? "binary" : "text",
            filename: entryPath,
            content_type: null,
            size_bytes: null,
            raw_text: read.content ?? null,
            raw_url: null,
          };
        }
        if (!result) return;
        setPreview(result);
        if ((result.kind === "pdf" || result.kind === "image") && result.raw_url) {
          // Authenticated blob download — <img>/<iframe> cannot carry Bearer.
          const blob = await api.fetchAuthorizedBlob(result.raw_url);
          setBlob(URL.createObjectURL(blob));
        }
      } catch (err) {
        setPreviewError(err instanceof Error ? err.message : t("workspace.previewFailed"));
      }
    },
    [mode, activeTeam, setBlob, t],
  );

  const writeCurrent = useCallback(
    async (name: string, content: string) => {
      if (mode?.kind === "workspace") {
        await api.writeWorkspaceFile(mode.workspace.id, joinPath(path, name), content);
      } else if (mode?.kind === "device" && activeTeam) {
        await api.writeDeviceFile(activeTeam.id, mode.device.id, joinPath(path, name), content);
      }
      setStatusMessage(t("workspace.saved"));
      window.setTimeout(() => setStatusMessage(null), 2000);
      await loadEntries();
    },
    [mode, path, activeTeam, loadEntries, t],
  );

  const onUploadPicked = useCallback(
    async (event: React.ChangeEvent<HTMLInputElement>) => {
      const files = Array.from(event.target.files ?? []);
      event.target.value = "";
      if (!mode || files.length === 0) return;
      setError(null);
      try {
        for (const file of files) {
          if (mode.kind === "workspace") {
            await api.uploadWorkspaceFile(mode.workspace.id, file, path);
          } else {
            const content = await file.text();
            await writeCurrent(file.name, content);
          }
        }
        await loadEntries();
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      }
    },
    [mode, path, writeCurrent, loadEntries],
  );

  const createFile = useCallback(async () => {
    const name = newFileName.trim();
    if (!name) return;
    setError(null);
    try {
      await writeCurrent(name, "");
      setNewFileName("");
      setShowNewFile(false);
      await openFile(joinPath(path, name));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [newFileName, writeCurrent, openFile, path]);

  const deleteEntry = useCallback(
    async (entry: FileEntry) => {
      try {
        if (mode?.kind === "workspace") {
          await api.deleteWorkspaceFile(mode.workspace.id, entry.path);
        } else if (mode?.kind === "device" && activeTeam) {
          await api.deleteDeviceFile(activeTeam.id, mode.device.id, entry.path);
        }
        await loadEntries();
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      }
    },
    [mode, activeTeam, loadEntries],
  );

  const createFolder = useCallback(async () => {
    const name = newFolderName.trim();
    if (!name || mode?.kind !== "workspace") return;
    setError(null);
    try {
      await api.mkdirWorkspace(mode.workspace.id, joinPath(path, name));
      setNewFolderName("");
      setShowNewFolder(false);
      await loadEntries();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [newFolderName, mode, path, loadEntries]);

  const uploadDroppedFiles = useCallback(
    async (files: File[]) => {
      if (!mode || readonly || files.length === 0) return;
      setError(null);
      try {
        for (const file of files) {
          if (mode.kind === "workspace") {
            await api.uploadWorkspaceFile(mode.workspace.id, file, path);
          } else {
            const content = await file.text();
            await writeCurrent(file.name, content);
          }
        }
        await loadEntries();
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      }
    },
    [mode, readonly, path, writeCurrent, loadEntries],
  );

  const renameEntry = useCallback(
    async (entry: FileEntry) => {
      if (mode?.kind !== "workspace" || readonly) return;
      const fullPath = entry.path.includes("/") ? entry.path : joinPath(path, entry.path);
      const currentName = fullPath.split("/").pop() ?? fullPath;
      const nextName = window.prompt(t("workspace.renamePrompt"), currentName)?.trim();
      if (!nextName || nextName === currentName) return;
      const parent = fullPath.includes("/") ? fullPath.slice(0, fullPath.lastIndexOf("/")) : "";
      const dest = joinPath(parent, nextName);
      setError(null);
      try {
        await api.moveWorkspaceFile(mode.workspace.id, fullPath, dest);
        await loadEntries();
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      }
    },
    [mode, readonly, path, loadEntries, t],
  );

  const pasteInto = useCallback(
    async (targetDir: string) => {
      if (!clipboard || mode?.kind !== "workspace" || readonly) return;
      if (clipboard.workspaceId !== mode.workspace.id) return;
      const dest = joinPath(targetDir, clipboard.name);
      setError(null);
      try {
        if (clipboard.mode === "copy") {
          await api.copyWorkspaceFile(mode.workspace.id, clipboard.path, dest);
        } else {
          await api.moveWorkspaceFile(mode.workspace.id, clipboard.path, dest);
          setClipboard(null);
        }
        await loadEntries();
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      }
    },
    [clipboard, mode, readonly, loadEntries],
  );

  useEffect(() => {
    if (!contextMenu) return undefined;
    const onDown = () => setContextMenu(null);
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setContextMenu(null);
    };
    window.addEventListener("click", onDown);
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("click", onDown);
      window.removeEventListener("keydown", onKey);
    };
  }, [contextMenu]);

  const openContextMenu = useCallback(
    (clientX: number, clientY: number, entry: FileEntry | null) => {
      const maxX = Math.max(8, (typeof window !== "undefined" ? window.innerWidth : 1024) - 196);
      const maxY = Math.max(8, (typeof window !== "undefined" ? window.innerHeight : 768) - 260);
      setContextMenu({
        x: Math.min(Math.max(8, clientX), maxX),
        y: Math.min(Math.max(8, clientY), maxY),
        entry,
      });
    },
    [],
  );

  const createWorkspace = useCallback(async () => {
    const name = newWorkspaceName.trim();
    if (!name) return;
    try {
      const created = await api.createWorkspace({ name });
      setNewWorkspaceName("");
      setShowNewWorkspace(false);
      await loadWorkspaces();
      setMode({ kind: "workspace", workspace: created });
      setPath("");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [newWorkspaceName, loadWorkspaces]);

  // -- native fullscreen dialog --------------------------------------------------------
  useEffect(() => {
    const dialog = fullscreenRef.current;
    if (!dialog) return;
    if (fullscreen && !dialog.open) dialog.showModal();
    if (!fullscreen && dialog.open) dialog.close();
  }, [fullscreen]);

  const downloadPreview = useCallback(async () => {
    if (!preview) return;
    let href = blobUrl ?? undefined;
    let temporaryUrl: string | null = null;
    if (!href && preview.raw_url) {
      const blob = await api.fetchAuthorizedBlob(preview.raw_url);
      temporaryUrl = URL.createObjectURL(blob);
      href = temporaryUrl;
    }
    if (!href) return;
    const anchor = document.createElement("a");
    anchor.href = href;
    anchor.download = preview.filename;
    document.body.appendChild(anchor);
    anchor.click();
    document.body.removeChild(anchor);
    if (temporaryUrl) URL.revokeObjectURL(temporaryUrl);
  }, [preview, blobUrl]);

  const renderPreviewBody = (content: WorkspaceFilePreview, url: string | null) => {
    if (content.kind === "markdown") {
      const rendered = content.markdown ?? content.raw_text ?? "";
      const raw = content.raw_text ?? content.markdown ?? "";
      return (
        <>
          {content.raw_text !== null && content.raw_text !== undefined && (
            <button
              type="button"
              data-testid="workspace-md-toggle"
              onClick={() => setShowRaw((current) => !current)}
              className="ovo-btn mb-2 text-xs"
              style={{ padding: "0.15rem 0.55rem" }}
            >
              {showRaw ? t("workspace.preview") : t("workspace.raw")}
            </button>
          )}
          {showRaw ? (
            <pre
              data-testid="workspace-file-content"
              className="ovo-inset whitespace-pre-wrap break-words p-3 text-xs"
              style={{ color: "var(--code-ink)" }}
            >
              {raw}
            </pre>
          ) : (
            <div
              data-testid="workspace-md-preview"
              className="ovo-md"
              dangerouslySetInnerHTML={{ __html: renderMarkdown(rendered) }}
            />
          )}
        </>
      );
    }
    if (content.kind === "pdf") {
      return url ? (
        <iframe
          src={url}
          title={content.filename}
          data-testid="workspace-pdf-frame"
          style={{
            width: "100%",
            height: "70vh",
            border: "1px solid var(--border)",
            borderRadius: "10px",
            backgroundColor: "var(--bg-surface)",
          }}
        />
      ) : (
        <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
          {t("common.loading")}
        </div>
      );
    }
    if (content.kind === "image") {
      return url ? (
        <img
          src={url}
          alt={content.filename}
          data-testid="workspace-image-preview"
          style={{
            maxWidth: "100%",
            maxHeight: "70vh",
            borderRadius: "10px",
            border: "1px solid var(--border)",
          }}
        />
      ) : (
        <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
          {t("common.loading")}
        </div>
      );
    }
    if (content.kind === "text") {
      return (
        <pre
          data-testid="workspace-file-content"
          className="ovo-inset whitespace-pre-wrap break-words p-3 font-mono text-xs"
          style={{ color: "var(--code-ink)" }}
        >
          {content.raw_text ?? ""}
        </pre>
      );
    }
    return (
      <div className="ovo-inset p-3 text-xs" style={{ color: "var(--ink-secondary)" }}>
        <div className="font-medium" style={{ color: "var(--ink-primary)" }}>
          {t("workspace.binaryInfo")}
        </div>
        <div className="mt-1">
          {content.filename}
          {content.content_type ? ` · ${content.content_type}` : ""}
          {content.size_bytes !== null && content.size_bytes !== undefined
            ? ` · ${formatSize(content.size_bytes)}`
            : ""}
        </div>
      </div>
    );
  };

  const canDownload =
    preview !== null &&
    (preview.kind === "pdf" || preview.kind === "image" || preview.kind === "binary") &&
    Boolean(blobUrl || preview.raw_url);

  return (
    <div className="flex h-full min-w-0 flex-col md:flex-row" data-testid="workspace-page">
      {/* -- Pane 1: workspace tree -------------------------------------------------- */}
      <aside
        className="w-full shrink-0 overflow-auto border-b border-[var(--border)] p-3 md:w-56 md:border-b-0 md:border-r"
        style={{ backgroundColor: "var(--bg-sidebar)" }}
      >
        <div className="mb-2 flex items-center justify-between gap-2">
          <span className="text-xs font-semibold" style={{ color: "var(--ink-muted)" }}>
            {t("nav.workspace")}
          </span>
          <button
            type="button"
            data-testid="workspace-new-toggle"
            onClick={() => setShowNewWorkspace((current) => !current)}
            className="ovo-btn-ghost text-xs"
            style={{ padding: "0.1rem 0.45rem" }}
          >
            + {t("workspace.newWorkspace")}
          </button>
        </div>
        {showNewWorkspace && (
          <div className="mb-2" data-testid="workspace-new-form">
            <label htmlFor="workspace-new-name" className="ovo-label">
              {t("workspace.newWorkspaceName")}
            </label>
            <input
              id="workspace-new-name"
              data-testid="workspace-new-name"
              value={newWorkspaceName}
              onChange={(event) => setNewWorkspaceName(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                  event.preventDefault();
                  void createWorkspace();
                }
              }}
              autoComplete="off"
              className="ovo-input text-xs"
            />
            <button
              type="button"
              data-testid="workspace-new-create"
              disabled={!newWorkspaceName.trim()}
              onClick={() => void createWorkspace()}
              className="ovo-btn-primary mt-1.5 text-xs"
              style={{ padding: "0.2rem 0.6rem" }}
            >
              {t("workspace.create")}
            </button>
          </div>
        )}

        <div data-testid="workspace-tree">
          {groups.personal.length > 0 && (
            <div className="px-1 pb-1 pt-2 text-[10.5px] font-semibold" style={{ color: "var(--ink-muted)" }}>
              {t("workspace.groupPersonal")}
            </div>
          )}
          {groups.personal.map((workspace) => (
            <TreeRow
              key={workspace.id}
              active={mode?.kind === "workspace" && mode.workspace.id === workspace.id}
              label={workspace.name}
              onClick={() => {
                setMode({ kind: "workspace", workspace });
                setPath("");
              }}
            />
          ))}

          {groups.shared.length > 0 && (
            <div className="px-1 pb-1 pt-3 text-[10.5px] font-semibold" style={{ color: "var(--ink-muted)" }}>
              {t("workspace.groupShared")}
            </div>
          )}
          {groups.shared.map((workspace) => (
            <TreeRow
              key={workspace.id}
              active={mode?.kind === "workspace" && mode.workspace.id === workspace.id}
              label={workspace.name}
              subtitle={workspace.owner_name ?? undefined}
              onClick={() => {
                setMode({ kind: "workspace", workspace });
                setPath("");
              }}
            />
          ))}

          {groups.orgs.map(([orgName, orgWorkspaces]) => (
            <div key={orgName}>
              <div className="px-1 pb-1 pt-3 text-[10.5px] font-semibold" style={{ color: "var(--ink-muted)" }}>
                {t("workspace.groupOrg")} · {orgName}
              </div>
              {orgWorkspaces.map((workspace) => (
                <TreeRow
                  key={workspace.id}
                  active={mode?.kind === "workspace" && mode.workspace.id === workspace.id}
                  label={workspace.name}
                  onClick={() => {
                    setMode({ kind: "workspace", workspace });
                    setPath("");
                  }}
                />
              ))}
            </div>
          ))}

          {/* Paired devices. */}
          {devices.map((device) => (
            <TreeRow
              key={device.id}
              active={mode?.kind === "device" && mode.device.id === device.id}
              label={device.name}
              online={device.online}
              onClick={() => {
                setMode({ kind: "device", device });
                setPath("");
              }}
            />
          ))}
        </div>
      </aside>

      {/* -- Pane 2 + 3 ---------------------------------------------------------------- */}
      <div className="flex min-h-0 min-w-0 flex-1 flex-col md:flex-row">
        <div
          data-testid="workspace-explorer-pane"
          className="min-h-0 min-w-0 flex-1 overflow-auto border-b border-[var(--border)] p-4 transition-colors md:border-b-0 md:border-r"
          style={{
            backgroundColor: dragOver ? "var(--accent-soft)" : "var(--bg-surface)",
            outline: dragOver ? "2px dashed var(--accent)" : undefined,
            outlineOffset: dragOver ? "-4px" : undefined,
          }}
          onDragOver={(event) => {
            if (!mode || readonly) return;
            event.preventDefault();
            setDragOver(true);
          }}
          onDragLeave={() => setDragOver(false)}
          onDrop={(event) => {
            event.preventDefault();
            setDragOver(false);
            const files = Array.from(event.dataTransfer?.files ?? []);
            void uploadDroppedFiles(files);
          }}
          onContextMenu={(event) => {
            if (!mode) return;
            event.preventDefault();
            openContextMenu(event.clientX, event.clientY, null);
          }}
        >
          {/* Breadcrumb trail */}
          <div className="mb-2 flex flex-wrap items-center gap-1 text-xs" style={{ color: "var(--ink-secondary)" }}>
            <button
              type="button"
              data-testid="workspace-root"
              onClick={() => setPath("")}
              className="underline"
              style={{ background: "none", border: "none", cursor: "pointer", color: "var(--accent-ink)", padding: 0 }}
            >
              {mode?.kind === "workspace" ? mode.workspace.name : t("workspace.root")}
            </button>
            {path &&
              path
                .split("/")
                .map((segment, index, all) => (
                  <span key={`${segment}-${index}`} className="flex items-center gap-1">
                    <span style={{ color: "var(--ink-muted)" }}>/</span>
                    <button
                      type="button"
                      onClick={() => setPath(all.slice(0, index + 1).join("/"))}
                      className="underline"
                      style={{ background: "none", border: "none", cursor: "pointer", color: "var(--ink-secondary)", padding: 0 }}
                    >
                      {segment}
                    </button>
                  </span>
                ))}
            {mode?.kind === "workspace" && mode.workspace.effective_role && (
              <span
                className="ml-1 rounded-full px-2 py-0.5 text-[10px] font-medium uppercase"
                style={{
                  backgroundColor: "var(--bg-subtle)",
                  color: "var(--ink-muted)",
                  border: "1px solid var(--border)",
                }}
              >
                {mode.workspace.effective_role}
              </span>
            )}
            <div className="ml-auto flex items-center gap-1.5">
              <input
                type="search"
                value={searchFilter}
                onChange={(event) => setSearchFilter(event.target.value)}
                placeholder="Filter files…"
                aria-label="Filter files"
                data-testid="workspace-filter-input"
                className="ovo-input text-xs"
                style={{ width: "10rem", padding: "0.2rem 0.5rem" }}
              />
              <button
                type="button"
                data-testid="workspace-mini-chat-toggle"
                onClick={() => setMiniChatOpen((open) => !open)}
                className={miniChatOpen ? "ovo-btn-primary text-xs" : "ovo-btn text-xs"}
                style={{ padding: "0.2rem 0.6rem" }}
              >
                Ask OvO
              </button>
            </div>
          </div>

          {/* Upload + New file actions (viewer role disables writes) */}
          <div className="mb-2 flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              data-testid="workspace-upload"
              disabled={!mode || readonly}
              onClick={() => uploadInputRef.current?.click()}
              className="ovo-btn text-xs"
              style={{ padding: "0.2rem 0.6rem" }}
            >
              <IconUpload size={13} />
              {t("workspace.uploadFile")}
            </button>
            <input
              ref={uploadInputRef}
              type="file"
              multiple
              data-testid="workspace-upload-input"
              onChange={(event) => void onUploadPicked(event)}
              className="hidden"
            />
            <button
              type="button"
              data-testid="workspace-new-file-toggle"
              disabled={!mode || readonly}
              onClick={() => setShowNewFile((current) => !current)}
              className="ovo-btn text-xs"
              style={{ padding: "0.2rem 0.6rem" }}
            >
              {t("workspace.newFile")}
            </button>
            <button
              type="button"
              data-testid="workspace-new-folder-toggle"
              disabled={!mode || mode.kind !== "workspace" || readonly}
              onClick={() => setShowNewFolder((current) => !current)}
              className="ovo-btn text-xs"
              style={{ padding: "0.2rem 0.6rem" }}
            >
              + {t("workspace.newFolder")}
            </button>
            {isWorkspaceOwner && mode?.kind === "workspace" && (
              <>
                <button
                  type="button"
                  data-testid="workspace-share-open"
                  onClick={() => void openShareModal()}
                  className="ovo-btn text-xs"
                  style={{ padding: "0.2rem 0.55rem" }}
                >
                  {t("workspace.share")}
                </button>
                <button
                  type="button"
                  data-testid="workspace-transfer-open"
                  onClick={() => {
                    setTransferEmail("");
                    setTransferOpen(true);
                  }}
                  className="ovo-btn text-xs"
                  style={{ padding: "0.2rem 0.55rem" }}
                >
                  {t("workspace.transfer")}
                </button>
                {!mode.workspace.is_default && (
                  <button
                    type="button"
                    data-testid="workspace-delete-open"
                    onClick={() => setDeleteWsOpen(true)}
                    className="ovo-btn-ghost ovo-btn-danger text-xs"
                    style={{ padding: "0.2rem 0.55rem" }}
                  >
                    {t("workspace.deleteWorkspace")}
                  </button>
                )}
              </>
            )}
          </div>
          {clipboard && (
            <div
              className="ovo-inset mb-2 flex items-center gap-2 px-2 py-1 text-[11px]"
              data-testid="workspace-clipboard-chip"
              style={{ color: "var(--ink-secondary)" }}
            >
              <span className="min-w-0 flex-1 truncate">
                {t("workspace.clipboardReady")
                  .replace("{mode}", clipboard.mode)
                  .replace("{name}", clipboard.name)}
              </span>
              <button
                type="button"
                disabled={readonly}
                onClick={() => void pasteInto(path)}
                className="ovo-btn text-[11px]"
                style={{ padding: "0.05rem 0.45rem" }}
              >
                {t("workspace.menu.paste")}
              </button>
              <button
                type="button"
                aria-label={t("common.close")}
                onClick={() => setClipboard(null)}
                className="ovo-btn-ghost text-[11px]"
                style={{ padding: "0.05rem 0.3rem" }}
              >
                ✕
              </button>
            </div>
          )}
          {showNewFolder && (
            <div className="mb-2">
              <label htmlFor="workspace-new-folder-name" className="ovo-label">
                {t("workspace.newFolderName")}
              </label>
              <div className="flex items-center gap-1.5">
                <input
                  id="workspace-new-folder-name"
                  data-testid="workspace-new-folder-name"
                  value={newFolderName}
                  onChange={(event) => setNewFolderName(event.target.value)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                      event.preventDefault();
                      void createFolder();
                    }
                  }}
                  autoComplete="off"
                  className="ovo-input text-xs"
                />
                <button
                  type="button"
                  data-testid="workspace-new-folder-create"
                  disabled={!newFolderName.trim()}
                  onClick={() => void createFolder()}
                  className="ovo-btn-primary text-xs"
                  style={{ padding: "0.2rem 0.6rem" }}
                >
                  {t("workspace.create")}
                </button>
              </div>
            </div>
          )}
          {readonly && (
            <p className="mb-2 text-[11px]" style={{ color: "var(--ink-muted)" }}>
              {t("workspace.viewerReadonly")}
            </p>
          )}
          {showNewFile && (
            <div className="mb-2">
              <label htmlFor="workspace-new-file-name" className="ovo-label">
                {t("workspace.newFileName")}
              </label>
              <div className="flex items-center gap-1.5">
                <input
                  id="workspace-new-file-name"
                  data-testid="workspace-new-file-name"
                  value={newFileName}
                  onChange={(event) => setNewFileName(event.target.value)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                      event.preventDefault();
                      void createFile();
                    }
                  }}
                  autoComplete="off"
                  className="ovo-input text-xs"
                />
                <button
                  type="button"
                  data-testid="workspace-new-file-create"
                  disabled={!newFileName.trim()}
                  onClick={() => void createFile()}
                  className="ovo-btn-primary text-xs"
                  style={{ padding: "0.2rem 0.6rem" }}
                >
                  {t("workspace.create")}
                </button>
              </div>
            </div>
          )}
          {statusMessage && (
            <div className="mb-2 text-xs" style={{ color: "var(--ok)" }} data-testid="workspace-status">
              {statusMessage}
            </div>
          )}
          {error && (
            <div className="mb-2 text-xs" style={{ color: "var(--danger)" }}>
              {error}
            </div>
          )}

          {/* Name / Size / Modified table */}
          {loading && entries.length === 0 && (
            <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
              {t("common.loading")}
            </div>
          )}
          {!mode && !loading && (
            <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
              {t("workspace.noPreview")}
            </div>
          )}
          {mode && entries.length > 0 && (
            <div
              tabIndex={0}
              role="region"
              aria-label={t("nav.workspace")}
              className="overflow-x-auto"
            >
              <table className="w-full table-fixed text-left text-xs" style={{ borderCollapse: "collapse" }}>
                <colgroup>
                  <col />
                  <col className="w-20" />
                  <col className="w-28" />
                  <col className="w-10" />
                </colgroup>
                <thead>
                  <tr style={{ color: "var(--ink-muted)" }}>
                    <th scope="col" className="pb-1 pr-2 font-semibold">{t("workspace.name")}</th>
                    <th scope="col" className="whitespace-nowrap pb-1 pr-2 font-semibold">{t("workspace.size")}</th>
                    <th scope="col" className="whitespace-nowrap pb-1 pr-2 font-semibold">{t("workspace.modified")}</th>
                    <th scope="col" className="pb-1" />
                  </tr>
                </thead>
                <tbody>
                  {filteredEntries.map((entry) => {
                    const displayName = entry.path.split("/").pop() ?? entry.path;
                    return (
                      <tr
                        key={entry.path}
                        data-testid={`workspace-entry-${entry.path}`}
                        onClick={
                          entry.is_dir
                            ? () => setPath(joinPath(path, entry.path))
                            : () => void openFile(joinPath(path, entry.path))
                        }
                        onContextMenu={(event) => {
                          event.preventDefault();
                          event.stopPropagation();
                          openContextMenu(event.clientX, event.clientY, entry);
                        }}
                        style={{ borderTop: "1px solid var(--border)", cursor: "pointer" }}
                      >
                        <td className="min-w-0 py-1 pr-2">
                          <button
                            type="button"
                            title={displayName}
                            onClick={(event) => {
                              event.stopPropagation();
                              if (entry.is_dir) setPath(joinPath(path, entry.path));
                              else void openFile(joinPath(path, entry.path));
                            }}
                            className="flex w-full min-w-0 items-center gap-1.5 text-left"
                            style={{
                              background: "none",
                              border: "none",
                              cursor: "pointer",
                              color:
                                selectedFile === entry.path
                                  ? "var(--accent-ink)"
                                  : "var(--ink-secondary)",
                              fontWeight: selectedFile === entry.path ? 600 : 400,
                              padding: 0,
                            }}
                          >
                            <span aria-hidden className="shrink-0">{entry.is_dir ? "📁" : "📄"}</span>
                            <span className="min-w-0 truncate">{displayName}</span>
                          </button>
                        </td>
                        <td className="whitespace-nowrap py-1 pr-2" style={{ color: "var(--ink-muted)" }}>
                          {entry.is_dir ? "—" : formatSize(entry.size)}
                        </td>
                        <td className="whitespace-nowrap py-1 pr-2" style={{ color: "var(--ink-muted)" }}>
                          {entry.is_dir || !entry.modified_at
                            ? "—"
                            : new Date(entry.modified_at).toLocaleDateString()}
                        </td>
                        <td className="whitespace-nowrap py-1 text-right">
                          {!entry.is_dir && !readonly && (
                            <button
                              type="button"
                              aria-label={`${t("common.delete")} ${entry.path}`}
                              data-testid={`workspace-delete-${entry.path}`}
                              onClick={(event) => {
                                event.stopPropagation();
                                void deleteEntry(entry);
                              }}
                          className="ovo-btn-ghost ovo-btn-danger"
                          style={{ padding: "0.05rem 0.3rem" }}
                        >
                            ✕
                          </button>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
              </table>
            </div>
          )}
          {mode && !loading && entries.length === 0 && (
            <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
              {t("workspace.emptyFiles")}
            </div>
          )}
        </div>

        {/* Pane 3: rich preview (compact when idle, expanded when a file is selected) */}
        <div
          className={
            preview
              ? "relative min-h-0 w-full shrink-0 overflow-auto p-4 md:w-[44%] md:max-w-[540px]"
              : "relative hidden min-h-0 w-64 shrink-0 overflow-auto p-4 lg:block"
          }
          style={{ backgroundColor: "var(--bg-canvas)" }}
        >
          {preview ? (
            <>
              <div className="mb-2 flex flex-wrap items-center gap-2">
                <span className="min-w-0 flex-1 truncate font-mono text-xs" style={{ color: "var(--ink-muted)" }}>
                  {selectedFile}
                </span>
                {canDownload && (
                  <button
                    type="button"
                    data-testid="workspace-download"
                    onClick={() => void downloadPreview()}
                    className="ovo-btn text-xs"
                    style={{ padding: "0.15rem 0.55rem" }}
                  >
                    {t("chat.download")}
                  </button>
                )}
                <button
                  type="button"
                  data-testid="workspace-fullscreen-toggle"
                  onClick={() => setFullscreen(true)}
                  className="ovo-btn text-xs"
                  style={{ padding: "0.15rem 0.55rem" }}
                >
                  {t("workspace.fullscreen")}
                </button>
              </div>
              {previewError ? (
                <div className="text-xs" style={{ color: "var(--danger)" }} data-testid="workspace-preview-error">
                  {previewError}
                </div>
              ) : (
                renderPreviewBody(preview, blobUrl)
              )}
            </>
          ) : (
            <div className="text-sm" style={{ color: "var(--ink-muted)" }} data-testid="workspace-empty-preview">
              {entries.length === 0 ? t("workspace.emptyFiles") : t("workspace.noPreview")}
            </div>
          )}

          {/* Bottom-right fullscreen affordance (also opens the native dialog) */}
          {preview && !previewError && (
            <button
              type="button"
              data-testid="workspace-fullscreen-corner"
              aria-label={t("workspace.fullscreen")}
              title={t("workspace.fullscreen")}
              onClick={() => setFullscreen(true)}
              className="ovo-btn absolute bottom-3 right-3"
              style={{ padding: "0.3rem 0.5rem" }}
            >
              <svg
                width="15"
                height="15"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth={1.75}
                strokeLinecap="round"
                strokeLinejoin="round"
                aria-hidden="true"
              >
                <path d="M8 3H5a2 2 0 0 0-2 2v3M16 3h3a2 2 0 0 1 2 2v3M8 21H5a2 2 0 0 1-2-2v-3M16 21h3a2 2 0 0 0 2-2v-3" />
              </svg>
            </button>
          )}
        </div>

        {/* Collapsible Mini Chat Drawer for contextual workspace actions */}
        {miniChatOpen && (
          <aside
            data-testid="workspace-mini-chat"
            className="flex min-h-0 w-full shrink-0 flex-col border-t border-[var(--border)] md:w-80 md:border-l md:border-t-0"
            style={{ backgroundColor: "var(--bg-surface)" }}
          >
            <div className="flex items-center justify-between border-b border-[var(--border)] px-3 py-2">
              <div className="min-w-0">
                <div className="text-xs font-semibold" style={{ color: "var(--ink-primary)" }}>
                  Ask OvO
                </div>
                <div className="truncate text-[10.5px]" style={{ color: "var(--ink-muted)" }}>
                  {mode?.kind === "workspace" ? mode.workspace.name : "Workspace"}
                  {selectedFile ? ` · ${selectedFile}` : path ? ` / ${path}` : ""}
                </div>
              </div>
              <div className="flex items-center gap-1">
                <a
                  href="#/chat"
                  className="ovo-btn-ghost text-[11px]"
                  style={{ padding: "0.1rem 0.4rem", textDecoration: "none" }}
                >
                  Open Chat ↗
                </a>
                <button
                  type="button"
                  aria-label={t("common.close")}
                  onClick={() => setMiniChatOpen(false)}
                  className="ovo-btn-ghost text-xs"
                  style={{ padding: "0.1rem 0.35rem" }}
                >
                  ✕
                </button>
              </div>
            </div>
            <div className="min-h-0 flex-1 space-y-2 overflow-auto p-3 text-xs">
              {miniChatLog.length === 0 ? (
                <p style={{ color: "var(--ink-muted)" }}>
                  Ask OvO to organize, summarize, or edit files in this workspace.
                </p>
              ) : (
                miniChatLog.map((item) => (
                  <div
                    key={item.id}
                    className="rounded-lg px-2.5 py-2"
                    style={{
                      backgroundColor:
                        item.role === "user" ? "var(--accent-soft)" : "var(--bg-canvas)",
                      color: "var(--ink-primary)",
                    }}
                  >
                    {item.text}
                  </div>
                ))
              )}
            </div>
            <div className="flex items-center gap-1.5 border-t border-[var(--border)] p-2.5">
              <input
                type="text"
                value={miniChatInput}
                onChange={(event) => setMiniChatInput(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                    event.preventDefault();
                    void sendMiniChat();
                  }
                }}
                placeholder="Tell OvO what to do…"
                data-testid="workspace-mini-chat-input"
                className="ovo-input min-w-0 flex-1 text-xs"
              />
              <button
                type="button"
                disabled={miniChatSending || !miniChatInput.trim()}
                onClick={() => void sendMiniChat()}
                data-testid="workspace-mini-chat-send"
                className="ovo-btn-primary text-xs"
                style={{ padding: "0.25rem 0.6rem" }}
              >
                Send
              </button>
            </div>
          </aside>
        )}
      </div>

      {/* Native <dialog> fullscreen preview — Esc closes. */}
      <dialog
        ref={fullscreenRef}
        data-testid="workspace-fullscreen-dialog"
        onClose={() => setFullscreen(false)}
        style={{
          width: "min(96vw, 1200px)",
          maxWidth: "min(96vw, 1200px)",
          height: "92vh",
          maxHeight: "92vh",
        }}
      >
        <div className="flex h-full flex-col p-4">
          <div className="mb-2 flex items-center gap-2">
            <span className="min-w-0 flex-1 truncate font-mono text-xs" style={{ color: "var(--ink-muted)" }}>
              {preview?.filename ?? selectedFile ?? ""}
            </span>
            <button
              type="button"
              data-testid="workspace-fullscreen-close"
              onClick={() => setFullscreen(false)}
              className="ovo-btn text-xs"
            >
              {t("workspace.closeFullscreen")}
            </button>
          </div>
          <div className="min-h-0 flex-1 overflow-auto">
            {/* Content mounts only while open so inline + dialog testids never
                collide in the DOM. */}
            {fullscreen && preview && !previewError ? renderPreviewBody(preview, blobUrl) : null}
          </div>
        </div>
      </dialog>

      {/* Right-click context menu (viewport-clamped, Esc / outside click closes) */}
      {contextMenu && (
        <div
          role="menu"
          data-testid="workspace-context-menu"
          className="fixed z-50 w-48 rounded-xl p-1 shadow-2xl"
          style={{
            left: contextMenu.x,
            top: contextMenu.y,
            backgroundColor: "var(--bg-surface)",
            border: "1px solid var(--border-strong)",
          }}
          onClick={(event) => event.stopPropagation()}
        >
          {contextMenu.entry ? (
            (() => {
              const entry = contextMenu.entry;
              const fullPath = entry.path.includes("/") ? entry.path : joinPath(path, entry.path);
              const name = fullPath.split("/").pop() ?? fullPath;
              const itemBtn = (
                testid: string,
                label: string,
                onClick: () => void,
                disabled = false,
                danger = false,
              ) => (
                <button
                  type="button"
                  role="menuitem"
                  data-testid={testid}
                  disabled={disabled}
                  onClick={() => {
                    setContextMenu(null);
                    onClick();
                  }}
                  className={
                    "flex w-full rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors hover:bg-[var(--bg-subtle)] disabled:opacity-40" +
                    (danger ? " text-[var(--danger)]" : " text-[var(--ink-primary)]")
                  }
                >
                  {label}
                </button>
              );
              return (
                <>
                  {itemBtn("ctx-open", t("workspace.menu.open"), () => {
                    if (entry.is_dir) setPath(fullPath);
                    else void openFile(fullPath);
                  })}
                  {mode?.kind === "workspace" &&
                    itemBtn("ctx-rename", t("workspace.menu.rename"), () => void renameEntry(entry), readonly)}
                  {mode?.kind === "workspace" &&
                    itemBtn("ctx-copy", t("workspace.menu.copy"), () =>
                      setClipboard({ mode: "copy", workspaceId: mode.workspace.id, path: fullPath, name, isDir: entry.is_dir }),
                    )}
                  {mode?.kind === "workspace" &&
                    itemBtn("ctx-cut", t("workspace.menu.cut"), () =>
                      setClipboard({ mode: "cut", workspaceId: mode.workspace.id, path: fullPath, name, isDir: entry.is_dir }),
                      readonly,
                    )}
                  {mode?.kind === "workspace" && entry.is_dir && clipboard &&
                    itemBtn("ctx-paste-here", t("workspace.menu.pasteHere"), () => void pasteInto(fullPath), readonly)}
                  {itemBtn("ctx-copy-path", t("workspace.menu.copyPath"), () => {
                    void navigator.clipboard?.writeText(fullPath).catch(() => undefined);
                  })}
                  {!entry.is_dir &&
                    itemBtn("ctx-download", t("workspace.menu.download"), () => {
                      void openFile(fullPath).then(() => downloadPreview());
                    })}
                  {!entry.is_dir &&
                    itemBtn("ctx-delete", t("workspace.menu.delete"), () => void deleteEntry({ ...entry, path: fullPath }), readonly, true)}
                </>
              );
            })()
          ) : (
            <>
              <button
                type="button"
                role="menuitem"
                data-testid="ctx-new-file"
                disabled={readonly}
                onClick={() => {
                  setContextMenu(null);
                  setShowNewFile(true);
                }}
                className="flex w-full rounded-lg px-2.5 py-1.5 text-left text-xs text-[var(--ink-primary)] hover:bg-[var(--bg-subtle)] disabled:opacity-40"
              >
                {t("workspace.newFile")}
              </button>
              <button
                type="button"
                role="menuitem"
                data-testid="ctx-new-folder"
                disabled={readonly || mode?.kind !== "workspace"}
                onClick={() => {
                  setContextMenu(null);
                  setShowNewFolder(true);
                }}
                className="flex w-full rounded-lg px-2.5 py-1.5 text-left text-xs text-[var(--ink-primary)] hover:bg-[var(--bg-subtle)] disabled:opacity-40"
              >
                {t("workspace.newFolder")}
              </button>
              <button
                type="button"
                role="menuitem"
                data-testid="ctx-upload"
                disabled={readonly}
                onClick={() => {
                  setContextMenu(null);
                  uploadInputRef.current?.click();
                }}
                className="flex w-full rounded-lg px-2.5 py-1.5 text-left text-xs text-[var(--ink-primary)] hover:bg-[var(--bg-subtle)] disabled:opacity-40"
              >
                {t("workspace.uploadFile")}
              </button>
              {clipboard && (
                <button
                  type="button"
                  role="menuitem"
                  data-testid="ctx-paste"
                  disabled={readonly}
                  onClick={() => {
                    setContextMenu(null);
                    void pasteInto(path);
                  }}
                  className="flex w-full rounded-lg px-2.5 py-1.5 text-left text-xs text-[var(--ink-primary)] hover:bg-[var(--bg-subtle)] disabled:opacity-40"
                >
                  {t("workspace.menu.paste")}
                </button>
              )}
            </>
          )}
        </div>
      )}

      <ModalDialog
        open={shareOpen}
        title={t("workspace.shareTitle")}
        testId="workspace-share-dialog"
        onClose={() => setShareOpen(false)}
      >
        <div className="space-y-3 text-xs">
          <form
            className="space-y-2.5"
            onSubmit={(event) => {
              event.preventDefault();
              void submitShare();
            }}
          >
            <div className="grid gap-2 sm:grid-cols-2">
              <div>
                <label htmlFor="ws-share-type" className="ovo-label">
                  {t("workspace.shareGranteeType")}
                </label>
                <select
                  id="ws-share-type"
                  data-testid="workspace-share-type"
                  value={shareGranteeType}
                  onChange={(event) => setShareGranteeType(event.target.value as "user" | "org")}
                  className="ovo-input"
                >
                  <option value="user">{t("workspace.shareUser")}</option>
                  <option value="org">{t("workspace.shareOrg")}</option>
                </select>
              </div>
              <div>
                <label htmlFor="ws-share-role" className="ovo-label">
                  {t("workspace.shareRole")}
                </label>
                <select
                  id="ws-share-role"
                  data-testid="workspace-share-role"
                  value={shareRole}
                  onChange={(event) => setShareRole(event.target.value as "viewer" | "editor")}
                  className="ovo-input"
                >
                  <option value="viewer">{t("workspace.shareRoleViewer")}</option>
                  <option value="editor">{t("workspace.shareRoleEditor")}</option>
                </select>
              </div>
            </div>
            {shareGranteeType === "user" ? (
              <div>
                <label htmlFor="ws-share-email" className="ovo-label">
                  {t("workspace.shareUser")}
                </label>
                <input
                  id="ws-share-email"
                  data-testid="workspace-share-email"
                  type="email"
                  value={shareEmail}
                  onChange={(event) => setShareEmail(event.target.value)}
                  placeholder={t("workspace.shareEmailPlaceholder")}
                  className="ovo-input"
                />
              </div>
            ) : (
              <div>
                <label htmlFor="ws-share-org" className="ovo-label">
                  {t("workspace.shareOrg")}
                </label>
                <select
                  id="ws-share-org"
                  data-testid="workspace-share-org"
                  value={shareOrgId}
                  onChange={(event) => setShareOrgId(event.target.value)}
                  className="ovo-input"
                >
                  {orgTeams.map((team) => (
                    <option key={team.id} value={team.id}>
                      {team.name}
                    </option>
                  ))}
                </select>
              </div>
            )}
            <div className="flex justify-end">
              <button
                type="submit"
                data-testid="workspace-share-submit"
                disabled={shareGranteeType === "user" ? !shareEmail.trim() : !shareOrgId}
                className="ovo-btn-primary text-xs"
              >
                {t("workspace.shareSubmit")}
              </button>
            </div>
          </form>

          <div className="border-t border-[var(--border)] pt-2">
            {shares.length === 0 ? (
              <p style={{ color: "var(--ink-muted)" }}>{t("workspace.shareEmpty")}</p>
            ) : (
              <div className="space-y-1.5">
                {shares.map((share) => {
                  const orgLabel =
                    share.grantee_type === "org"
                      ? orgTeams.find((o) => o.id === share.grantee_id)?.name
                      : null;
                  return (
                    <div
                      key={share.id}
                      data-testid={`workspace-share-row-${share.id}`}
                      className="ovo-inset flex items-center gap-2 px-2.5 py-1.5"
                    >
                      <span className="ovo-badge">{share.grantee_type}</span>
                      <span className="min-w-0 flex-1 truncate font-mono" style={{ color: "var(--ink-primary)" }}>
                        {orgLabel ?? share.grantee_id}
                      </span>
                      <span className="ovo-badge ovo-badge-accent">{share.role}</span>
                      <button
                        type="button"
                        data-testid={`workspace-share-revoke-${share.id}`}
                        onClick={() => void revokeShare(share.id)}
                        className="ovo-btn-ghost ovo-btn-danger text-xs"
                        style={{ padding: "0.1rem 0.45rem" }}
                      >
                        {t("workspace.shareRevoke")}
                      </button>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        </div>
      </ModalDialog>

      <ModalDialog
        open={transferOpen}
        title={t("workspace.transferTitle")}
        testId="workspace-transfer-dialog"
        onClose={() => setTransferOpen(false)}
      >
        <form
          className="space-y-3"
          onSubmit={(event) => {
            event.preventDefault();
            void submitTransfer();
          }}
        >
          <p className="text-xs" style={{ color: "var(--ink-secondary)" }}>
            {t("workspace.transferWarning")}
          </p>
          <div>
            <label htmlFor="ws-transfer-email" className="ovo-label">
              {t("workspace.transferEmail")}
            </label>
            <input
              id="ws-transfer-email"
              data-testid="workspace-transfer-email"
              type="email"
              autoFocus
              value={transferEmail}
              onChange={(event) => setTransferEmail(event.target.value)}
              placeholder={t("workspace.shareEmailPlaceholder")}
              className="ovo-input"
            />
          </div>
          <div className="flex justify-end gap-2">
            <button type="button" className="ovo-btn text-xs" onClick={() => setTransferOpen(false)}>
              {t("common.cancel")}
            </button>
            <button
              type="submit"
              data-testid="workspace-transfer-submit"
              disabled={!transferEmail.trim()}
              className="ovo-btn-primary text-xs"
            >
              {t("workspace.transferSubmit")}
            </button>
          </div>
        </form>
      </ModalDialog>

      <ModalDialog
        open={deleteWsOpen}
        title={t("workspace.deleteWorkspaceTitle")}
        testId="workspace-delete-dialog"
        onClose={() => setDeleteWsOpen(false)}
      >
        <div className="space-y-3">
          <p className="text-sm" style={{ color: "var(--ink-secondary)" }}>
            {t("workspace.deleteWorkspaceConfirm").replace(
              "{name}",
              mode?.kind === "workspace" ? mode.workspace.name : "",
            )}
          </p>
          <div className="flex justify-end gap-2">
            <button type="button" className="ovo-btn text-xs" onClick={() => setDeleteWsOpen(false)}>
              {t("common.cancel")}
            </button>
            <button
              type="button"
              data-testid="workspace-delete-submit"
              onClick={() => void submitDeleteWorkspace()}
              className="ovo-btn text-xs"
              style={{
                backgroundColor: "var(--danger)",
                borderColor: "var(--danger)",
                color: "#fff",
              }}
            >
              {t("workspace.deleteWorkspace")}
            </button>
          </div>
        </div>
      </ModalDialog>
    </div>
  );
}

function TreeRow({
  active,
  label,
  subtitle,
  online,
  onClick,
}: {
  active: boolean;
  label: string;
  subtitle?: string;
  online?: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      data-testid={`workspace-tree-item-${label}`}
      className="mb-1 flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left text-[13px]"
      style={
        active
          ? { backgroundColor: "var(--bg-subtle)", color: "var(--ink-primary)", fontWeight: 600 }
          : { color: "var(--ink-secondary)" }
      }
    >
      {online !== undefined && (
        <span
          aria-hidden
          className="h-1.5 w-1.5 shrink-0 rounded-full"
          style={{ backgroundColor: online ? "var(--ok)" : "var(--ink-muted)" }}
        />
      )}
      <span className="min-w-0 flex-1">
        <span className="block truncate">{label}</span>
        {subtitle && (
          <span className="block truncate text-[10.5px]" style={{ color: "var(--ink-muted)" }}>
            {subtitle}
          </span>
        )}
      </span>
    </button>
  );
}