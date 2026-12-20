/**
 * CobrowserManager — the built-in human-collaborative browser (Phase 3
 * P3-PR3). A right-side split panel hosting a native Electron
 * `WebContentsView` driven entirely over CDP (`webContents.debugger`):
 *
 * - **Persistent cookie partition** (`persist:ovo-cobrowser-<profile>`) —
 *   login state survives restarts; the Agent resumes with the latest session.
 * - **Zero system permissions** on Win/Mac/Linux — every pointer/key event is
 *   synthesized through CDP; the physical mouse is NEVER grabbed.
 * - **One-click takeover lock**: while a human operates (login / CAPTCHA) in
 *   the SAME window, Agent browser commands pause and return the explicit
 *   `human_takeover_active` state; handing back resumes instantly.
 * - Implements the shared engine's `BrowserHandler` contract, so the cloud
 *   Agent drives it through `target_device` routing.
 */

import { BrowserWindow, WebContentsView } from "electron";

import type { BrowserActionResult, BrowserHandler } from "@ovo/device-agent";

import {
  condenseAxTree,
  isCobrowserAction,
  planAction,
  type CobrowserAction,
} from "./cdp-actions";
import { TakeoverLock, type TakeoverState } from "./takeover";

export interface CobrowserOptions {
  /** Persistent cookie partition profile (default: "default"). */
  profile?: string;
  onVisibilityChange?: (visible: boolean) => void;
  onTakeoverChange?: (state: TakeoverState) => void;
}

interface Tab {
  id: string;
  view: WebContentsView;
  attached: boolean;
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

  constructor(options: CobrowserOptions = {}) {
    this.options = options;
    this.partition = `persist:ovo-cobrowser-${options.profile ?? "default"}`;
  }

  // -- window attachment ---------------------------------------------------------

  /** Attach the co-browser panel to a BrowserWindow (right-side split). */
  attach(hostWindow: BrowserWindow): void {
    this.hostWindow = hostWindow;
    if (this.activeTabId === null) {
      void this.openTab("about:blank", true);
    }
  }

  detach(): void {
    for (const tab of this.tabs) {
      this._detachView(tab);
    }
    this.tabs.length = 0;
    this.activeTabId = null;
    this.hostWindow = null;
  }

  // -- layout ----------------------------------------------------------------------

  setVisible(visible: boolean): void {
    this.visible = visible;
    this._relayout();
    this.options.onVisibilityChange?.(visible);
  }

  isVisible(): boolean {
    return this.visible;
  }

  setWidthPercent(percent: number): void {
    this.widthPercent = Math.min(80, Math.max(15, percent));
    this._relayout();
  }

  getWidthPercent(): number {
    return this.widthPercent;
  }

  private _relayout(): void {
    const host = this.hostWindow;
    const active = this.tabs.find((tab) => tab.id === this.activeTabId);
    if (!host || !active) return;
    const size = host.getContentSize();
    const width = size[0] ?? 0;
    const height = size[1] ?? 0;
    if (!this.visible) {
      this._detachView(active);
      return;
    }
    const panelWidth = Math.round((width * this.widthPercent) / 100);
    active.view.setBounds({ x: width - panelWidth, y: 0, width: panelWidth, height });
    if (!active.attached) {
      host.contentView.addChildView(active.view);
      active.attached = true;
    }
  }

  // -- tabs ------------------------------------------------------------------------

  private async openTab(url: string, activate: boolean): Promise<Tab> {
    const view = new WebContentsView({
      webPreferences: {
        partition: this.partition,
        sandbox: true,
        contextIsolation: true,
      },
    });
    view.webContents.debugger.attach("1.3");
    const tab: Tab = { id: `tab-${++this.tabSequence}`, view, attached: false };
    this.tabs.push(tab);
    if (activate) {
      for (const other of this.tabs) {
        if (other !== tab) this._detachView(other);
      }
      this.activeTabId = tab.id;
    }
    if (url && url !== "about:blank") {
      await view.webContents.loadURL(url).catch(() => undefined);
    }
    this._relayout();
    return tab;
  }

