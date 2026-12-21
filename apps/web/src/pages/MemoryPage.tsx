/**
 * Memory page (v2.1): TWO compact stacked horizontal bars — no giant
 * permanent textareas.
 *
 * - **SOUL.md** — "You are OvO, an OpenOctopus agent." default, with a
 *   `View / Edit` expandable drawer (versioned editor + save + version
 *   history & restore).
 * - **MEMORY.md** — "Nothing yet — ask OvO for something." default, marked
 *   `Managed by OvO`, with a `View memory` expandable drawer showing a
 *   read-only snapshot + its own version history & restore.
 * - Below: **Pinned Guidance for OvO** — the human-friendly replacement for
 *   "Memory Notes + Semantic Search": inline search, add-note form and the
 *   pinned notes list.
 *
 * Drawer contents stay mounted (hidden when collapsed) so assistive tech and
 * the memory-history regression suite keep every testid.
 */

import { useCallback, useEffect, useState } from "react";

import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import type { MemoryDocument, MemoryDocumentHistory, MemoryNote, MemorySearchHit } from "../lib/types";
import { useTeams } from "../state/teams";

type DocKey = "SOUL.md" | "MEMORY.md";

export function MemoryPage() {
  const { t } = useI18n();
  const { activeTeam } = useTeams();

  const [soulDoc, setSoulDoc] = useState<MemoryDocument | null>(null);
  const [memoryDoc, setMemoryDoc] = useState<MemoryDocument | null>(null);
  const [soulMissing, setSoulMissing] = useState(false);
  const [draft, setDraft] = useState("");

  const [soulOpen, setSoulOpen] = useState(false);
  const [memoryOpen, setMemoryOpen] = useState(false);

  const [soulHistory, setSoulHistory] = useState<MemoryDocumentHistory | null>(null);
  const [memoryHistory, setMemoryHistory] = useState<MemoryDocumentHistory | null>(null);
  const [soulHistoryOpen, setSoulHistoryOpen] = useState(false);
  const [memoryHistoryOpen, setMemoryHistoryOpen] = useState(false);

  const [notes, setNotes] = useState<MemoryNote[]>([]);
  const [noteDraft, setNoteDraft] = useState("");
  const [query, setQuery] = useState("");
  const [hits, setHits] = useState<MemorySearchHit[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);

  const loadDocument = useCallback(
    async (key: DocKey) => {
      if (!activeTeam) return;
      try {
        const doc = await api.getMemoryDocument(activeTeam.id, key);
        if (key === "SOUL.md") {
          setSoulDoc(doc);
          setSoulMissing(false);
          setDraft(doc.content);
        } else {
          setMemoryDoc(doc);
        }
      } catch {
        // A team may have no version yet — a CLEAN empty state, not an error.
        if (key === "SOUL.md") {
          setSoulDoc(null);
          setSoulMissing(true);
          setDraft("");
        } else {
          setMemoryDoc(null);
        }
      }
    },
    [activeTeam],
  );

  const loadHistory = useCallback(
    async (key: DocKey) => {
      if (!activeTeam) return;
      try {
        const history = await api.getMemoryDocumentHistory(activeTeam.id, key);
        const safe = {
          document_key: history?.document_key ?? key,
          versions: Array.isArray(history?.versions) ? history.versions : [],
        };
        if (key === "SOUL.md") setSoulHistory(safe);
        else setMemoryHistory(safe);
      } catch {
        if (key === "SOUL.md") setSoulHistory(null);
        else setMemoryHistory(null);
      }
    },
    [activeTeam],
  );

  const loadNotes = useCallback(async () => {
    if (!activeTeam) return;
    try {
      const list = await api.memoryNotes(activeTeam.id);
      setNotes(Array.isArray(list) ? list : []);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [activeTeam]);

  useEffect(() => {
    void loadDocument("SOUL.md");
    void loadDocument("MEMORY.md");
  }, [loadDocument]);

  useEffect(() => {
    void loadHistory("SOUL.md");
    void loadHistory("MEMORY.md");
  }, [loadHistory]);

  useEffect(() => {
    void loadNotes();
  }, [loadNotes]);

  const saveDocument = useCallback(async () => {
    if (!activeTeam) return;
    try {
      await api.putMemoryDocument(activeTeam.id, "SOUL.md", draft);
      setStatusMessage(t("memory.saved"));
      window.setTimeout(() => setStatusMessage(null), 2000);
      await loadDocument("SOUL.md");
      await loadHistory("SOUL.md");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [activeTeam, draft, loadDocument, loadHistory, t]);

  const restoreVersion = useCallback(
    async (key: DocKey, version: number) => {
      if (!activeTeam) return;
      if (!window.confirm(t("memory.restoreConfirm"))) return;
      try {
        await api.restoreMemoryDocumentVersion(activeTeam.id, key, version);
        await loadDocument(key);
        await loadHistory(key);
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      }
    },
    [activeTeam, loadDocument, loadHistory, t],
  );

  const addNote = useCallback(async () => {
    if (!activeTeam || !noteDraft.trim()) return;
    try {
      await api.addMemoryNote(activeTeam.id, noteDraft.trim());
      setNoteDraft("");
      await loadNotes();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [activeTeam, noteDraft, loadNotes]);

  const search = useCallback(async () => {
    if (!activeTeam || !query.trim()) return;
    try {
      const result = await api.searchMemory(activeTeam.id, query.trim());
      setHits(Array.isArray(result) ? result : []);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [activeTeam, query]);

  const soulPreview = soulDoc?.content ?? t("memory.soulDefault");
  const memoryPreview = memoryDoc?.content ?? t("memory.memoryDefault");

  const renderHistoryList = (
    key: DocKey,
    history: MemoryDocumentHistory | null,
    currentVersion: number | null | undefined,
    listTestId: string,
    restorePrefix: string,
  ) => (
    <div className="mt-2 space-y-1" data-testid={listTestId}>
      {history === null || history.versions.length === 0 ? (
        <div className="text-xs" style={{ color: "var(--ink-muted)" }}>
          {t("memory.noHistory")}
        </div>
      ) : (
        history.versions.map((version) => {
          const isCurrent = currentVersion === version.version;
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
                data-testid={`${restorePrefix}-v${version.version}`}
                disabled={isCurrent}
                onClick={() => void restoreVersion(key, version.version)}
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
  );

  return (
    <div className="h-full overflow-auto" data-testid="memory-page">
      <div className="mx-auto w-full max-w-5xl px-4 py-5">
        {/* -- Bar 1: SOUL.md (View / Edit) ---------------------------------------- */}
        <div className="ovo-panel mb-2 p-3">
          <button
            type="button"
            data-testid="memory-doc-SOUL.md"
            aria-expanded={soulOpen}
            onClick={() => setSoulOpen((current) => !current)}
            className="flex w-full items-center gap-2 text-left"
            style={{ background: "transparent", border: "none", cursor: "pointer" }}
          >
            <span className="text-sm font-semibold shrink-0" style={{ color: "var(--ink-primary)" }}>
              {t("memory.soul")}
            </span>
            {soulDoc && (
              <span className="ovo-badge shrink-0">v{soulDoc.version}</span>
            )}
            <span className="min-w-0 flex-1 truncate text-xs" style={{ color: "var(--ink-muted)" }}>
              {soulPreview}
            </span>
            <span className="ovo-badge ovo-badge-accent shrink-0">
              {soulOpen ? t("memory.hide") : t("memory.viewEdit")}
            </span>
          </button>
          <div hidden={!soulOpen} className="mt-2.5">
            {soulMissing && (
              <div
                className="mb-2 text-xs"
                style={{ color: "var(--ink-muted)" }}
                data-testid="memory-doc-empty"
              >
                {t("memory.emptyDoc")}
              </div>
            )}
            <label htmlFor="memory-editor" className="ovo-label">
              {t("memory.soul")}
            </label>
            <p className="ovo-hint" style={{ marginTop: 0, marginBottom: "0.5rem" }}>
              {t("memory.docHint")}
            </p>
            <textarea
              id="memory-editor"
              data-testid="memory-editor"
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
              rows={6}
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

            {/* Version history & restore (SOUL.md) */}
            <div className="mt-3" style={{ borderTop: "1px solid var(--border)", paddingTop: "0.7rem" }}>
              <button
                type="button"
                data-testid="memory-history-toggle"
                onClick={() => setSoulHistoryOpen((open) => !open)}
                aria-expanded={soulHistoryOpen}
                className="flex w-full items-center justify-between text-xs font-semibold"
                style={{ background: "transparent", border: "none", cursor: "pointer", color: "var(--ink-secondary)" }}
              >
                <span>
                  {t("memory.history")}
                  {soulHistory && soulHistory.versions.length > 0
                    ? ` (${soulHistory.versions.length})`
                    : ""}
                </span>
                <span aria-hidden>{soulHistoryOpen ? "▾" : "▸"}</span>
              </button>
              {soulHistoryOpen &&
                renderHistoryList("SOUL.md", soulHistory, soulDoc?.version, "memory-history-list", "memory-restore")}
            </div>
          </div>
        </div>

        {/* -- Bar 2: MEMORY.md (View memory, Managed by OvO) ---------------------- */}
        <div className="ovo-panel mb-4 p-3">
          <button
            type="button"
            data-testid="memory-doc-MEMORY.md"
            aria-expanded={memoryOpen}
            onClick={() => setMemoryOpen((current) => !current)}
            className="flex w-full items-center gap-2 text-left"
            style={{ background: "transparent", border: "none", cursor: "pointer" }}
          >
            <span className="text-sm font-semibold shrink-0" style={{ color: "var(--ink-primary)" }}>
              {t("memory.memory")}
            </span>
            {memoryDoc && (
              <span className="ovo-badge shrink-0">v{memoryDoc.version}</span>
            )}
            <span className="ovo-badge shrink-0" style={{ backgroundColor: "var(--info-soft)", color: "var(--info)" }}>
              {t("memory.managedByOvo")}
            </span>
            <span className="min-w-0 flex-1 truncate text-xs" style={{ color: "var(--ink-muted)" }}>
              {memoryPreview}
            </span>
            <span className="ovo-badge ovo-badge-accent shrink-0">
              {memoryOpen ? t("memory.hide") : t("memory.viewMemory")}
            </span>
          </button>
          <div hidden={!memoryOpen} className="mt-2.5">
            <div className="mb-1 text-xs font-semibold" style={{ color: "var(--ink-muted)" }}>
              {t("memory.readOnly")}
            </div>
            <pre
              data-testid="memory-memory-snapshot"
              className="ovo-inset whitespace-pre-wrap break-words p-3 font-mono text-xs"
              style={{ color: "var(--code-ink)" }}
            >
              {memoryPreview}
            </pre>

            {/* Version history & restore (MEMORY.md) */}
            <div className="mt-3">
              <button
                type="button"
                data-testid="memory-memory-history-toggle"
                onClick={() => setMemoryHistoryOpen((open) => !open)}
                aria-expanded={memoryHistoryOpen}
                className="flex w-full items-center justify-between text-xs font-semibold"
                style={{ background: "transparent", border: "none", cursor: "pointer", color: "var(--ink-secondary)" }}
              >
                <span>
                  {t("memory.history")}
                  {memoryHistory && memoryHistory.versions.length > 0
                    ? ` (${memoryHistory.versions.length})`
                    : ""}
                </span>
                <span aria-hidden>{memoryHistoryOpen ? "▾" : "▸"}</span>
              </button>
              {memoryHistoryOpen &&
                renderHistoryList(
                  "MEMORY.md",
                  memoryHistory,
                  memoryDoc?.version,
                  "memory-memory-history-list",
                  "memory-memory-restore",
                )}
            </div>
          </div>
        </div>

        {/* -- Pinned Guidance for OvO ---------------------------------------------- */}
        <div className="ovo-panel p-3.5">
          <div className="text-sm font-semibold" style={{ color: "var(--ink-primary)" }}>
            {t("memory.pinnedGuidance")}
          </div>
          <p className="ovo-hint" style={{ marginTop: 0, marginBottom: "0.6rem" }}>
            {t("memory.pinnedHint")}
          </p>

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

          <div className="mt-3" style={{ borderTop: "1px solid var(--border)", paddingTop: "0.8rem" }}>
            <label htmlFor="memory-note-input" className="ovo-label">
              {t("memory.notes")}
            </label>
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
                placeholder={t("memory.noteHint")}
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
    </div>
  );
}