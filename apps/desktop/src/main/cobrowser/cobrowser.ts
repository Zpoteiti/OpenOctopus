/**
 * CobrowserManager — the built-in human-collaborative browser (Phase 3
 * P3-PR3, upgraded in M4.1a). A right-side split panel hosting native
 * Electron `WebContentsView`s driven entirely over CDP (`webContents.debugger`):
 *
 * - **Persistent cookie partition** (`persist:ovo-cobrowser-<profile>`) —
 *   login state survives restarts; the Agent resumes with the latest session.
 * - **Zero system permissions** on Win/Mac/Linux — every pointer/key event is
 *   synthesized through CDP; the physical mouse is NEVER grabbed.
 * - **One-click takeover lock**: while a human operates (login / CAPTCHA) in
 *   the SAME window, Agent browser commands pause and return the explicit
 *   `human_takeover_active` state; handing back resumes instantly.
 * - **Presence overlay + ref-based clicks**: snapshots assign stable refs
 *   (`e1`, `e2`, ...) and click accepts `text: "ref:eN"` alongside raw x/y.
 * - Implements the shared engine's `BrowserHandler` contract, so the cloud
 *   Agent drives it through `target_device` routing.
 */

import { BrowserWindow, Menu, WebContentsView, session, shell } from "electron";
import type { ContextMenuParams, MenuItemConstructorOptions } from "electron";

import type { BrowserActionResult, BrowserHandler } from "@ovo/device-agent";

import type {
  CoBrowserBounds,
  CoBrowserContextPayload,
  CoBrowserPickedElement,
  CoBrowserState,
  CoBrowserTabInfo,
} from "../../shared/ipc-contract";
import {
  LOAD_CONDITION_EXPRESSION,
  buildSelectorValidityExpression,
  buildWaitConditionExpression,
  condenseAxTree,
  isCobrowserAction,
  normalizeUserAgent,
  parseRefFromPayload,
  planAction,
  truncateEvaluateValue,
  wrapEvaluateExpression,
  type CdpCommand,
  type CondensedAxNode,
  type CobrowserAction,
} from "./cdp-actions";
import { detectSensitivePage } from "./heuristics";
import { clearInspect, inspectNodeToElement, startInspect } from "./inspector";
import {
  buildClearOverlayExpression,
  buildExtractPageContextExpression,
  buildShowOverlayExpression,
  type OverlayShowParams,
} from "./overlay";
import { TakeoverLock, type TakeoverReason, type TakeoverState } from "./takeover";

export interface CobrowserOptions {
  /** Persistent cookie partition profile (default: "default"). */
  profile?: string;
  onVisibilityChange?: (visible: boolean) => void;
  onTakeoverChange?: (state: TakeoverState) => void;
  onStateChange?: () => void;
  onAgentAction?: (label: string | null) => void;
  onContextToChat?: (ctx: CoBrowserContextPayload) => void;
  /** Fired when the user picks an element with the native CDP element picker. */
  onElementPicked?: (element: CoBrowserPickedElement) => void;
  openExternalUrl?: (url: string) => void | Promise<void>;
}

export type CobrowserManagerOptions = CobrowserOptions;

interface RefEntry {
  backendDOMNodeId?: number;
  role?: string;
  name?: string;
  bounds?: CoBrowserBounds;
}

export interface Tab {
  id: string;
  view: WebContentsView;
  attached: boolean;
  url: string;
  title: string;
  loading: boolean;
  canGoBack: boolean;
  canGoForward: boolean;
  refMap: Map<string, RefEntry>;
  lastError: string | null;
}

interface ExtractedPageContext {
  url: string;
  title: string;
  selection: string;
  excerpt: string;
  hasPasswordField: boolean;
}

const MAX_ENRICHED_NODES = 60;
const NAVIGATION_TIMEOUT_MS = 15_000;
const CLICK_PREVIEW_MS = 180;
/** Upper bound for an agent-supplied `evaluate` script (characters). */
const MAX_EVALUATE_SCRIPT_CHARS = 16 * 1024;
/** Hard wall-clock limit for one `evaluate` call (CDP + a JS-side race). */
const EVALUATE_TIMEOUT_MS = 10_000;
/** JSON byte budget for an `evaluate` result before it is truncated. */
const MAX_EVALUATE_RESULT_BYTES = 32_768;
/** Poll cadence of a conditional `wait`. */
const CONDITION_POLL_INTERVAL_MS = 200;
/** Budget of a load / conditional `wait` when the caller passes no `ms`. */
const DEFAULT_WAIT_MS = 15_000;
/** Ceiling for any `wait`, with or without a condition. */
const MAX_WAIT_MS = 30_000;
/** Re-capture threshold: keeps a screenshot well inside SSE / DB / LLM limits. */
const MAX_SCREENSHOT_BASE64_CHARS = 450_000;
const SCREENSHOT_QUALITY = 75;
const SCREENSHOT_QUALITY_LARGE = 45;
const configuredPartitions = new Set<string>();

const BARE_MODIFIER_KEYS = new Set([
  "shift",
  "control",
  "ctrl",
  "alt",
  "meta",
  "command",
  "cmd",
  "capslock",
  "altgraph",
  "os",
  "super",
  "fn",
]);

function isBareModifier(key: string | undefined): boolean {
  if (!key) return true;
  return BARE_MODIFIER_KEYS.has(key.toLowerCase());
}