  private _detachView(tab: Tab): void {
    if (tab.attached && this.hostWindow) {
      this.hostWindow.contentView.removeChildView(tab.view);
    }
    tab.attached = false;
  }

  private _activeView(): WebContentsView | null {
    const active = this.tabs.find((tab) => tab.id === this.activeTabId);
    return active?.view ?? null;
  }

  // -- takeover lock -----------------------------------------------------------------

  takeover(): TakeoverState {
    const state = this.lock.takeover();
    this.options.onTakeoverChange?.(state);
    return state;
  }

  handBack(): TakeoverState {
    const state = this.lock.handBack();
    this.options.onTakeoverChange?.(state);
    return state;
  }

  // -- BrowserHandler contract (the cloud Agent's entry point) -----------------------

  async action(action: string, payload: Record<string, unknown>): Promise<BrowserActionResult> {
    // The human holds the lock: every Agent browser command pauses with the
    // explicit state (the model can retry after hand-back).
    const guard = this.lock.guard();
    if (!guard.allowed) {
      return {
        ok: false,
        result: {},
        error: { code: guard.reason?.code ?? "human_takeover_active", message: guard.reason?.message ?? "human takeover active" },
      };
    }

    if (!isCobrowserAction(action)) {
      return {
        ok: false,
        result: {},
        error: { code: "unknown_action", message: `unknown co-browser action '${action}'` },
      };
    }

    const plan = planAction(action, payload);

    if (plan.managerLevel) {
      return await this._runManagerLevel(action as CobrowserAction, payload);
    }

    const view = this._activeView();
    if (!view) {
      return { ok: false, result: {}, error: { code: "no_active_tab", message: "co-browser has no active tab" } };
    }

    try {
      let lastResult: Record<string, unknown> = {};
      for (const command of plan.commands) {
        const result = (await view.webContents.debugger.sendCommand(command.method, command.params)) as
          | Record<string, unknown>
          | undefined;
        lastResult = result ?? {};
      }
      return this._shapeResult(action as CobrowserAction, payload, lastResult);
    } catch (error) {
      return {
        ok: false,
        result: {},
        error: { code: "cdp_error", message: error instanceof Error ? error.message : String(error) },
      };
    }
  }

  private async _runManagerLevel(
    action: CobrowserAction,
    payload: Record<string, unknown>,
  ): Promise<BrowserActionResult> {
    switch (action) {
      case "tabs.list": {
        const tabs = this.tabs.map((tab) => ({
          id: tab.id,
          url: tab.view.webContents.getURL(),
          title: tab.view.webContents.getTitle(),
          active: tab.id === this.activeTabId,
        }));
        return { ok: true, result: { tabs } };
      }
      case "tabs.open": {
        const url = typeof payload.url === "string" && payload.url ? payload.url : "about:blank";
        const tab = await this.openTab(url, true);
        return { ok: true, result: { id: tab.id, url } };
      }
      case "tabs.close": {
        const targetId = typeof payload.tabId === "string" ? payload.tabId : this.activeTabId;
        const index = this.tabs.findIndex((tab) => tab.id === targetId);
        if (index === -1) {
          return { ok: false, result: {}, error: { code: "tab_not_found", message: `tab '${targetId}' not found` } };
        }
        const [closed] = this.tabs.splice(index, 1);
        if (closed) {
          this._detachView(closed);
          closed.view.webContents.close();
        }
        if (this.activeTabId === targetId) {
          const next = this.tabs[this.tabs.length - 1] ?? null;
          this.activeTabId = next?.id ?? null;
          if (next) this._relayout();
        }
        return { ok: true, result: { closed: targetId } };
      }
      case "wait": {
        const ms = typeof payload.ms === "number" ? Math.min(payload.ms, 30_000) : 500;
        await new Promise((resolve) => setTimeout(resolve, ms));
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
          result: { action, tree: condenseAxTree(cdpResult), nodeCount: Array.isArray(cdpResult.nodes) ? cdpResult.nodes.length : 0 },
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