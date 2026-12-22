/**
 * Co-Browser collaborative dock (desktop only): a right-side flex column
 * beside chat/pages. Hosts the native WebContentsView viewport (bounds are
 * reported from a ResizeObserver), a tab strip, browser chrome toolbar, and
 * the collaboration status banner (human takeover ↔ hand back to OvO).
 *
 * Standalone web renders nothing: everything gates on `window.ovoDesktop`.
 */

import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type Dispatch,
  type PointerEvent as ReactPointerEvent,
  type SetStateAction,
} from "react";

import { useI18n } from "../lib/i18n";
import {
  useDesktop,
  type CoBrowserStateOut,
  type DesktopApi,
} from "../lib/desktop";
import { CoBrowserImportModal } from "./CoBrowserImportModal";

function clampPercent(value: number): number {
  return Math.min(75, Math.max(20, value));
}

function takeoverFallback(t: (key: string) => string, reason?: string | null): string {
  switch (reason) {
    case "captcha":
    case "2fa":
    case "payment":
    case "login":
    case "human_input":
    case "manual":
      return t(`cobrowser.reason.${reason}`);
    default:
      return t("cobrowser.reason.manual");
  }
}

export function CoBrowserDock() {
  const { available, api } = useDesktop();
  const [state, setState] = useState<CoBrowserStateOut | null>(null);

  const refresh = useCallback(async () => {
    if (!api) return;
    try {
      const next = await api.cobrowserState();
      if (next) setState(next);
    } catch {
      // Non-fatal: the dock simply stays hidden until the next event.
    }
  }, [api]);

  useEffect(() => {
    if (!api) return undefined;
    void refresh();
    const unsubscribe = api.onCoBrowserStatus?.(() => {
      void refresh();
    });
    return () => {
      unsubscribe?.();
    };
  }, [api, refresh]);

  if (!available || !api || !state?.visible) return null;

  return <CoBrowserDockBody api={api} state={state} setState={setState} />;
}

