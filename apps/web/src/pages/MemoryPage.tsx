/** Memory page: versioned SOUL.md / MEMORY.md + notes + hybrid semantic search. */

import { useCallback, useEffect, useState } from "react";

import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import type { MemoryDocument, MemoryDocumentHistory, MemoryNote, MemorySearchHit } from "../lib/types";
import { useTeams } from "../state/teams";

export function MemoryPage() {
  const { t } = useI18n();
  const { activeTeam } = useTeams();
  const [docKey, setDocKey] = useState<"SOUL.md" | "MEMORY.md">("SOUL.md");
  const [document, setDocument] = useState<MemoryDocument | null>(null);
  const [draft, setDraft] = useState("");
  const [notes, setNotes] = useState<MemoryNote[]>([]);
  const [noteDraft, setNoteDraft] = useState("");
  const [query, setQuery] = useState("");
  const [hits, setHits] = useState<MemorySearchHit[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [history, setHistory] = useState<MemoryDocumentHistory | null>(null);
  const [historyOpen, setHistoryOpen] = useState(false);

  const loadDocument = useCallback(async () => {
    if (!activeTeam) return;
    try {
      const doc = await api.getMemoryDocument(activeTeam.id, docKey);
      setDocument(doc);
      setDraft(doc.content);
    } catch {
      // A team may have no version yet — start from an empty document.
      setDocument(null);
      setDraft("");
    }
  }, [activeTeam, docKey]);

  const loadHistory = useCallback(async () => {
    if (!activeTeam) return;
    try {
      setHistory(await api.getMemoryDocumentHistory(activeTeam.id, docKey));
    } catch {
      setHistory(null);
    }
  }, [activeTeam, docKey]);

  const loadNotes = useCallback(async () => {
    if (!activeTeam) return;
    try {
      setNotes(await api.memoryNotes(activeTeam.id));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [activeTeam]);

  useEffect(() => {
    void loadDocument();
  }, [loadDocument]);

  useEffect(() => {
    void loadHistory();
  }, [loadHistory]);

  useEffect(() => {
    void loadNotes();
  }, [loadNotes]);

  const saveDocument = async () => {
    if (!activeTeam) return;
    await api.putMemoryDocument(activeTeam.id, docKey, draft);
    await loadDocument();
    await loadHistory();
  };

  const restoreVersion = async (version: number) => {
    if (!activeTeam) return;
    if (!window.confirm(t("memory.restoreConfirm"))) return;
    try {
      await api.restoreMemoryDocumentVersion(activeTeam.id, docKey, version);
      await loadDocument();
      await loadHistory();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const addNote = async () => {
    if (!activeTeam || !noteDraft.trim()) return;
    await api.addMemoryNote(activeTeam.id, noteDraft.trim());
    setNoteDraft("");
    await loadNotes();
  };

  const search = async () => {
    if (!activeTeam || !query.trim()) return;
    setHits(await api.searchMemory(activeTeam.id, query.trim()));
  };

  return (
    <div className="h-full overflow-auto p-4" data-testid="memory-page">
      <div className="mb-3 flex gap-2">
        {(["SOUL.md", "MEMORY.md"] as const).map((key) => (
          <button
            key={key}
            type="button"
            data-testid={`memory-doc-${key}`}
            onClick={() => setDocKey(key)}
            className={
              key === docKey
                ? "rounded-lg bg-brand-600 px-3 py-1.5 text-sm text-white"
                : "rounded-lg bg-white px-3 py-1.5 text-sm text-slate-600 shadow-sm dark:bg-slate-900 dark:text-slate-300"
            }
          >
            {t(key === "SOUL.md" ? "memory.soul" : "memory.memory")}
            {document && key === docKey ? ` (v${document.version})` : ""}
          </button>
        ))}
      </div>

      <div className="mb-4 rounded-xl bg-white p-3 shadow-sm dark:bg-slate-900">
        <textarea
          data-testid="memory-editor"
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
          rows={10}
          className="w-full rounded border border-slate-300 p-2 font-mono text-xs dark:border-slate-600 dark:bg-slate-800"
        />
        <div className="mt-2 flex items-center gap-2">
          <button
            type="button"
            data-testid="memory-save"
            onClick={() => void saveDocument()}
            className="rounded bg-brand-600 px-3 py-1.5 text-sm text-white"
          >
            {t("memory.save")}
          </button>
          {error && <span className="text-xs text-rose-600">{error}</span>}
        </div>
      </div>

      <div className="mb-4 rounded-xl bg-white p-3 shadow-sm dark:bg-slate-900">
        <button
          type="button"
          data-testid="memory-history-toggle"
          onClick={() => setHistoryOpen((open) => !open)}
          className="flex w-full items-center justify-between text-sm font-semibold text-slate-700 dark:text-slate-200"
        >
          <span>
            {t("memory.history")}
            {history && history.versions.length > 0 ? ` (${history.versions.length})` : ""}
          </span>
          <span aria-hidden>{historyOpen ? "▾" : "▸"}</span>
        </button>
        {historyOpen && (
          <div className="mt-2 space-y-1" data-testid="memory-history-list">
            {history === null || history.versions.length === 0 ? (
              <div className="text-xs text-slate-500 dark:text-slate-400">{t("memory.noHistory")}</div>
            ) : (
              history.versions.map((version) => {
                const isCurrent = document?.version === version.version;
                return (
                  <div
                    key={version.item_id}
                    className="flex items-center gap-2 rounded bg-slate-50 p-2 text-xs dark:bg-slate-800"
                  >
                    <span className="font-mono font-semibold text-slate-700 dark:text-slate-200">
                      v{version.version}
                    </span>
                    {isCurrent && (
                      <span className="rounded bg-emerald-100 px-1 text-emerald-700 dark:bg-emerald-900 dark:text-emerald-300">
                        {t("memory.current")}
                      </span>
                    )}
                    <span className="text-slate-400">
                      {new Date(version.created_at).toLocaleString()}
                    </span>
                    <span className="flex-1 truncate text-slate-500 dark:text-slate-400">
                      {version.content.replace(/\s+/g, " ").trim().slice(0, 120)}
                    </span>
                    <button
                      type="button"
                      data-testid={`memory-restore-v${version.version}`}
                      disabled={isCurrent}
                      onClick={() => void restoreVersion(version.version)}
                      className={
                        isCurrent
                          ? "cursor-not-allowed rounded bg-slate-200 px-2 py-1 text-slate-400 dark:bg-slate-700 dark:text-slate-500"
                          : "rounded bg-brand-600 px-2 py-1 text-white"
                      }
                    >
                      {t("memory.restore")}
                    </button>
                  </div>
                );
              })
            )}
          </div>
        )}
      </div>

      <div className="mb-4 rounded-xl bg-white p-3 shadow-sm dark:bg-slate-900">
        <div className="mb-2 text-sm font-semibold text-slate-700 dark:text-slate-200">
          {t("memory.search")}
        </div>
        <div className="flex gap-2">
          <input
            data-testid="memory-search-input"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            onKeyDown={(event) => event.key === "Enter" && void search()}
            placeholder={t("memory.searchPlaceholder")}
            className="flex-1 rounded border border-slate-300 p-2 text-sm dark:border-slate-600 dark:bg-slate-800"
          />
          <button
            type="button"
            data-testid="memory-search-run"
            onClick={() => void search()}
            className="rounded bg-brand-600 px-3 py-2 text-sm text-white"
          >
            {t("memory.search")}
          </button>
        </div>
        <div className="mt-2 space-y-1" data-testid="memory-search-results">
          {hits.map((hit) => (
            <div key={hit.item_id} className="rounded bg-slate-50 p-2 text-xs dark:bg-slate-800">
              <span className="mr-2 rounded bg-slate-200 px-1 text-slate-600 dark:bg-slate-700 dark:text-slate-300">
                {hit.kind}
              </span>
              <span className="text-slate-700 dark:text-slate-200">{hit.content.slice(0, 160)}</span>
              <span className="ml-2 text-slate-400">score {hit.score.toFixed(3)}</span>
            </div>
          ))}
        </div>
      </div>

      <div className="rounded-xl bg-white p-3 shadow-sm dark:bg-slate-900">
        <div className="mb-2 text-sm font-semibold text-slate-700 dark:text-slate-200">
          {t("memory.notes")}
        </div>
        <div className="flex gap-2">
          <input
            data-testid="memory-note-input"
            value={noteDraft}
            onChange={(event) => setNoteDraft(event.target.value)}
            placeholder="add a memory note…"
            className="flex-1 rounded border border-slate-300 p-2 text-sm dark:border-slate-600 dark:bg-slate-800"
          />
          <button
            type="button"
            data-testid="memory-note-add"
            onClick={() => void addNote()}
            className="rounded bg-brand-600 px-3 py-2 text-sm text-white"
          >
            {t("common.save")}
          </button>
        </div>
        <div className="mt-2 space-y-1">
          {notes.map((note) => (
            <div
              key={note.id}
              className="flex items-center gap-2 rounded bg-slate-50 p-2 text-xs dark:bg-slate-800"
            >
              <span className="flex-1 text-slate-700 dark:text-slate-200">{note.content}</span>
              <button
                type="button"
                onClick={async () => {
                  if (!activeTeam) return;
                  await api.deleteMemoryNote(activeTeam.id, note.id);
                  await loadNotes();
                }}
                className="text-rose-600 hover:underline"
              >
                {t("common.delete")}
              </button>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}