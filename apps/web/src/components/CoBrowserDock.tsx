/**
 * Co-Browser collaborative dock (desktop only): a right-side flex column
 * beside chat/pages. Hosts the native WebContentsView viewport (bounds are
 * reported from a ResizeObserver), a tab strip, a compact icon toolbar, the
 * collaboration status banner (human takeover ↔ hand back to OvO), and the
 * element comment bar shown after picking an element with the native CDP
 * element picker.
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
  type ReactNode,
  type SetStateAction,
} from "react";
import { useLocation, useNavigate } from "react-router-dom";

import { useI18n } from "../lib/i18n";
import {
  useDesktop,
  type CoBrowserPickedElementOut,
  type CoBrowserStateOut,
  type DesktopApi,
} from "../lib/desktop";
import {
  buildCoBrowserElementContext,
  handOffCoBrowserContext,
} from "../lib/cobrowserContext";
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

// -- crisp 16px glyphs (stroke = currentColor) ----------------------------------

function Icon({ children }: { children: ReactNode }) {
  return (
    <svg
      viewBox="0 0 16 16"
      width={16}
      height={16}
      fill="none"
      stroke="currentColor"
      strokeWidth={1.6}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className="shrink-0"
    >
      {children}
    </svg>
  );
}

const ICON_BACK = (
  <Icon>
    <path d="M9.5 3.5 5 8l4.5 4.5" />
  </Icon>
);
const ICON_FORWARD = (
  <Icon>
    <path d="m6.5 3.5 4.5 4.5-4.5 4.5" />
  </Icon>
);
const ICON_RELOAD = (
  <Icon>
    <path d="M13 8a5 5 0 1 1-1.6-3.7" />
    <path d="M13 2.5V5h-2.5" />
  </Icon>
);
const ICON_CROSSHAIR = (
  <Icon>
    <circle cx={8} cy={8} r={3.25} />
    <path d="M8 1.75v2.5M8 11.75v2.5M1.75 8h2.5M11.75 8h2.5" />
  </Icon>
);
const ICON_SEND = (
  <Icon>
    <path d="M14 2 7.5 8.5" />
    <path d="m14 2-4.2 12-2.3-5.5L2 6.2 14 2z" />
  </Icon>
);
const ICON_KEY = (
  <Icon>
    <circle cx={5.5} cy={10.5} r={2.75} />
    <path d="m7.5 8.5 6-6M11 5l2 2M8.8 7.2l1.5 1.5" />
  </Icon>
);
const ICON_EXTERNAL = (
  <Icon>
    <path d="M9 2.5h4.5V7" />
    <path d="M13.5 2.5 7 9" />
    <path d="M11.5 9.5V13a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1V5.5a1 1 0 0 1 1-1h3.5" />
  </Icon>
);
const ICON_CLOSE = (
  <Icon>
    <path d="m4 4 8 8M12 4l-8 8" />
  </Icon>
);

interface IconButtonProps {
  testId: string;
  label: string;
  onClick: () => void;
  icon: ReactNode;
  /** Renders the pressed state (accent tint) for toggle buttons. */
  active?: boolean;
}

