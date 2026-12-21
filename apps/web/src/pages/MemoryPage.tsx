/**
 * Memory page: versioned SOUL.md / MEMORY.md + notes + hybrid semantic search.
 *
 * Step 6: centered max-w-5xl layout, explicit labels, and a GRACEFUL empty
 * state when a document has no versions yet (404) — never a red error banner.
 * Step 5B version history & rollback are preserved intact.
 */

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
  const [docMissing, setDocMissing] = useState(false);
  const [draft, setDraft] = useState("");
  const [notes, setNotes] = useState<MemoryNote[]>([]);
  const [noteDraft, setNoteDraft] = useState("");
  const [query, setQuery] = useState("");
  const [hits, setHits] = useState<MemorySearchHit[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [history, setHistory] = useState<MemoryDocumentHistory | null>(null);
  const [historyOpen, setHistoryOpen] = useState(false);

  const loadDocument = useCallback(async () => {
    if (!activeTeam) return;
    try {
      const doc = await api.getMemoryDocument(activeTeam.id, docKey);
      setDocument(doc);
      setDocMissing(false);
      setDraft(doc.content);
    } catch {
      // A team may have no version yet — a CLEAN empty state, not an error.
      setDocument(null);
      setDocMissing(true);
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
    setStatusMessage(t("memory.saved"));
    window.setTimeout(() => setStatusMessage(null), 2000);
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
    <div className="h-full overflow-auto" data-testid="memory-page">
      <div className="mx-auto w-full max-w-5xl px-4 py-5">
        <div className="mb-3 flex gap-2">
          {(["SOUL.md", "MEMORY.md"] as const).map((key) => (
            <button
              key={key}
              type="button"
              data-testid={`memory-doc-${key}`}
              onClick={() => setDocKey(key)}
              className="ovo-btn text-xs"
              style={
                key === docKey
                  ? {
                      backgroundColor: "var(--accent-soft)",
                      borderColor: "var(--accent)",
                      color: "var(--accent-ink)",
                    }
                  : undefined
              }
            >
              {t(key === "SOUL.md" ? "memory.soul" : "memory.memory")}
              {document && key === docKey ? ` (v${document.version})` : ""}
            </button>
          ))}
        </div>

        {docMissing && (
          <div
            className="ovo-panel mb-3 px-4 py-2.5 text-xs"
            style={{ color: "var(--ink-muted)" }}
            data-testid="memory-doc-empty"
          >
            {t("memory.emptyDoc")}
          </div>
        )}

        <div className="ovo-panel mb-4 p-3.5">
          <label htmlFor="memory-editor" className="ovo-label">
            {docKey}
          </label>
          <p className="ovo-hint" style={{ marginTop: 0, marginBottom: "0.5rem" }}>
            {t("memory.docHint")}
          </p>
          <textarea
            id="memory-editor"
            data-testid="memory-editor"
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            rows={10}
            className="ovo-input font-mono text-xs"
          />
          <div className="mt-2 flex items-center gap-2">
            <button
              type="button"
              data-testid="memory-save"
              onClick={() => void saveDocument()}
              className="ovo-btn-primary text-xs"
            >
              {t("memory.save")}
            </button>
            {statusMessage && (
              <span className="text-xs" style={{ color: "var(--ok)" }} data-testid="memory-status">
                {statusMessage}
              </span>
            )}
            {error && (
              <span className="text-xs" style={{ color: "var(--danger)" }}>
                {error}
              </span>
            )}
          </div>
        </div>

        <div className="ovo-panel mb-4 p-3.5">
          <button
            type="button"
            data-testid="memory-history-toggle"
            onClick={() => setHistoryOpen((open) => !open)}
            className="flex w-full items-center justify-between text-sm font-semibold"
            style={{ background: "transparent", border: "none", cursor: "pointer", color: "var(--ink-primary)" }}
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
                <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
                  {t("memory.noHistory")}
                </div>
              ) : (
                history.versions.map((version) => {
                  const isCurrent = document?.version === version.version;
                  return (
                    <div
                      key={version.item_id}
                      className="ovo-inset flex flex-wrap items-center gap-2 px-2.5 py-1.5 text-xs"
                    >
                      <span className="font-mono font-semibold" style={{ color: "var(--ink-primary)" }}>
                        v{version.version}
                      </span>
                      {isCurrent && (
                        <span className="ovo-badge" style={{ backgroundColor: "var(--ok-soft)", color: "var(--ok)" }}>
                          {t("memory.current")}
                        </span>
                      )}
                      <span style={{ color: "var(--ink-muted)" }}>
                        {new Date(version.created_at).toLocaleString()}
                      </span>
                      <span className="min-w-0 flex-1 truncate" style={{ color: "var(--ink-secondary)" }}>
                        {version.content.replace(/\s+/g, " ").trim().slice(0, 120)}
                      </span>
                      <button
                        type="button"
                        data-testid={`memory-restore-v${version.version}`}
                        disabled={isCurrent}
                        onClick={() => void restoreVersion(version.version)}
                        className={isCurrent ? "ovo-btn text-xs" : "ovo-btn-primary text-xs"}
                        style={{ padding: "0.15rem 0.55rem" }}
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

        <div className="ovo-panel mb-4 p-3.5">
          <label htmlFor="memory-search-input" className="ovo-label">
            {t("memory.search")}
          </label>
          <div className="flex gap-2">
            <input
              id="memory-search-input"
              data-testid="memory-search-input"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                  event.preventDefault();
                  void search();
                }
              }}
              placeholder={t("memory.searchPlaceholder")}
              className="ovo-input"
            />
            <button
              type="button"
              data-testid="memory-search-run"
              onClick={() => void search()}
              className="ovo-btn-primary text-xs"
            >
              {t("memory.search")}
            </button>
          </div>
          <div className="mt-2 space-y-1" data-testid="memory-search-results">
            {hits.map((hit) => (
              <div
                key={hit.item_id}
                className="ovo-inset px-2.5 py-1.5 text-xs"
                style={{ color: "var(--ink-secondary)" }}
              >
                <span className="ovo-badge mr-2">{hit.kind}</span>
                <span style={{ color: "var(--ink-primary)" }}>{hit.content.slice(0, 160)}</span>
                <span className="ml-2" style={{ color: "var(--ink-muted)" }}>
                  score {hit.score.toFixed(3)}
                </span>
              </div>
            ))}
          </div>
        </div>

        <div className="ovo-panel p-3.5">
          <label htmlFor="memory-note-input" className="ovo-label">
            {t("memory.notes")}
          </label>
          <p className="ovo-hint" style={{ marginTop: 0, marginBottom: "0.5rem" }}>
            {t("memory.noteHint")}
          </p>
          <div className="flex gap-2">
            <input
              id="memory-note-input"
              data-testid="memory-note-input"
              value={noteDraft}
              onChange={(event) => setNoteDraft(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                  event.preventDefault();
                  void addNote();
                }
              }}
              placeholder={t("memory.searchPlaceholder")}
              className="ovo-input"
            />
            <button
              type="button"
              data-testid="memory-note-add"
              disabled={!noteDraft.trim()}
              onClick={() => void addNote()}
              className="ovo-btn-primary text-xs"
            >
              {t("common.save")}
            </button>
          </div>
          <div className="mt-2 space-y-1">
            {notes.map((note) => (
              <div
                key={note.id}
                className="ovo-inset flex items-center gap-2 px-2.5 py-1.5 text-xs"
              >
                <span className="min-w-0 flex-1" style={{ color: "var(--ink-primary)" }}>
                  {note.content}
                </span>
                <button
                  type="button"
                  onClick={async () => {
                    if (!activeTeam) return;
                    await api.deleteMemoryNote(activeTeam.id, note.id);
                    await loadNotes();
                  }}
                  className="ovo-btn-ghost ovo-btn-danger text-xs"
                  style={{ padding: "0.1rem 0.45rem" }}
                >
                  {t("common.delete")}
                </button>
              </div>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}