function isHttpUrl(raw: string): boolean {
  try {
    const parsed = new URL(raw);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

/** Accept bare domains (prepend https://) and reject non-http(s) schemes. */
function normalizeNavigableUrl(raw: string): string | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;

  let candidate = trimmed;
  const hasScheme = /^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(trimmed);
  if (hasScheme && !/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//.test(trimmed)) {
    // "host:port" is not a scheme; anything else (javascript:, file:, data:,
    // mailto:, about:, ...) is rejected.
    if (!/^[a-zA-Z][a-zA-Z0-9+.-]*:\d+(?:[\/?#]|$)/.test(trimmed)) return null;
    candidate = `https://${trimmed}`;
  } else if (!hasScheme) {
    candidate = trimmed.startsWith("//") ? `https:${trimmed}` : `https://${trimmed}`;
  }

  try {
    const parsed = new URL(candidate);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    return parsed.toString();
  } catch {
    return null;
  }
}

function quadToBounds(quad: unknown): CoBrowserBounds | null {
  if (!Array.isArray(quad) || quad.length < 8) return null;
  const [x1, y1, x2, y2, x3, y3, x4, y4] = quad.slice(0, 8).map(Number);
  if (
    !Number.isFinite(x1) ||
    !Number.isFinite(y1) ||
    !Number.isFinite(x2) ||
    !Number.isFinite(y2) ||
    !Number.isFinite(x3) ||
    !Number.isFinite(y3) ||
    !Number.isFinite(x4) ||
    !Number.isFinite(y4)
  ) {
    return null;
  }
  const minX = Math.min(x1, x2, x3, x4);
  const minY = Math.min(y1, y2, y3, y4);
  const maxX = Math.max(x1, x2, x3, x4);
  const maxY = Math.max(y1, y2, y3, y4);
  return {
    x: minX,
    y: minY,
    width: Math.max(0, maxX - minX),
    height: Math.max(0, maxY - minY),
  };
}

function boxModelToBounds(result: Record<string, unknown> | undefined): CoBrowserBounds | null {
  const model = (result as { model?: { border?: unknown; content?: unknown; padding?: unknown } } | undefined)
    ?.model;
  if (!model) return null;
  return quadToBounds(model.border ?? model.content ?? model.padding);
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/** A payload field as a trimmed string ("" when absent or not a string). */
function payloadString(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

/** `true` / `false` when a `Runtime.evaluate` envelope carries a boolean, else `null`. */
function remoteBoolean(response: Record<string, unknown>): boolean | null {
  const value = (response.result as { value?: unknown } | undefined)?.value;
  return typeof value === "boolean" ? value : null;
}

/** Describe a `Runtime.evaluate` `exceptionDetails` block, or `null` when absent. */
function evaluateException(details: unknown): { code: string; message: string } | null {
  if (!details || typeof details !== "object") {
    return null;
  }
  const record = details as {
    text?: unknown;
    exception?: { description?: unknown };
    lineNumber?: unknown;
  };
  const description = record.exception?.description;
  const message =
    typeof description === "string" && description
      ? description
      : typeof record.text === "string" && record.text
        ? record.text
        : "script threw an exception";
  const line = typeof record.lineNumber === "number" ? ` (line ${record.lineNumber + 1})` : "";
  return { code: "script_exception", message: `${message}${line}` };
}

export class CobrowserManager implements BrowserHandler {
  readonly lock = new TakeoverLock();

  private readonly options: CobrowserOptions;
  private readonly partition: string;
  private hostWindow: BrowserWindow | null = null;
  private readonly tabs: Tab[] = [];
  private activeTabId: string | null = null;
  private visible = false;
  private widthPercent = 40;
  private tabSequence = 0;
  private viewportBounds: CoBrowserBounds | null = null;
  private agentLabel: string | null = null;
  private agentDispatchDepth = 0;
  private _inspectActive = false;
  /** Tab whose page currently has the picker armed or a picked-node highlight. */
  private _inspectTabId: string | null = null;
  private inspectSequence = 0;

  private readonly _onHostResize = (): void => {
    this._relayout();
  };

  constructor(options: CobrowserOptions = {}) {
    this.options = options;
    this.partition = `persist:ovo-cobrowser-${options.profile ?? "default"}`;
  }

  // -- window attachment ---------------------------------------------------------

  /** Attach the co-browser panel to a BrowserWindow (right-side split). */
  attach(hostWindow: BrowserWindow): void {
    if (this.hostWindow) {
      this.hostWindow.removeListener("resize", this._onHostResize);
    }
    this.hostWindow = hostWindow;
    hostWindow.on("resize", this._onHostResize);
    if (this.activeTabId === null) {
      void this.newTab("about:blank").catch(() => undefined);
    } else {
      this._relayout();
    }
  }

  detach(): void {
    if (this.hostWindow) {
      this.hostWindow.removeListener("resize", this._onHostResize);
    }
    for (const tab of this.tabs) {
      this._detachView(tab);
      try {
        tab.view.webContents.close();
      } catch {
        // already destroyed
      }
    }
    this.tabs.length = 0;
    this.activeTabId = null;
    this._inspectActive = false;
    this._inspectTabId = null;
    this.hostWindow = null;
    this._emitState();
  }

  // -- layout ----------------------------------------------------------------------

  setVisible(visible: boolean): void {
    this.visible = visible;
    if (!visible) {
      // Leaving the page: disarm the picker and drop any picked-node highlight.
      this._resetInspectFor(this._activeTab());
    }
    this._relayout();
    this.options.onVisibilityChange?.(visible);
    this._emitState();
    if (visible && this.tabs.length === 0) {
      // The dock was auto-hidden after the last tab closed: re-showing it
      // starts from a fresh blank tab instead of an empty shell.
      void this.newTab("about:blank").catch(() => undefined);
    }
  }

  isVisible(): boolean {
    return this.visible;
  }

  setWidthPercent(percent: number): void {
    if (!Number.isFinite(percent)) return;
    this.widthPercent = Math.min(80, Math.max(15, percent));
    this._relayout();
    this._emitState();
  }

  getWidthPercent(): number {
    return this.widthPercent;
  }

  /**
   * Explicit viewport bounds driven by the renderer's ResizeObserver; when
   * set (and visible) the active view is placed at these exact bounds. Null
   * falls back to the right-side widthPercent calculation.
   */
  setViewportBounds(bounds: CoBrowserBounds | null): void {
    this.viewportBounds = bounds
      ? {
          x: Number.isFinite(bounds.x) ? bounds.x : 0,
          y: Number.isFinite(bounds.y) ? bounds.y : 0,
          width: Math.max(0, Number.isFinite(bounds.width) ? bounds.width : 0),
          height: Math.max(0, Number.isFinite(bounds.height) ? bounds.height : 0),
        }
      : null;
    this._relayout();
  }

  private _relayout(): void {
    const host = this.hostWindow;
    const active = this._activeTab();
    if (!host || !active) return;
    if (!this.visible) {
      this._detachView(active);
      return;
    }

    let bounds: CoBrowserBounds;
    if (this.viewportBounds) {
      bounds = {
        x: Math.round(this.viewportBounds.x),
        y: Math.round(this.viewportBounds.y),
        width: Math.max(0, Math.round(this.viewportBounds.width)),
        height: Math.max(0, Math.round(this.viewportBounds.height)),
      };
    } else {
      const size = host.getContentSize();
      const width = size[0] ?? 0;
      const height = size[1] ?? 0;
      const panelWidth = Math.round((width * this.widthPercent) / 100);
      bounds = { x: width - panelWidth, y: 0, width: Math.max(0, panelWidth), height: Math.max(0, height) };
    }

    active.view.setBounds(bounds);
    if (!active.attached) {
      host.contentView.addChildView(active.view);
      active.attached = true;
    }
  }

  // -- tabs ------------------------------------------------------------------------

  private _ensurePartitionPermissions(): void {
    if (configuredPartitions.has(this.partition)) return;
    configuredPartitions.add(this.partition);
    const ses = session.fromPartition(this.partition);
    ses.setPermissionRequestHandler((_wc, _permission, callback) => callback(false));
  }

  private _createTab(url: string, afterTabId?: string): Tab {
    this._ensurePartitionPermissions();

    const view = new WebContentsView({
      webPreferences: {
        partition: this.partition,
        sandbox: true,
        contextIsolation: true,
        nodeIntegration: false,
      },
    });

    const normalizedUa = normalizeUserAgent(view.webContents.getUserAgent());
    if (normalizedUa) {
      try {
        view.webContents.setUserAgent(normalizedUa);
      } catch {
        // Best effort: UA normalization must never break tab creation.
      }
    }

    try {
      view.webContents.debugger.attach("1.3");
    } catch {
      // Already attached (e.g. devtools) — CDP calls surface the error later.
    }

    const initialUrl = url || "about:blank";
    const tab: Tab = {
      id: `tab-${++this.tabSequence}`,
      view,
      attached: false,
      url: initialUrl,
      title: "",
      loading: initialUrl !== "about:blank",
      canGoBack: false,
      canGoForward: false,
      refMap: new Map(),
      lastError: null,
    };

    this._wireTabEvents(tab);

    if (afterTabId) {
      const anchorIndex = this.tabs.findIndex((item) => item.id === afterTabId);
      if (anchorIndex !== -1) {
        this.tabs.splice(anchorIndex + 1, 0, tab);
      } else {
        this.tabs.push(tab);
      }
    } else {
      this.tabs.push(tab);
    }
    return tab;
  }

  private _wireTabEvents(tab: Tab): void {
    const wc = tab.view.webContents;

    wc.setWindowOpenHandler(({ url }) => {
      if (isHttpUrl(url)) {
        void this.newTab(url, tab.id).catch(() => undefined);
      }
      return { action: "deny" };
    });

    wc.on("did-navigate", (_event, url) => {
      tab.url = url;
      tab.refMap.clear();
      this._refreshTab(tab);
      this._emitState();
    });

    wc.on("did-navigate-in-page", (_event, url) => {
      tab.url = url;
      this._refreshTab(tab);
      this._emitState();
    });

    wc.on("page-title-updated", (_event, title) => {
      if (title) tab.title = title;
      this._refreshTab(tab);
      this._emitState();
    });

    wc.on("did-start-loading", () => {
      tab.loading = true;
      this._refreshTab(tab);
      this._emitState();
    });

    wc.on("did-stop-loading", () => {
      tab.loading = false;
      this._refreshTab(tab);
      this._emitState();
    });

    wc.on("did-fail-load", (_event, errorCode, errorDescription, validatedURL, isMainFrame) => {
      if (!isMainFrame) return;
      tab.loading = false;
      if (errorCode !== -3) {
        tab.lastError = errorDescription || `load failed (${errorCode}) for ${validatedURL}`;
      }
      this._refreshTab(tab);
      this._emitState();
    });

    wc.on("before-input-event", (_event, input) => {
      if (
        this.agentDispatchDepth === 0 &&
        this.visible &&
        this.lock.state === "cooperative" &&
        (input.type === "mouseDown" ||
          (input.type === "keyDown" && !isBareModifier(input.key)))
      ) {
        this.takeover("human_input", "你在协同浏览器中进行了操作，OvO 已自动暂停");
      }
    });

    wc.on("context-menu", (_event, params) => {
      this._showContextMenu(tab, params);
    });

    // Native CDP element picker: the page reports the clicked node.
    wc.debugger.on("message", (_event, method: string, params: unknown) => {
      if (method === "Overlay.inspectNodeRequested") {
        const backendNodeId = (params as { backendNodeId?: unknown } | undefined)?.backendNodeId;
        if (typeof backendNodeId === "number" && Number.isFinite(backendNodeId)) {
          void this._handleInspectNodePicked(tab, backendNodeId);
        }
        return;
      }
      if (method === "Overlay.inspectModeCanceled") {
        // The user pressed Esc inside the page while the picker was armed.
        if (this._inspectActive && this._inspectTabId === tab.id) {
          this._inspectActive = false;
          this._inspectTabId = null;
          this._emitState();
        }
      }
    });
  }

  private _showContextMenu(
    tab: Tab,
    params: ContextMenuParams,
  ): void {
    const wc = tab.view.webContents;
    const selection = (params.selectionText ?? "").trim();
    const template: MenuItemConstructorOptions[] = [];

    if (selection) {
      template.push({
        label: "把选中文字发给 OvO",
        click: () => {
          this.options.onContextToChat?.({
            kind: "selection",
            url: wc.getURL() || tab.url,
            title: wc.getTitle() || tab.title,
            text: selection,
          });
        },
      });
    }
    template.push({
      label: "把当前页面发给 OvO",
      click: () => {
        void this._sendPageContext(tab, "page").catch(() => undefined);
      },
    });
    template.push({ type: "separator" });
    if (selection) {
      template.push({
        label: "复制",
        click: () => {
          try {
            wc.copy();
          } catch {
            // clipboard unavailable
          }
        },
      });
    }
    template.push(
      {
        label: "后退",
        enabled: tab.canGoBack,
        click: () => this._goBackTab(tab),
      },
      {
        label: "前进",
        enabled: tab.canGoForward,
        click: () => this._goForwardTab(tab),
      },
      {
        label: "刷新",
        click: () => {
          try {
            wc.reload();
          } catch {
            // best effort
          }
        },
      },
    );

    if (params.linkURL && isHttpUrl(params.linkURL)) {
      const linkUrl = params.linkURL;
      template.push(
        { type: "separator" },
        {
          label: "在新标签页打开链接",
          click: () => {
            void this.newTab(linkUrl, tab.id).catch(() => undefined);
          },
        },
        {
          label: "在系统浏览器打开链接",
          click: () => this._openExternal(linkUrl),
        },
      );
    }

    template.push(
      { type: "separator" },
      {
        label: "在系统浏览器打开当前页面",
        click: () => this._openExternal(wc.getURL() || tab.url),
      },
    );

    const menu = Menu.buildFromTemplate(template);
    if (this.hostWindow) menu.popup({ window: this.hostWindow });
    else menu.popup();
  }

  /** Public: create a tab, insert it next to `afterTabId` (when given), and activate it. */
  async newTab(url = "about:blank", afterTabId?: string): Promise<Tab> {
    let targetUrl = url || "about:blank";
    if (targetUrl !== "about:blank") {
      const normalized = normalizeNavigableUrl(targetUrl);
      if (!normalized) throw new Error("only http/https URLs are allowed");
      targetUrl = normalized;
    }
    const tab = this._createTab(targetUrl, afterTabId);
    this._activateTabObject(tab);

    if (targetUrl !== "about:blank") {
      const result = await this._loadUrlInTab(tab, targetUrl);
      if (!result.ok) {
        tab.lastError = result.error?.message ?? "navigation failed";
      }
    } else {
      this._refreshTab(tab);
    }

    this._relayout();
    this._emitState();
    return tab;
  }

  private _detachView(tab: Tab): void {
    if (tab.attached && this.hostWindow) {
      this.hostWindow.contentView.removeChildView(tab.view);
    }
    tab.attached = false;
  }

  private _activeTab(): Tab | null {
    return this.tabs.find((tab) => tab.id === this.activeTabId) ?? null;
  }

  private _activeView(): WebContentsView | null {
    return this._activeTab()?.view ?? null;
  }

  private _activateTabObject(tab: Tab): void {
    const previous = this._activeTab();
    for (const other of this.tabs) {
      if (other !== tab) this._detachView(other);
    }
    this.activeTabId = tab.id;
    if (previous && previous !== tab) this._resetInspectFor(previous);
    this._relayout();
    this._emitState();
  }

  activateTab(tabId: string): boolean {
    const tab = this.tabs.find((item) => item.id === tabId);
    if (!tab) return false;
    if (this.activeTabId !== tabId) {
      this._activateTabObject(tab);
    } else {
      this._relayout();
      this._emitState();
    }
    return true;
  }

  getTabs(): CoBrowserTabInfo[] {
    return this.tabs.map((tab) => ({
      id: tab.id,
      url: tab.url,
      title: tab.title,
      active: tab.id === this.activeTabId,
      loading: tab.loading,
      canGoBack: tab.canGoBack,
      canGoForward: tab.canGoForward,
    }));
  }

  getState(): CoBrowserState {
    return {
      visible: this.visible,
      widthPercent: this.widthPercent,
      takeover: this.lock.state,
      takeoverReason: this.lock.reason,
      takeoverDetail: this.lock.detail,
      agentLabel: this.agentLabel,
      tabs: this.getTabs(),
      inspectActive: this._inspectActive,
    };
  }

  private _refreshTab(tab: Tab): void {
    const wc = tab.view.webContents;
    if (wc.isDestroyed()) return;
    const currentUrl = wc.getURL();
    if (currentUrl) tab.url = currentUrl;
    const title = wc.getTitle();
    if (tab.url === "about:blank") {
      tab.title = title && title !== "about:blank" ? title : "";
    } else if (title) {
      tab.title = title;
    }
    tab.loading = wc.isLoading();
    try {
      tab.canGoBack = wc.navigationHistory.canGoBack();
      tab.canGoForward = wc.navigationHistory.canGoForward();
    } catch {
      tab.canGoBack = false;
      tab.canGoForward = false;
    }
  }

  private _loadUrlInTab(
    tab: Tab,
    url: string,
  ): Promise<{ ok: boolean; error?: { code: string; message: string } }> {
    const wc = tab.view.webContents;
    return new Promise((resolve) => {
      let settled = false;
      let timer: ReturnType<typeof setTimeout> | null = null;

      const finish = (ok: boolean, message?: string): void => {
        if (settled) return;
        settled = true;
        if (timer) clearTimeout(timer);
        wc.removeListener("did-stop-loading", onStop);
        wc.removeListener("did-fail-load", onFail);
        this._refreshTab(tab);
        this._emitState();
        if (ok) {
          resolve({ ok: true });
        } else {
          resolve({
            ok: false,
            error: { code: "navigation_failed", message: message ?? "navigation failed" },
          });
        }
      };

      const onStop = (): void => finish(true);
      const onFail = (
        _event: Electron.Event,
        errorCode: number,
        errorDescription: string,
        validatedURL: string,
        isMainFrame: boolean,
      ): void => {
        if (!isMainFrame) return;
        if (errorCode === -3) {
          // ERR_ABORTED: a newer navigation superseded this one; not a failure.
          finish(true);
          return;
        }
        finish(
          false,
          errorDescription || `load failed (${errorCode}) for ${validatedURL}`,
        );
      };

      wc.on("did-stop-loading", onStop);
      wc.on("did-fail-load", onFail);
      timer = setTimeout(() => {
        finish(false, `navigation timed out after ${NAVIGATION_TIMEOUT_MS}ms`);
      }, NAVIGATION_TIMEOUT_MS);

      tab.loading = true;
      void wc.loadURL(url).catch((error: unknown) => {
        finish(false, error instanceof Error ? error.message : String(error));
      });
    });
  }

  async navigateTab(url: string): Promise<void> {
    const normalized = normalizeNavigableUrl(url);
    if (!normalized) throw new Error("only http/https URLs are allowed");
    let tab = this._activeTab();
    if (!tab) {
      tab = await this.newTab(normalized);
      return;
    }
    tab.lastError = null;
    const result = await this._loadUrlInTab(tab, normalized);
    if (!result.ok) {
      tab.lastError = result.error?.message ?? "navigation failed";
    }
  }

  private _goBackTab(tab: Tab): void {
    try {
      if (tab.view.webContents.navigationHistory.canGoBack()) {
        tab.view.webContents.navigationHistory.goBack();
      }
    } catch {
      // best effort
    }
  }

  private _goForwardTab(tab: Tab): void {
    try {
      if (tab.view.webContents.navigationHistory.canGoForward()) {
        tab.view.webContents.navigationHistory.goForward();
      }
    } catch {
      // best effort
    }
  }

  goBack(): void {
    const tab = this._activeTab();
    if (tab) this._goBackTab(tab);
  }

  goForward(): void {
    const tab = this._activeTab();
    if (tab) this._goForwardTab(tab);
  }

  reload(): void {
    const tab = this._activeTab();
    if (!tab) return;
    try {
      tab.view.webContents.reload();
    } catch {
      // best effort
    }
  }

  closeTab(tabId: string): boolean {
    const index = this.tabs.findIndex((tab) => tab.id === tabId);
    if (index === -1) return false;
    const wasActive = this.activeTabId === tabId;
    const [closed] = this.tabs.splice(index, 1);
    if (closed) {
      this._detachView(closed);
      if (this._inspectTabId === closed.id) {
        this._inspectTabId = null;
        this._inspectActive = false;
      }
      try {
        closed.view.webContents.close();
      } catch {
        // already closed
      }
    }
    if (wasActive) {
      // Activate the right neighbor, else the left neighbor — never blindly
      // the last tab.
      const next = this.tabs[index] ?? this.tabs[index - 1] ?? null;
      this.activeTabId = next?.id ?? null;
      if (next) {
        for (const other of this.tabs) {
          if (other !== next) this._detachView(other);
        }
      }
      this._relayout();
    }
    if (this.tabs.length === 0) {
      // Closing the last tab closes the dock too: otherwise the native view is
      // gone but the empty shell (black "Loading…" panel) would linger.
      this.visible = false;
      this._inspectActive = false;
      this._inspectTabId = null;
      this.options.onVisibilityChange?.(false);
      this._relayout();
    }
    this._emitState();
    return true;
  }

  // -- native CDP element picker -----------------------------------------------------

  /** Arm the DevTools-style element picker on the active tab's page. */
  async startInspect(): Promise<void> {
    const tab = this._activeTab();
    if (!tab) throw new Error("co-browser has no active tab");
    const view = tab.view;
    try {
      await startInspect((method, params) => this._sendCommand(view, method, params));
    } catch (error) {
      this._inspectActive = false;
      this._emitState();
      throw error;
    }
    this._inspectTabId = tab.id;
    this._inspectActive = true;
    this._emitState();
  }

  /** Disarm the picker (no element picked) and remove any highlight. */
  async cancelInspect(): Promise<void> {
    const tab = this._inspectTab();
    this._inspectActive = false;
    this._inspectTabId = null;
    if (tab) await this._clearInspectOn(tab);
    this._emitState();
  }

  /** Remove the highlight of a picked element (e.g. after sending / cancelling). */
  async clearInspectHighlight(): Promise<void> {
    await this.cancelInspect();
  }

  private _inspectTab(): Tab | null {
    return this.tabs.find((tab) => tab.id === this._inspectTabId) ?? null;
  }

  private async _clearInspectOn(tab: Tab): Promise<void> {
    try {
      if (tab.view.webContents.isDestroyed()) return;
      await clearInspect((method, params) => this._sendCommand(tab.view, method, params));
    } catch {
      // Best effort: the page may be navigating away or already closed.
    }
  }

  /** Drop picker + highlight when `tab` stops being the page on screen. */
  private _resetInspectFor(tab: Tab | null): void {
    if (!tab || this._inspectTabId !== tab.id) return;
    this._inspectActive = false;
    this._inspectTabId = null;
    void this._clearInspectOn(tab);
  }

  private async _handleInspectNodePicked(tab: Tab, backendNodeId: number): Promise<void> {
    if (tab.id !== this.activeTabId) return;
    this.inspectSequence += 1;
    try {
      const element = await inspectNodeToElement({
        sendCdp: (method, params) => this._sendCommand(tab.view, method, params),
        backendNodeId,
        tabId: tab.id,
        eref: `@e${this.inspectSequence}`,
        url: tab.view.webContents.getURL() || tab.url,
        title: tab.view.webContents.getTitle() || tab.title,
      });
      this._inspectTabId = tab.id;
      this.options.onElementPicked?.(element);
    } finally {
      this._inspectActive = false;
      this._emitState();
    }
  }

  private _openExternal(url: string): void {
    if (!isHttpUrl(url)) return;
    if (this.options.openExternalUrl) {
      try {
        void Promise.resolve(this.options.openExternalUrl(url)).catch(() => undefined);
      } catch {
        // best effort
      }
      return;
    }
    void shell.openExternal(url).catch(() => undefined);
  }

  openInSystemBrowser(): void {
    const tab = this._activeTab();
    if (!tab) return;
    this._openExternal(tab.view.webContents.getURL() || tab.url);
  }

  // -- takeover lock -----------------------------------------------------------------

  takeover(reason: TakeoverReason = "manual", detail?: string): TakeoverState {
    const state = this.lock.takeover(reason, detail);
    this._clearOverlayBestEffort();
    this.options.onTakeoverChange?.(state);
    this._emitState();
    return state;
  }

  handBack(): { url: string; title: string } | null {
    const state = this.lock.handBack();
    this._clearOverlayBestEffort();
    this.options.onTakeoverChange?.(state);
    const active = this._activeTab();
    if (!active) {
      this._emitState();
      return null;
    }
    active.refMap.clear();
    this._refreshTab(active);
    this._emitState();
    return { url: active.url, title: active.title };
  }

  private _clearOverlayBestEffort(): void {
    for (const tab of this.tabs) {
      try {
        if (tab.view.webContents.isDestroyed()) continue;
        void tab.view.webContents
          .executeJavaScript(buildClearOverlayExpression(), true)
          .catch(() => undefined);
      } catch {
        // view destroyed
      }
    }
  }

  private async _showOverlay(tab: Tab, params: OverlayShowParams): Promise<void> {
    try {
      await tab.view.webContents.executeJavaScript(buildShowOverlayExpression(params), true);
    } catch {
      // Overlay is best effort; never fail the action because of it.
    }
  }

  private _setAgentLabel(label: string | null): void {
    if (this.agentLabel === label) return;
    this.agentLabel = label;
    this.options.onAgentAction?.(label);
    this._emitState();
  }

  private _emitState(): void {
    this.options.onStateChange?.();
  }

  // -- context extraction / send-to-chat ----------------------------------------------

  private async _extractPageContext(tab: Tab): Promise<ExtractedPageContext | null> {
    try {
      const raw = await tab.view.webContents.executeJavaScript(
        buildExtractPageContextExpression(),
        true,
      );
      if (!raw || typeof raw !== "object") return null;
      const record = raw as Record<string, unknown>;
      return {
        url: typeof record.url === "string" && record.url ? record.url : tab.url,
        title: typeof record.title === "string" && record.title ? record.title : tab.title,
        selection: typeof record.selection === "string" ? record.selection : "",
        excerpt: typeof record.excerpt === "string" ? record.excerpt : "",
        hasPasswordField: Boolean(record.hasPasswordField),
      };
    } catch {
      return null;
    }
  }

  private async _sendPageContext(
    tab: Tab,
    kind: "page" | "selection",
    selectedText?: string,
  ): Promise<boolean> {
    const ctx = await this._extractPageContext(tab);
    const url = ctx?.url || tab.url;
    const title = ctx?.title || tab.title;
    const text =
      kind === "selection"
        ? (selectedText ?? ctx?.selection ?? "").trim()
        : (ctx?.excerpt ?? "").trim();
    this.options.onContextToChat?.({ kind, url, title, text });
    return true;
  }

  async sendActiveContextToChat(
    kind: "page" | "selection" = "page",
    selectedText?: string,
  ): Promise<boolean> {
    const tab = this._activeTab();
    if (!tab) return false;
    try {
      return await this._sendPageContext(tab, kind, selectedText);
    } catch {
      return false;
    }
  }

  // -- BrowserHandler contract (the cloud Agent's entry point) -----------------------

  async action(action: string, payload: Record<string, unknown>): Promise<BrowserActionResult> {
    // The human holds the lock: every Agent browser command pauses with the
    // explicit state (the model can retry after hand-back).
    const guard = this.lock.guard();
    if (!guard.allowed) {
      return {
        ok: false,
        result: {
          human_takeover_active: true,
          takeover_reason: this.lock.reason,
          takeover_detail: this.lock.detail,
        },
        error: {
          code: guard.reason?.code ?? "human_takeover_active",
          message: guard.reason?.message ?? "human takeover active",
        },
      };
    }

    if (!isCobrowserAction(action)) {
      return {
        ok: false,
        result: {},
        error: { code: "unknown_action", message: `unknown co-browser action '${action}'` },
      };
    }

    // `tabId` selects the tab EVERY handler below works on (snapshot refMap,
    // synthesized input, screenshots, evaluate). The co-browser is shared with
    // the human, so the panel follows the agent to that tab; `tabs.open` and
    // `tabs.close` interpret `tabId` themselves.
    const requestedTabId = typeof payload.tabId === "string" ? payload.tabId : "";
    if (
      requestedTabId &&
      action !== "tabs.open" &&
      action !== "tabs.close" &&
      !this.activateTab(requestedTabId)
    ) {
      return {
        ok: false,
        result: { action },
        error: { code: "tab_not_found", message: `tab '${requestedTabId}' not found` },
      };
    }

    switch (action) {
      case "open":
      case "navigate":
        return await this._handleNavigateAction(action, payload);
      case "snapshot":
        return await this._handleSnapshotAction(payload);
      case "click":
        return await this._handleClickAction(payload);
      case "type":
      case "press":
      case "scroll":
        return await this._handleSimpleAction(action, payload);
      case "screenshot":
        return await this._handleScreenshot(payload);
      case "wait":
        return await this._handleConditionalWait(payload);
      case "evaluate":
        return await this._handleEvaluate(payload);
      case "tabs.list":
      case "tabs.open":
      case "tabs.close":
        return await this._runManagerLevel(action, payload);
      default: {
        const plan = planAction(action, payload);
        if (plan.managerLevel) return await this._runManagerLevel(action, payload);
        const view = this._activeView();
        if (!view) {
          return { ok: false, result: {}, error: { code: "no_active_tab", message: "co-browser has no active tab" } };
        }
        try {
          const lastResult = await this._dispatchCommands(view, plan.commands);
          return this._shapeResult(action, payload, lastResult);
        } catch (error) {
          return {
            ok: false,
            result: {},
            error: { code: "cdp_error", message: error instanceof Error ? error.message : String(error) },
          };
        }
      }
    }
  }

  private async _sendCommand(
    view: WebContentsView,
    method: string,
    params?: Record<string, unknown>,
  ): Promise<Record<string, unknown>> {
    const result = (await view.webContents.debugger.sendCommand(method, params)) as
      | Record<string, unknown>
      | undefined;
    return result ?? {};
  }

  private async _dispatchCommands(
    view: WebContentsView,
    commands: CdpCommand[],
  ): Promise<Record<string, unknown>> {
    let lastResult: Record<string, unknown> = {};
    this.agentDispatchDepth += 1;
    try {
      for (const command of commands) {
        lastResult = await this._sendCommand(view, command.method, command.params);
      }
    } finally {
      this.agentDispatchDepth -= 1;
    }
    return lastResult;
  }

  private async _handleNavigateAction(
    action: "open" | "navigate",
    payload: Record<string, unknown>,
  ): Promise<BrowserActionResult> {
    const rawUrl = typeof payload.url === "string" ? payload.url.trim() : "";
    const normalized = normalizeNavigableUrl(rawUrl);
    if (!normalized) {
      return {
        ok: false,
        result: { action, url: rawUrl },
        error: { code: "invalid_url", message: "only http/https URLs are allowed" },
      };
    }

    if (!this.visible) {
      this.setVisible(true);
    }
    let tab = this._activeTab();
    if (!tab) {
      tab = await this.newTab("about:blank");
    }
    tab.lastError = null;
    const outcome = await this._loadUrlInTab(tab, normalized);
    if (!outcome.ok) {
      return {
        ok: false,
        result: { action, url: normalized },
        error: outcome.error ?? { code: "navigation_failed", message: "navigation failed" },
      };
    }
    const navResult: Record<string, unknown> = {
      action,
      url: normalized,
      finalUrl: tab.url,
      title: tab.title,
      navigated: true,
    };
    const ctx = await this._extractPageContext(tab);
    if (ctx) {
      const sensitive = detectSensitivePage({
        url: ctx.url || tab.url,
        title: ctx.title || tab.title,
        textSnippet: `${ctx.selection}\n${ctx.excerpt}`,
        hasPasswordField: ctx.hasPasswordField,
      });
      if (sensitive.triggered && sensitive.kind) {
        this.takeover(sensitive.kind, sensitive.reason);
        navResult.takeover_triggered = true;
        navResult.takeover_kind = sensitive.kind;
        navResult.takeover_reason = sensitive.reason;
      }
    }
    return { ok: true, result: navResult };
  }

  private async _handleSnapshotAction(
    payload: Record<string, unknown>,
  ): Promise<BrowserActionResult> {
    const tab = this._activeTab();
    if (!tab) {
      return { ok: false, result: {}, error: { code: "no_active_tab", message: "co-browser has no active tab" } };
    }
    const view = tab.view;
    try {
      await this._sendCommand(view, "Accessibility.enable");
      const axResult = await this._sendCommand(view, "Accessibility.getFullAXTree");
      const originalNodes = Array.isArray((axResult as { nodes?: unknown }).nodes)
        ? ((axResult as { nodes?: unknown[] }).nodes?.length ?? 0)
        : 0;
      const tree = condenseAxTree(axResult);

      // Enrich the first nodes with bounding boxes (capped for speed).
      let enriched = 0;
      for (const node of tree) {
        if (enriched >= MAX_ENRICHED_NODES) break;
        if (node.backendDOMNodeId === undefined) continue;
        enriched += 1;
        try {
          const boxResult = await this._sendCommand(view, "DOM.getBoxModel", {
            backendNodeId: node.backendDOMNodeId,
          });
          const bounds = boxModelToBounds(boxResult);
          if (bounds) node.bounds = bounds;
        } catch {
          // Offscreen / detached / non-box node: keep the snapshot going.
        }
      }

      tab.refMap.clear();
      for (const node of tree) {
        const entry: RefEntry = {};
        if (node.backendDOMNodeId !== undefined) entry.backendDOMNodeId = node.backendDOMNodeId;
        if (node.role !== undefined) entry.role = node.role;
        if (node.name !== undefined) entry.name = node.name;
        if (node.bounds !== undefined) entry.bounds = node.bounds;
        tab.refMap.set(node.ref, entry);
      }

      const result: Record<string, unknown> = {
        action: "snapshot",
        tree,
        nodeCount: originalNodes,
        refCount: tree.length,
        url: tab.url,
        title: tab.title,
      };

      // Best-effort sensitive-page detection (CAPTCHA / 2FA / payment / login).
      const ctx = await this._extractPageContext(tab);
      if (ctx) {
        const sensitive = detectSensitivePage({
          url: ctx.url || tab.url,
          title: ctx.title || tab.title,
          textSnippet: `${ctx.selection}\n${ctx.excerpt}`,
          hasPasswordField: ctx.hasPasswordField,
        });
        if (sensitive.triggered && sensitive.kind) {
          this.takeover(sensitive.kind, sensitive.reason);
          result.takeover_triggered = true;
          result.takeover_kind = sensitive.kind;
          result.takeover_reason = sensitive.reason;
        }
      }

      this._refreshTab(tab);
      this._emitState();
      return { ok: true, result };
    } catch (error) {
      return {
        ok: false,
        result: {},
        error: { code: "cdp_error", message: error instanceof Error ? error.message : String(error) },
      };
    }
  }

  private async _handleClickAction(payload: Record<string, unknown>): Promise<BrowserActionResult> {
    const tab = this._activeTab();
    if (!tab) {
      return { ok: false, result: {}, error: { code: "no_active_tab", message: "co-browser has no active tab" } };
    }
    const view = tab.view;
    const ref = parseRefFromPayload(payload);

    if (ref) {
      const entry = tab.refMap.get(ref);
      if (!entry) {
        return {
          ok: false,
          result: { action: "click", ref },
          error: { code: "ref_not_found", message: "ref not found; take a fresh snapshot first" },
        };
      }

      let bounds = entry.bounds;
      if (entry.backendDOMNodeId !== undefined) {
        try {
          await this._sendCommand(view, "DOM.scrollIntoViewIfNeeded", {
            backendNodeId: entry.backendDOMNodeId,
          });
        } catch {
          // Node may already be visible / detached; still try the box model.
        }
        try {
          const boxResult = await this._sendCommand(view, "DOM.getBoxModel", {
            backendNodeId: entry.backendDOMNodeId,
          });
          const fresh = boxModelToBounds(boxResult);
          if (fresh) {
            bounds = fresh;
            entry.bounds = fresh;
          }
        } catch {
          // Fall back to cached bounds from the snapshot.
        }
      }

      if (!bounds) {
        return {
          ok: false,
          result: { action: "click", ref },
          error: { code: "element_not_visible", message: "element has no visible bounds; take a fresh snapshot" },
        };
      }

      const cx = bounds.x + bounds.width / 2;
      const cy = bounds.y + bounds.height / 2;
      const targetName = entry.name || entry.role || ref;
      const label = `正在点击「${targetName}」`;

      this._setAgentLabel(label);
      try {
        await this._showOverlay(tab, {
          label,
          box: bounds,
          point: { x: cx, y: cy },
        });
        await sleep(CLICK_PREVIEW_MS);
        const recheck = this.lock.guard();
        if (!recheck.allowed) {
          return {
            ok: false,
            result: {
              human_takeover_active: true,
              takeover_reason: this.lock.reason,
              takeover_detail: this.lock.detail,
            },
            error: {
              code: recheck.reason?.code ?? "human_takeover_active",
              message: recheck.reason?.message ?? "human takeover active",
            },
          };
        }
        await this._dispatchCommands(view, [
          {
            method: "Input.dispatchMouseEvent",
            params: { type: "mousePressed", x: cx, y: cy, button: "left", clickCount: 1 },
          },
          {
            method: "Input.dispatchMouseEvent",
            params: { type: "mouseReleased", x: cx, y: cy, button: "left", clickCount: 1 },
          },
        ]);
      } catch (error) {
        return {
          ok: false,
          result: { action: "click", ref },
          error: { code: "cdp_error", message: error instanceof Error ? error.message : String(error) },
        };
      } finally {
        this._setAgentLabel(null);
      }

      return {
        ok: true,
        result: {
          action: "click",
          ref,
          x: cx,
          y: cy,
          clicked: true,
          target: { role: entry.role ?? null, name: entry.name ?? null },
        },
      };
    }

    const x = typeof payload.x === "number" && Number.isFinite(payload.x) ? payload.x : undefined;
    const y = typeof payload.y === "number" && Number.isFinite(payload.y) ? payload.y : undefined;
    if (x === undefined || y === undefined) {
      return {
        ok: false,
        result: { action: "click" },
        error: { code: "invalid_click", message: "click requires text='ref:eN' or x/y coordinates" },
      };
    }

    const label = "正在点击";
    this._setAgentLabel(label);
    try {
      await this._showOverlay(tab, { label, point: { x, y } });
      await this._dispatchCommands(view, [
        {
          method: "Input.dispatchMouseEvent",
          params: { type: "mousePressed", x, y, button: "left", clickCount: 1 },
        },
        {
          method: "Input.dispatchMouseEvent",
          params: { type: "mouseReleased", x, y, button: "left", clickCount: 1 },
        },
      ]);
    } catch (error) {
      return {
        ok: false,
        result: { action: "click" },
        error: { code: "cdp_error", message: error instanceof Error ? error.message : String(error) },
      };
    } finally {
      this._setAgentLabel(null);
    }

    return { ok: true, result: { action: "click", x, y, clicked: true } };
  }

  private async _handleSimpleAction(
    action: "type" | "press" | "scroll",
    payload: Record<string, unknown>,
  ): Promise<BrowserActionResult> {
    const tab = this._activeTab();
    if (!tab) {
      return { ok: false, result: {}, error: { code: "no_active_tab", message: "co-browser has no active tab" } };
    }
    const view = tab.view;
    const label = action === "type" ? "正在输入" : action === "press" ? "正在按键" : "正在滚动";
    const plan = planAction(action, payload);

    this._setAgentLabel(label);
    try {
      await this._showOverlay(tab, { label });
      const lastResult = await this._dispatchCommands(view, plan.commands);
      return this._shapeResult(action, payload, lastResult);
    } catch (error) {
      return {
        ok: false,
        result: {},
        error: { code: "cdp_error", message: error instanceof Error ? error.message : String(error) },
      };
    } finally {
      this._setAgentLabel(null);
    }
  }

  private async _handleScreenshotAction(payload: Record<string, unknown>): Promise<BrowserActionResult> {
    const view = this._activeView();
    if (!view) {
      return { ok: false, result: {}, error: { code: "no_active_tab", message: "co-browser has no active tab" } };
    }
    const plan = planAction("screenshot", payload);
    try {
      const lastResult = await this._dispatchCommands(view, plan.commands);
      return this._shapeResult("screenshot", payload, lastResult);
    } catch (error) {
      return {
        ok: false,
        result: {},
        error: { code: "cdp_error", message: error instanceof Error ? error.message : String(error) },
      };
    }
  }

  /**
   * Run `expression` in the page and return the raw CDP `Runtime.evaluate`
   * envelope. Resolves rejected promises (`awaitPromise`) and serializes the
   * result by value; a JS-side `Promise.race` bounds the wait even if the page
   * never settles, and the timer is always cleared.
   */
  private _evaluateJson(
    view: WebContentsView,
    expression: string,
    timeoutMs: number,
  ): Promise<Record<string, unknown>> {
    let timer: ReturnType<typeof setTimeout> | null = null;
    const timeout = new Promise<never>((_resolve, reject) => {
      timer = setTimeout(
        () => reject(new Error(`evaluate timed out after ${timeoutMs}ms`)),
        timeoutMs,
      );
    });
    const evaluation = this._sendCommand(view, "Runtime.evaluate", {
      expression,
      awaitPromise: true,
      returnByValue: true,
      timeout: timeoutMs,
    });
    return Promise.race([evaluation, timeout]).finally(() => {
      if (timer) clearTimeout(timer);
    });
  }

  /**
   * `evaluate`: run an agent-supplied async JS snippet in the active tab and
   * return its JSON value (`{ ok, value, truncated, url, title }`).
   *
   * Argument problems (empty / oversized script) are RPC-level failures. A
   * script that throws or times out is a *result* the agent can act on, so it
   * is reported inside a successful payload (`ok: false` + `error`) together
   * with the page `url` / `title`, rather than as a transport error.
   */
  private async _handleEvaluate(
    payload: Record<string, unknown>,
  ): Promise<BrowserActionResult> {
    const tab = this._activeTab();
    if (!tab) {
      return { ok: false, result: {}, error: { code: "no_active_tab", message: "co-browser has no active tab" } };
    }
    const script = typeof payload.script === "string" ? payload.script : "";
    if (!script.trim()) {
      return {
        ok: false,
        result: { action: "evaluate" },
        error: { code: "invalid_script", message: "evaluate requires a non-empty 'script'" },
      };
    }
    if (script.length > MAX_EVALUATE_SCRIPT_CHARS) {
      return {
        ok: false,
        result: { action: "evaluate" },
        error: {
          code: "script_too_large",
          message: `script is ${script.length} characters; the limit is ${MAX_EVALUATE_SCRIPT_CHARS}`,
        },
      };
    }

    this._refreshTab(tab);
    const context = { url: tab.url, title: tab.title };
    try {
      const response = await this._evaluateJson(
        tab.view,
        wrapEvaluateExpression(script),
        EVALUATE_TIMEOUT_MS,
      );
      const failure = evaluateException(response.exceptionDetails);
      if (failure !== null) {
        return { ok: true, result: { ok: false, error: failure, ...context } };
      }
      const remote = (response.result ?? {}) as { type?: string; value?: unknown };
      // `returnByValue` omits `value` for undefined; normalize to JSON null.
      const { value, truncated } = truncateEvaluateValue(
        remote.type === "undefined" ? null : remote.value,
        MAX_EVALUATE_RESULT_BYTES,
      );
      return { ok: true, result: { ok: true, value, truncated, ...context } };
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      const timedOut = message.startsWith("evaluate timed out");
      return {
        ok: true,
        result: {
          ok: false,
          error: {
            code: timedOut ? "evaluate_timeout" : "evaluate_error",
            message,
          },
          ...context,
        },
      };
    }
  }

  /**
   * `wait`. Three modes, none of which ever throws on timeout:
   * - only `ms`            -> plain timed sleep (legacy behaviour, unchanged);
   * - no condition, no ms  -> wait for the page to finish loading;
   * - `selector` / `wait_text` (`text`) / `wait_url` (`url`) -> poll every
   *   {@link CONDITION_POLL_INTERVAL_MS} until the condition holds or the
   *   budget (`ms`, default {@link DEFAULT_WAIT_MS}, max {@link MAX_WAIT_MS})
   *   runs out; the result reports `met`.
   */
  private async _handleConditionalWait(
    payload: Record<string, unknown>,
  ): Promise<BrowserActionResult> {
    const selector = payloadString(payload.selector);
    const text = payloadString(payload.wait_text) || payloadString(payload.text);
    const url = payloadString(payload.wait_url) || payloadString(payload.url);
    const hasCondition = selector !== "" || text !== "" || url !== "";
    const requestedMs =
      typeof payload.ms === "number" && Number.isFinite(payload.ms) ? payload.ms : undefined;

    if (!hasCondition && requestedMs !== undefined) {
      const ms = Math.min(requestedMs, MAX_WAIT_MS);
      await sleep(ms);
      return { ok: true, result: { waited: ms } };
    }

    const tab = this._activeTab();
    if (!tab) {
      return { ok: false, result: {}, error: { code: "no_active_tab", message: "co-browser has no active tab" } };
    }
    const view = tab.view;
    const budgetMs = Math.min(requestedMs ?? DEFAULT_WAIT_MS, MAX_WAIT_MS);
    const condition = hasCondition
      ? [selector && `selector:${selector}`, text && `text:${text}`, url && `url:${url}`]
          .filter(Boolean)
          .join(" + ")
      : "load";
    const expression = hasCondition
      ? buildWaitConditionExpression({ selector, text, url })
      : LOAD_CONDITION_EXPRESSION;

    // Fail fast on a malformed CSS selector instead of polling an
    // always-false condition until the timeout. An inconclusive check
    // (e.g. a navigation just destroyed the context) is not treated as invalid.
    if (selector) {
      let definitivelyInvalid = false;
      try {
        const validity = await this._evaluateJson(
          view,
          buildSelectorValidityExpression(selector),
          2_000,
        );
        definitivelyInvalid = remoteBoolean(validity) === false;
      } catch {
        definitivelyInvalid = false;
      }
      if (definitivelyInvalid) {
        return {
          ok: false,
          result: { action: "wait", condition },
          error: { code: "invalid_selector", message: `invalid CSS selector: '${selector}'` },
        };
      }
    }

    const startedAt = Date.now();
    let met = false;
    for (;;) {
      try {
        met = remoteBoolean(await this._evaluateJson(view, expression, 2_000)) === true;
      } catch {
        // A navigation in flight destroys the execution context; keep polling.
        met = false;
      }
      if (met) break;
      const elapsedMs = Date.now() - startedAt;
      if (elapsedMs >= budgetMs) break;
      await sleep(Math.min(CONDITION_POLL_INTERVAL_MS, budgetMs - elapsedMs));
    }
    const elapsedMs = Date.now() - startedAt;

    this._refreshTab(tab);
    return {
      ok: true,
      result: {
        action: "wait",
        condition,
        met,
        elapsedMs,
        waited: elapsedMs,
        url: tab.url,
        title: tab.title,
      },
    };
  }

  /**
   * `screenshot`: capture the active tab as JPEG (quality
   * {@link SCREENSHOT_QUALITY}); re-capture at
   * {@link SCREENSHOT_QUALITY_LARGE} when the base64 still exceeds
   * {@link MAX_SCREENSHOT_BASE64_CHARS}, falling back to PNG if JPEG capture
   * is unsupported. Returns `{ data, mime, format, url, title, width, height }`.
   */
  private async _handleScreenshot(
    _payload: Record<string, unknown>,
  ): Promise<BrowserActionResult> {
    const tab = this._activeTab();
    if (!tab) {
      return { ok: false, result: {}, error: { code: "no_active_tab", message: "co-browser has no active tab" } };
    }
    const view = tab.view;
    const capture = async (params: Record<string, unknown>): Promise<string> => {
      const last = await this._dispatchCommands(view, [
        { method: "Page.captureScreenshot", params },
      ]);
      return typeof last.data === "string" ? last.data : "";
    };
    const jpegParams = (quality: number): Record<string, unknown> =>
      planAction("screenshot", { quality }).commands[0]?.params ?? { format: "jpeg", quality };

    let format: "jpeg" | "png" = "jpeg";
    let data = "";
    try {
      data = await capture(jpegParams(SCREENSHOT_QUALITY));
      if (data.length > MAX_SCREENSHOT_BASE64_CHARS) {
        data = await capture(jpegParams(SCREENSHOT_QUALITY_LARGE));
      }
    } catch {
      try {
        data = await capture({ format: "png" });
        format = "png";
      } catch (pngError) {
        return {
          ok: false,
          result: { action: "screenshot" },
          error: {
            code: "cdp_error",
            message: pngError instanceof Error ? pngError.message : String(pngError),
          },
        };
      }
    }
    if (!data) {
      return {
        ok: false,
        result: { action: "screenshot" },
        error: { code: "screenshot_failed", message: "Page.captureScreenshot returned no image data" },
      };
    }

    this._refreshTab(tab);
    const bounds = view.getBounds();
    const result: Record<string, unknown> = {
      action: "screenshot",
      data,
      mime: format === "png" ? "image/png" : "image/jpeg",
      format,
      url: tab.url,
      title: tab.title,
    };
    if (Number.isFinite(bounds.width) && Number.isFinite(bounds.height)) {
      result.width = Math.round(bounds.width);
      result.height = Math.round(bounds.height);
    }
    return { ok: true, result };
  }

  private async _runManagerLevel(
    action: CobrowserAction,
    payload: Record<string, unknown>,
  ): Promise<BrowserActionResult> {
    switch (action) {
      case "tabs.list": {
        return { ok: true, result: { tabs: this.getTabs() } };
      }
      case "tabs.open": {
        if (!this.visible) {
          this.setVisible(true);
        }
        const rawUrl = typeof payload.url === "string" ? payload.url.trim() : "";
        let url = "about:blank";
        if (rawUrl && rawUrl !== "about:blank") {
          const normalized = normalizeNavigableUrl(rawUrl);
          if (!normalized) {
            return {
              ok: false,
              result: { action },
              error: { code: "invalid_url", message: "only http/https URLs are allowed" },
            };
          }
          url = normalized;
        }
        const anchor = this.activeTabId ?? undefined;
        const tab = await this.newTab(url, anchor);
        return { ok: true, result: { id: tab.id, url: tab.url } };
      }
      case "tabs.close": {
        const targetId = typeof payload.tabId === "string" ? payload.tabId : this.activeTabId;
        if (!targetId) {
          return { ok: false, result: {}, error: { code: "tab_not_found", message: "no tab to close" } };
        }
        if (!this.closeTab(targetId)) {
          return { ok: false, result: {}, error: { code: "tab_not_found", message: `tab '${targetId}' not found` } };
        }
        return { ok: true, result: { closed: targetId } };
      }
      case "wait": {
        const ms = typeof payload.ms === "number" ? Math.min(payload.ms, 30_000) : 500;
        await sleep(ms);
        return { ok: true, result: { waited: ms } };
      }
      default:
        return { ok: false, result: {}, error: { code: "unknown_action", message: `unknown action '${action}'` } };
    }
  }

  private _shapeResult(
    action: CobrowserAction,
    payload: Record<string, unknown>,
    cdpResult: Record<string, unknown>,
  ): BrowserActionResult {
    switch (action) {
      case "open":
      case "navigate":
        return { ok: true, result: { action, url: payload.url ?? "", navigated: true } };
      case "snapshot":
        return {
          ok: true,
          result: {
            action,
            tree: condenseAxTree(cdpResult),
            nodeCount: Array.isArray(cdpResult.nodes) ? cdpResult.nodes.length : 0,
          },
        };
      case "screenshot":
        return { ok: true, result: { action, format: "png", data: cdpResult.data ?? "" } };
      case "click":
        return { ok: true, result: { action, x: payload.x ?? null, y: payload.y ?? null, clicked: true } };
      case "type":
        return { ok: true, result: { action, typed: payload.text ?? "", inserted: true } };
      case "press":
        return { ok: true, result: { action, key: payload.key ?? "", pressed: true } };
      case "scroll":
        return { ok: true, result: { action, deltaX: payload.deltaX ?? 0, deltaY: payload.deltaY ?? 0, scrolled: true } };
      default:
        return { ok: true, result: { action } };
    }
  }
}

export type { CondensedAxNode };