/** Fixed-size (24px) toolbar button: never grows, never wraps, never clips. */
function IconButton({ testId, label, onClick, icon, active }: IconButtonProps) {
  const isActive = active === true;
  return (
    <button
      type="button"
      data-testid={testId}
      aria-label={label}
      title={label}
      aria-pressed={active === undefined ? undefined : isActive}
      onClick={onClick}
      className="ovo-btn-ghost shrink-0"
      style={{
        height: 24,
        width: 24,
        padding: 0,
        borderRadius: 6,
        ...(isActive
          ? {
              backgroundColor: "var(--accent-soft)",
              color: "var(--accent-ink)",
            }
          : null),
      }}
    >
      {icon}
    </button>
  );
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
  const navigate = useNavigate();
  const location = useLocation();
  const viewportRef = useRef<HTMLDivElement | null>(null);
  const initialActiveTab = state.tabs.find((tab) => tab.active) ?? state.tabs[0] ?? null;
  const [urlInput, setUrlInput] = useState(() =>
    initialActiveTab && initialActiveTab.url && initialActiveTab.url !== "about:blank"
      ? initialActiveTab.url
      : "",
  );
  const [dragWidth, setDragWidth] = useState<number | null>(null);
  const [importOpen, setImportOpen] = useState(false);
  const [picked, setPicked] = useState<CoBrowserPickedElementOut | null>(null);
  const [comment, setComment] = useState("");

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
  const inspectActive = state.inspectActive === true;

  // Sync the address bar only when the active tab actually changes. The
  // initial value already derives from the tab, so a mount-time sync would
  // only risk clobbering a URL the user started typing right away.
  const lastSyncedTab = useRef(`${activeTabId}\n${activeTabUrl}`);
  useEffect(() => {
    const key = `${activeTabId}\n${activeTabUrl}`;
    if (key === lastSyncedTab.current) return;
    lastSyncedTab.current = key;
    setUrlInput(activeTabUrl === "about:blank" ? "" : activeTabUrl);
  }, [activeTabId, activeTabUrl]);

  // The picked element belongs to one page: switching tabs closes the bar
  // (the main process drops the highlight at the same time).
  useEffect(() => {
    setPicked(null);
    setComment("");
  }, [activeTabId]);

  // Native element picker results arrive from the main process.
  useEffect(() => {
    if (!api.onCoBrowserElementPicked) return undefined;
    return api.onCoBrowserElementPicked((element) => {
      if (!element || typeof element !== "object") return;
      setComment("");
      setPicked(element);
    });
  }, [api]);

  const closeCommentBar = useCallback(() => {
    void Promise.resolve(api.cobrowserInspectClear?.()).catch(() => undefined);
    setPicked(null);
    setComment("");
  }, [api]);

  // Esc anywhere in the shell cancels the pending pick.
  useEffect(() => {
    if (!picked) return undefined;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        closeCommentBar();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [picked, closeCommentBar]);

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

  const toggleInspect = () => {
    const next = inspectActive
      ? api.cobrowserInspectCancel?.()
      : api.cobrowserInspectStart?.();
    if (next) void apply(Promise.resolve(next));
  };

  const submitComment = () => {
    if (!picked) return;
    const payload = buildCoBrowserElementContext(picked, comment);
    handOffCoBrowserContext(payload);
    // Same hand-off as Layout's IPC path: jump to chat from any other route.
    if (location.pathname !== "/chat") navigate("/chat");
    closeCommentBar();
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

      {/* Tab strip: tabs scroll on the left; page actions stay pinned right. */}
      <div
        data-testid="cobrowser-tabs"
        className="flex shrink-0 items-center gap-1 px-2 pt-2"
      >
        <div className="flex min-w-0 flex-1 items-center gap-1 overflow-x-auto">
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
                className="shrink-0 rounded px-1 text-[11px] leading-none"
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
            className="ovo-btn-ghost shrink-0 text-xs"
            style={{ height: 22, width: 22, padding: 0, borderRadius: 6 }}
          >
            +
          </button>
        </div>
        <div className="flex shrink-0 items-center gap-0.5 pl-1">
          <IconButton
            testId="cobrowser-send-context"
            label={t("cobrowser.sendToOvo")}
            icon={ICON_SEND}
            onClick={() => {
              void Promise.resolve(api.cobrowserSendContext("page")).catch(() => undefined);
            }}
          />
          <IconButton
            testId="cobrowser-import-open"
            label={t("cobrowser.import.open")}
            icon={ICON_KEY}
            onClick={() => setImportOpen(true)}
          />
          <IconButton
            testId="cobrowser-open-external"
            label={t("cobrowser.openExternal")}
            icon={ICON_EXTERNAL}
            onClick={() => void apply(api.cobrowserOpenExternal())}
          />
        </div>
      </div>

      {/* Browser chrome toolbar: navigation + address bar + picker + close. */}
      <div
        data-testid="cobrowser-toolbar"
        className="flex shrink-0 items-center gap-1 overflow-hidden px-2 py-1.5"
        style={{ borderBottom: "1px solid var(--border)" }}
      >
        <IconButton
          testId="cobrowser-back"
          label={t("cobrowser.back")}
          icon={ICON_BACK}
          onClick={() => void apply(api.cobrowserGoBack())}
        />
        <IconButton
          testId="cobrowser-forward"
          label={t("cobrowser.forward")}
          icon={ICON_FORWARD}
          onClick={() => void apply(api.cobrowserGoForward())}
        />
        <IconButton
          testId="cobrowser-reload"
          label={t("cobrowser.reload")}
          icon={ICON_RELOAD}
          onClick={() => void apply(api.cobrowserReload())}
        />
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
            spellCheck={false}
            className="ovo-input ovo-input-sm w-full text-xs"
          />
        </form>
        <IconButton
          testId="cobrowser-inspect"
          label={inspectActive ? t("cobrowser.inspectActive") : t("cobrowser.inspect")}
          icon={ICON_CROSSHAIR}
          onClick={toggleInspect}
          active={inspectActive}
        />
        <IconButton
          testId="cobrowser-close"
          label={t("cobrowser.closeDock")}
          icon={ICON_CLOSE}
          onClick={() => void apply(api.cobrowserSetVisible(false))}
        />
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
        {!activeTab ? (
          <div
            data-testid="cobrowser-idle"
            className="pointer-events-none absolute inset-0 flex items-center justify-center px-4 text-center text-[11px]"
            style={{ color: "var(--ink-muted)" }}
          >
            {t("cobrowser.idle")}
          </div>
        ) : activeTab.loading ? (
          <div
            aria-hidden
            data-testid="cobrowser-loading"
            className="pointer-events-none absolute inset-0 flex items-center justify-center text-[11px]"
            style={{ backgroundColor: "var(--bg-surface)", color: "var(--ink-muted)" }}
          >
            {t("cobrowser.loading")}
          </div>
        ) : null}
      </div>

      {/* Element comment bar: shown after picking an element with the picker */}
      {picked && (
        <form
          data-testid="cobrowser-comment-bar"
          className="flex shrink-0 items-center gap-2 px-2 py-1.5"
          style={{
            backgroundColor: "var(--accent-soft)",
            borderTop: "1px solid var(--border)",
          }}
          onSubmit={(event) => {
            event.preventDefault();
            submitComment();
          }}
        >
          <span
            data-testid="cobrowser-comment-ref"
            className="shrink-0 rounded px-1.5 py-0.5 font-mono text-[10px] font-semibold"
            style={{ backgroundColor: "var(--accent)", color: "#06231f" }}
            title={t("cobrowser.comment.title")}
          >
            {picked.eref}
          </span>
          <code
            data-testid="cobrowser-comment-selector"
            className="min-w-0 max-w-[35%] truncate font-mono text-[11px]"
            style={{ color: "var(--ink-secondary)" }}
            title={picked.selector}
          >
            {picked.selector}
          </code>
          <input
            type="text"
            data-testid="cobrowser-comment-input"
            autoFocus
            aria-label={t("cobrowser.comment.placeholder")}
            placeholder={t("cobrowser.comment.placeholder")}
            value={comment}
            onChange={(event) => setComment(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Escape") {
                event.preventDefault();
                event.stopPropagation();
                closeCommentBar();
              }
            }}
            spellCheck={false}
            className="ovo-input ovo-input-sm min-w-0 flex-1 text-xs"
          />
          <button
            type="submit"
            data-testid="cobrowser-comment-send"
            className="ovo-btn-primary shrink-0 text-xs"
            style={{ padding: "0.2rem 0.6rem" }}
          >
            {t("cobrowser.comment.send")}
          </button>
          <IconButton
            testId="cobrowser-comment-cancel"
            label={t("cobrowser.comment.cancel")}
            icon={ICON_CLOSE}
            onClick={closeCommentBar}
          />
        </form>
      )}

      <CoBrowserImportModal
        open={importOpen}
        api={api}
        onClose={() => setImportOpen(false)}
      />
    </aside>
  );
}
