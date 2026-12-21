/**
 * Workspace page: Cloud workspace + Device file browsing (unified tree view).
 *
 * Step 6: token-based contrast in BOTH themes, Upload-file & New-file actions
 * (cloud mode writes through `api.writeCloudFile`), and a Markdown
 * preview/raw toggle for `.md` files. The listing always resolves — the page
 * is never stuck on "Loading…".
 */

import { useCallback, useEffect, useRef, useState } from "react";

import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import { renderMarkdown } from "../lib/markdown";
import type { Device, FileEntry } from "../lib/types";
import { useTeams } from "../state/teams";
import { IconUpload } from "../components/Icons";

function joinPath(base: string, name: string): string {
  return base ? `${base}/${name}` : name;
}

export function WorkspacePage() {
  const { t } = useI18n();
  const { activeTeam } = useTeams();
  const [devices, setDevices] = useState<Device[]>([]);
  /** "cloud" = the team's S3 workspace; otherwise a device id. */
  const [mode, setMode] = useState<string>("cloud");
  const [path, setPath] = useState("");
  const [entries, setEntries] = useState<FileEntry[]>([]);
  const [loading, setLoading] = useState(false);
  const [selectedFile, setSelectedFile] = useState<string | null>(null);
  const [fileContent, setFileContent] = useState<string | null>(null);
  const [mdPreview, setMdPreview] = useState(true);
  const [newFileName, setNewFileName] = useState("");
  const [showNewFile, setShowNewFile] = useState(false);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const uploadInputRef = useRef<HTMLInputElement | null>(null);

  const loadDevices = useCallback(async () => {
    if (!activeTeam) return;
    try {
      const list = await api.listDevices(activeTeam.id);
      setDevices(list);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [activeTeam]);

  useEffect(() => {
    void loadDevices();
    setPath("");
    setMode("cloud");
  }, [loadDevices]);

  const loadEntries = useCallback(async () => {
    if (!activeTeam) return;
    setLoading(true);
    try {
      if (mode === "cloud") {
        const listing = await api.listCloudFiles(activeTeam.id, path);
        setEntries(listing.entries);
      } else {
        const listing = await api.listDeviceFiles(activeTeam.id, mode, path);
        setEntries(listing.entries);
      }
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setEntries([]);
    } finally {
      // The loading flag ALWAYS clears — never stuck on "Loading…".
      setLoading(false);
    }
  }, [activeTeam, mode, path]);

  useEffect(() => {
    void loadEntries();
    setSelectedFile(null);
    setFileContent(null);
  }, [loadEntries]);

  const openFile = async (entryPath: string) => {
    if (!activeTeam) return;
    if (mode === "cloud") {
      const read = await api.readCloudFile(activeTeam.id, entryPath);
      setSelectedFile(entryPath);
      setFileContent(read.content ?? "");
      setMdPreview(true);
    } else {
      const read = await api.readDeviceFile(activeTeam.id, mode, entryPath);
      setSelectedFile(entryPath);
      setFileContent(read.content ?? "");
      setMdPreview(true);
    }
  };

  const writeCurrent = async (name: string, content: string) => {
    if (!activeTeam) return;
    const target = joinPath(path, name);
    if (mode === "cloud") {
      await api.writeCloudFile(activeTeam.id, target, content);
    } else {
      await api.writeDeviceFile(activeTeam.id, mode, target, content);
    }
    setStatusMessage(t("workspace.saved"));
    window.setTimeout(() => setStatusMessage(null), 2000);
    await loadEntries();
  };

  const onUploadPicked = async (event: React.ChangeEvent<HTMLInputElement>) => {
    const files = Array.from(event.target.files ?? []);
    event.target.value = "";
    if (!activeTeam || files.length === 0) return;
    setError(null);
    try {
      for (const file of files) {
        const content = await file.text();
        await writeCurrent(file.name, content);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const createFile = async () => {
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
  };

  const isMarkdown = Boolean(selectedFile?.toLowerCase().endsWith(".md"));

  return (
    <div className="flex h-full min-w-0 flex-col md:flex-row" data-testid="workspace-page">
      {/* QA P1-6: below md the mode selector is a horizontal strip on top;
          at md+ it is the classic fixed sidebar. */}
      <aside
        className="w-full shrink-0 p-3 md:w-56"
        style={{
          backgroundColor: "var(--bg-sidebar)",
          borderBottom: "1px solid var(--border)",
        }}
      >
        <div className="mb-2 text-xs font-semibold" style={{ color: "var(--ink-muted)" }}>
          {t("nav.workspace")}
        </div>
        <div className="flex flex-wrap gap-1 md:block">
          <button
            type="button"
            data-testid="workspace-mode-cloud"
            onClick={() => {
              setMode("cloud");
              setPath("");
            }}
            className="mb-1 flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left text-[13px]"
            style={
              mode === "cloud"
                ? { backgroundColor: "var(--bg-subtle)", color: "var(--ink-primary)", fontWeight: 600 }
                : { color: "var(--ink-secondary)" }
            }
          >
            {t("workspace.cloud")}
          </button>
          {devices.map((device) => (
            <button
              key={device.id}
              type="button"
              data-testid={`workspace-device-${device.id}`}
              onClick={() => {
                setMode(device.id);
                setPath("");
              }}
              className="mb-1 flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left text-[13px]"
              style={
                device.id === mode
                  ? { backgroundColor: "var(--bg-subtle)", color: "var(--ink-primary)", fontWeight: 600 }
                  : { color: "var(--ink-secondary)" }
              }
            >
              <span
                className="h-1.5 w-1.5 rounded-full"
                style={{
                  backgroundColor: device.online ? "var(--ok)" : "var(--ink-muted)",
                }}
              />
              <span className="truncate">{device.name}</span>
            </button>
          ))}
        </div>
      </aside>

      <div className="flex min-h-0 min-w-0 flex-1 flex-col md:flex-row">
        <div
          className="w-full shrink-0 overflow-auto p-3 md:w-80"
          style={{
            backgroundColor: "var(--bg-surface)",
            borderBottom: "1px solid var(--border)",
          }}
        >
          <div className="mb-2 flex items-center gap-2 text-xs" style={{ color: "var(--ink-secondary)" }}>
            <button
              type="button"
              data-testid="workspace-root"
              onClick={() => setPath("")}
              className="underline"
              style={{ background: "none", border: "none", cursor: "pointer", color: "var(--accent-ink)", padding: 0 }}
            >
              {t("workspace.root")}
            </button>
            {path && <span>/ {path}</span>}
          </div>

          {/* Upload + New file actions */}
          <div className="mb-2 flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              data-testid="workspace-upload"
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
              onClick={() => setShowNewFile((current) => !current)}
              className="ovo-btn text-xs"
              style={{ padding: "0.2rem 0.6rem" }}
            >
              {t("workspace.newFile")}
            </button>
          </div>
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

          {loading && entries.length === 0 && (
            <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
              {t("common.loading")}
            </div>
          )}
          {entries.map((entry) => (
            <button
              key={entry.path}
              type="button"
              data-testid={`workspace-entry-${entry.path}`}
              onClick={() => {
                if (entry.is_dir) setPath(entry.path);
                else void openFile(entry.path);
              }}
              className="mb-1 flex w-full items-center gap-2 rounded-lg px-2 py-1 text-left text-[13px]"
              style={
                selectedFile === entry.path
                  ? { backgroundColor: "var(--bg-subtle)", color: "var(--ink-primary)", fontWeight: 600 }
                  : { color: "var(--ink-secondary)" }
              }
            >
              <span>{entry.is_dir ? "📁" : "📄"}</span>
              <span className="truncate">{entry.path}</span>
              <span className="ml-auto text-xs" style={{ color: "var(--ink-muted)" }}>
                {entry.size}B
              </span>
            </button>
          ))}
        </div>

        <div
          className="min-h-0 min-w-0 flex-1 overflow-auto p-4"
          style={{ backgroundColor: "var(--bg-canvas)" }}
        >
          {selectedFile ? (
            <>
              <div className="mb-2 flex flex-wrap items-center gap-2">
                <span className="font-mono text-xs" style={{ color: "var(--ink-muted)" }}>
                  {selectedFile}
                </span>
                {isMarkdown && (
                  <button
                    type="button"
                    data-testid="workspace-md-toggle"
                    onClick={() => setMdPreview((current) => !current)}
                    className="ovo-btn text-xs"
                    style={{ padding: "0.15rem 0.55rem" }}
                  >
                    {mdPreview ? t("workspace.raw") : t("workspace.preview")}
                  </button>
                )}
              </div>
              {isMarkdown && mdPreview ? (
                <div
                  data-testid="workspace-md-preview"
                  className="ovo-md"
                  dangerouslySetInnerHTML={{ __html: renderMarkdown(fileContent ?? "") }}
                />
              ) : (
                <pre
                  className="whitespace-pre-wrap rounded-lg p-3 text-xs"
                  style={{
                    backgroundColor: "var(--bg-surface)",
                    border: "1px solid var(--border)",
                    color: "var(--ink-primary)",
                  }}
                  data-testid="workspace-file-content"
                >
                  {fileContent}
                </pre>
              )}
            </>
          ) : (
            <div className="text-sm" style={{ color: "var(--ink-muted)" }} data-testid="workspace-empty-preview">
              {entries.length === 0 ? t("workspace.emptyFiles") : t("workspace.noPreview")}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}