function CoBrowserDockBody({
  api,
  state,
  setState,
}: {
  api: DesktopApi;
  state: CoBrowserStateOut;
  setState: Dispatch<SetStateAction<CoBrowserStateOut | null>>;
}) {
  const { t } = useI18n();
  const viewportRef = useRef<HTMLDivElement | null>(null);
  const initialActiveTab = state.tabs.find((tab) => tab.active) ?? state.tabs[0] ?? null;
  const [urlInput, setUrlInput] = useState(() =>
    initialActiveTab && initialActiveTab.url && initialActiveTab.url !== "about:blank"
      ? initialActiveTab.url
      : "",
  );
  const [dragWidth, setDragWidth] = useState<number | null>(null);
  const [importOpen, setImportOpen] = useState(false);

  const apply = useCallback(
    async (promise: Promise<CoBrowserStateOut>) => {
      try {
        const next = await promise;
        if (next) setState(next);
      } catch {
        // Non-fatal: the next status event refreshes the dock.
      }
    },
    [setState],
  );

  const activeTab = state.tabs.find((tab) => tab.active) ?? state.tabs[0] ?? null;
  const activeTabId = activeTab?.id ?? "";
  const activeTabUrl = activeTab?.url ?? "";

  useEffect(() => {
    setUrlInput(activeTabUrl === "about:blank" ? "" : activeTabUrl);
  }, [activeTabId, activeTabUrl]);

  // Report the viewport host's exact on-screen rect to the native view.
  useEffect(() => {
    const element = viewportRef.current;
    if (!element) return undefined;
    let disposed = false;

    const sendBounds = () => {
      if (disposed) return;
      const rect = element.getBoundingClientRect();
      const bounds = {
        x: Math.round(rect.left),
        y: Math.round(rect.top),
        width: Math.max(0, Math.round(rect.width)),
        height: Math.max(0, Math.round(rect.height)),
      };
      void Promise.resolve(api.cobrowserSetBounds(bounds)).catch(() => undefined);
    };

    sendBounds();
    let observer: ResizeObserver | null = null;
    if (typeof ResizeObserver !== "undefined") {
      observer = new ResizeObserver(() => sendBounds());
      observer.observe(element);
    }
    window.addEventListener("resize", sendBounds);

    return () => {
      disposed = true;
      observer?.disconnect();
      window.removeEventListener("resize", sendBounds);
      void Promise.resolve(api.cobrowserSetBounds(null)).catch(() => undefined);
    };
  }, [api]);

  const handleSplitterPointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return;
    event.preventDefault();
    const startX = event.clientX;
    const startWidth = state.widthPercent;
    const viewportWidth =
      typeof window !== "undefined" && window.innerWidth > 0 ? window.innerWidth : 1000;
    let latest = startWidth;

    const onMove = (moveEvent: PointerEvent) => {
      const delta = ((startX - moveEvent.clientX) / viewportWidth) * 100;
      latest = clampPercent(startWidth + delta);
      setDragWidth(latest);
    };
    const cleanup = () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onUp);
    };
    const onUp = () => {
      cleanup();
      setDragWidth(null);
      void apply(api.cobrowserSetWidth(Math.round(latest)));
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onUp);
  };

  const widthPercent = dragWidth ?? state.widthPercent;

  const submitUrl = () => {
    const target = urlInput.trim();
    if (!target) return;
    void apply(api.cobrowserNavigate(target));
  };

  return (
    <aside
      data-testid="cobrowser-dock"
      className="relative flex h-full min-h-0 shrink-0 flex-col"
      style={{
        width: `${widthPercent}%`,
        minWidth: 240,
        maxWidth: "75vw",
        backgroundColor: "var(--bg-surface)",
        borderLeft: "1px solid var(--border)",
      }}
    >
      <div
        data-testid="cobrowser-splitter"
        role="separator"
        aria-orientation="vertical"
        aria-label={t("cobrowser.width")}
        onPointerDown={handleSplitterPointerDown}
        className="absolute inset-y-0 left-0 z-10 w-1 cursor-col-resize"
        style={{ backgroundColor: "transparent" }}
      />

      {/* Tab strip */}
      <div
        data-testid="cobrowser-tabs"
        className="flex shrink-0 items-center gap-1 overflow-x-auto px-2 pt-2"
      >
        {state.tabs.map((tab) => (
          <div
            key={tab.id}
            data-testid={`cobrowser-tab-${tab.id}`}
            className="flex min-w-0 max-w-[200px] items-center gap-1 rounded-t-lg px-2 py-1 text-xs"
            style={{
              backgroundColor: tab.active ? "var(--bg-canvas)" : "transparent",
              color: tab.active ? "var(--ink-primary)" : "var(--ink-muted)",
              borderTop: tab.active ? "2px solid var(--accent)" : "2px solid transparent",
            }}
          >
            <button
              type="button"
              data-testid={`cobrowser-tab-select-${tab.id}`}
              onClick={() => void apply(api.cobrowserTabActivate(tab.id))}
              className="flex min-w-0 flex-1 items-center gap-1.5 text-left"
              style={{ background: "transparent", border: "none", padding: 0, color: "inherit" }}
            >
              {tab.loading && (
                <span
                  aria-hidden
                  className="h-1.5 w-1.5 shrink-0 animate-pulse rounded-full"
                  style={{ backgroundColor: "var(--accent)" }}
                />
              )}
              <span className="truncate">{tab.title || t("cobrowser.newTab")}</span>
            </button>
            <button
              type="button"
              data-testid={`cobrowser-tab-close-${tab.id}`}
              aria-label={t("cobrowser.closeTab")}
              title={t("cobrowser.closeTab")}
              onClick={(event) => {
                event.stopPropagation();
                void apply(api.cobrowserTabClose(tab.id));
              }}
              className="rounded px-1 text-[11px] leading-none"
              style={{ background: "transparent", border: "none", color: "inherit" }}
            >
              ×
            </button>
          </div>
        ))}
        <button
          type="button"
          data-testid="cobrowser-tab-new"
          aria-label={t("cobrowser.newTab")}
          title={t("cobrowser.newTab")}
          onClick={() => void apply(api.cobrowserTabOpen())}
          className="shrink-0 rounded px-1.5 py-1 text-xs"
          style={{
            background: "transparent",
            border: "none",
            color: "var(--ink-secondary)",
          }}
        >
          +
        </button>
      </div>

      {/* Browser chrome toolbar */}
      <div
        className="flex shrink-0 items-center gap-1 px-2 py-1.5"
        style={{ borderBottom: "1px solid var(--border)" }}
      >
        <button
          type="button"
          data-testid="cobrowser-back"
          aria-label={t("cobrowser.back")}
          title={t("cobrowser.back")}
          onClick={() => void apply(api.cobrowserGoBack())}
          className="ovo-btn-ghost text-xs"
          style={{ padding: "0.15rem 0.4rem" }}
        >
          ←
        </button>
        <button
          type="button"
          data-testid="cobrowser-forward"
          aria-label={t("cobrowser.forward")}
          title={t("cobrowser.forward")}
          onClick={() => void apply(api.cobrowserGoForward())}
          className="ovo-btn-ghost text-xs"
          style={{ padding: "0.15rem 0.4rem" }}
        >
          →
        </button>
        <button
          type="button"
          data-testid="cobrowser-reload"
          aria-label={t("cobrowser.reload")}
          title={t("cobrowser.reload")}
          onClick={() => void apply(api.cobrowserReload())}
          className="ovo-btn-ghost text-xs"
          style={{ padding: "0.15rem 0.4rem" }}
        >
          ↻
        </button>
        <form
          className="min-w-0 flex-1"
          onSubmit={(event) => {
            event.preventDefault();
            submitUrl();
          }}
        >
          <input
            type="text"
            data-testid="cobrowser-url"
            aria-label={t("cobrowser.urlPlaceholder")}
            placeholder={t("cobrowser.urlPlaceholder")}
            value={urlInput}
            onChange={(event) => setUrlInput(event.target.value)}
            className="ovo-input ovo-input-sm w-full text-xs"
          />
        </form>
        <button
          type="button"
          data-testid="cobrowser-send-context"
          onClick={() => {
            void Promise.resolve(api.cobrowserSendContext("page")).catch(() => undefined);
          }}
          className="ovo-btn-ghost shrink-0 text-[11px]"
          style={{ padding: "0.15rem 0.4rem" }}
        >
          {t("cobrowser.sendToOvo")}
        </button>
        <button
          type="button"
          data-testid="cobrowser-import-open"
          onClick={() => setImportOpen(true)}
          className="ovo-btn-ghost shrink-0 text-[11px]"
          style={{ padding: "0.15rem 0.4rem" }}
        >
          {t("cobrowser.import.open")}
        </button>
        <button
          type="button"
          data-testid="cobrowser-open-external"
          onClick={() => void apply(api.cobrowserOpenExternal())}
          className="ovo-btn-ghost shrink-0 text-[11px]"
          style={{ padding: "0.15rem 0.4rem" }}
        >
          {t("cobrowser.openExternal")}
        </button>
        <button
          type="button"
          data-testid="cobrowser-close"
          aria-label={t("cobrowser.closeDock")}
          title={t("cobrowser.closeDock")}
          onClick={() => void apply(api.cobrowserSetVisible(false))}
          className="ovo-btn-ghost shrink-0 text-xs"
          style={{ padding: "0.15rem 0.4rem" }}
        >
          ×
        </button>
      </div>

      {/* Collaboration status banner */}
      {state.takeover === "human_takeover" ? (
        <div
          role="status"
          data-testid="cobrowser-takeover-banner"
          className="flex shrink-0 flex-wrap items-center gap-2 px-3 py-2 text-xs"
          style={{
            backgroundColor: "var(--warn-soft)",
            color: "var(--ink-primary)",
            borderBottom: "1px solid var(--border)",
          }}
        >
          <span className="min-w-0 flex-1">
            {state.takeoverDetail || takeoverFallback(t, state.takeoverReason)}
          </span>
          <button
            type="button"
            data-testid="cobrowser-handback"
            onClick={() => void apply(api.cobrowserHandBack())}
            className="ovo-btn-primary shrink-0 text-xs"
          >
            {t("cobrowser.handBackDone")}
          </button>
        </div>
      ) : state.agentLabel ? (
        <div
          role="status"
          data-testid="cobrowser-agent-banner"
          className="flex shrink-0 items-center gap-2 px-3 py-1.5 text-[11px]"
          style={{
            backgroundColor: "var(--accent-soft)",
            color: "var(--accent-ink)",
            borderBottom: "1px solid var(--border)",
          }}
        >
          <span className="min-w-0 flex-1 truncate">OvO · {state.agentLabel}</span>
          <button
            type="button"
            data-testid="cobrowser-dock-takeover"
            onClick={() => void apply(api.cobrowserTakeover())}
            className="ovo-btn-ghost shrink-0 text-[11px]"
            style={{ padding: "0.1rem 0.4rem" }}
          >
            {t("cobrowser.takeoverShort")}
          </button>
        </div>
      ) : null}

      {/* Native WebContentsView host */}
      <div
        ref={viewportRef}
        data-testid="cobrowser-viewport"
        className="relative min-h-0 flex-1"
        style={{ backgroundColor: "var(--bg-surface)" }}
      >
        {(!activeTab || activeTab.loading) && (
          <div
            aria-hidden
            className="pointer-events-none absolute inset-0 flex items-center justify-center text-[11px]"
            style={{
              backgroundColor: "var(--bg-surface)",
              color: "var(--ink-muted)",
            }}
          >
            {t("cobrowser.loading")}
          </div>
        )}
      </div>

      <CoBrowserImportModal
        open={importOpen}
        api={api}
        onClose={() => setImportOpen(false)}
      />
    </aside>
  );
}
