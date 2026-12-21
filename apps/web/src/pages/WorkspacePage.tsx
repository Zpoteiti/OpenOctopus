/** Workspace page: Cloud workspace + Device file browsing (unified tree view). */

import { useCallback, useEffect, useState } from "react";

import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import type { Device, FileEntry } from "../lib/types";
import { useTeams } from "../state/teams";

export function WorkspacePage() {
  const { t } = useI18n();
  const { activeTeam } = useTeams();
  const [devices, setDevices] = useState<Device[]>([]);
  /** "cloud" = the team's S3 workspace; otherwise a device id. */
  const [mode, setMode] = useState<string>("cloud");
  const [path, setPath] = useState("");
  const [entries, setEntries] = useState<FileEntry[]>([]);
  const [selectedFile, setSelectedFile] = useState<string | null>(null);
  const [fileContent, setFileContent] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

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
    } else {
      const read = await api.readDeviceFile(activeTeam.id, mode, entryPath);
      setSelectedFile(entryPath);
      setFileContent(read.content ?? "");
    }
  };

  return (
    <div className="flex h-full min-w-0 flex-col md:flex-row" data-testid="workspace-page">
      {/* QA P1-6: below md the mode selector is a horizontal strip on top;
          at md+ it is the classic fixed sidebar. */}
      <aside className="w-full shrink-0 border-b border-slate-200 bg-white p-3 dark:border-slate-700 dark:bg-slate-900 md:w-56 md:border-b-0 md:border-r">
        <div className="mb-2 text-xs font-semibold uppercase text-slate-400">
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
            className={
              mode === "cloud"
                ? "mb-1 flex w-full items-center gap-2 rounded bg-brand-50 px-2 py-1.5 text-left text-sm dark:bg-brand-900"
                : "mb-1 flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-sm text-slate-600 hover:bg-slate-50 dark:text-slate-300"
            }
          >
            ☁️ {t("workspace.cloud")}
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
              className={
                device.id === mode
                  ? "mb-1 flex w-full items-center gap-2 rounded bg-brand-50 px-2 py-1.5 text-left text-sm dark:bg-brand-900"
                  : "mb-1 flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-sm text-slate-600 hover:bg-slate-50 dark:text-slate-300"
              }
            >
              <span
                className={
                  device.online
                    ? "h-2 w-2 rounded-full bg-emerald-500"
                    : "h-2 w-2 rounded-full bg-slate-300"
                }
              />
              {device.name}
            </button>
          ))}
        </div>
      </aside>

      <div className="flex min-h-0 min-w-0 flex-1 flex-col md:flex-row">
        <div className="w-full shrink-0 overflow-auto border-b border-slate-200 bg-white p-3 dark:border-slate-700 dark:bg-slate-900 md:w-80 md:border-b-0 md:border-r md:max-h-none">
          <div className="mb-2 flex items-center gap-2 text-xs text-slate-500">
            <button
              type="button"
              data-testid="workspace-root"
              onClick={() => setPath("")}
              className="underline"
            >
              {t("workspace.root")}
            </button>
            {path && <span>/ {path}</span>}
          </div>
          {error && <div className="mb-2 text-xs text-rose-600">{error}</div>}
          {entries.map((entry) => (
            <button
              key={entry.path}
              type="button"
              data-testid={`workspace-entry-${entry.path}`}
              onClick={() => {
                if (entry.is_dir) setPath(entry.path);
                else void openFile(entry.path);
              }}
              className={
                selectedFile === entry.path
                  ? "mb-1 flex w-full items-center gap-2 rounded bg-brand-50 px-2 py-1 text-left text-sm font-medium text-brand-900 dark:bg-slate-700 dark:text-slate-100"
                  : "mb-1 flex w-full items-center gap-2 rounded px-2 py-1 text-left text-sm text-slate-700 hover:bg-slate-100 dark:text-slate-200 dark:hover:bg-slate-800"
              }
            >
              <span>{entry.is_dir ? "📁" : "📄"}</span>
              <span className="truncate">{entry.path}</span>
              <span className="ml-auto text-xs text-slate-400">{entry.size}B</span>
            </button>
          ))}
        </div>

        <div className="min-h-0 min-w-0 flex-1 overflow-auto bg-white p-4 dark:bg-slate-900">
          {selectedFile ? (
            <>
              <div className="mb-2 font-mono text-xs text-slate-500">{selectedFile}</div>
              <pre className="whitespace-pre-wrap rounded-lg bg-slate-50 p-3 text-xs dark:bg-slate-800" data-testid="workspace-file-content">
                {fileContent}
              </pre>
            </>
          ) : (
            <div className="text-sm text-slate-400" data-testid="workspace-empty-preview">
              {entries.length === 0
                ? "No files in this workspace yet."
                : "Select a file to preview."}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}