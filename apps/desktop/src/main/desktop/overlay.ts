/**
 * Cursor-adjacent click-through status overlay (M4 desktop shell).
 *
 * A frameless, transparent, non-focusable Electron BrowserWindow rendered
 * from a strict-CSP inline HTML data URL. It never steals clicks or focus:
 * mouse events are ignored and forwarded, it floats above every workspace
 * (including full-screen apps), and screen-capture protection is enabled.
 *
 * Electron is injected (window factory + screen helper) so the whole module
 * is unit-testable headlessly without a display server.
 */

import type { BrowserWindowConstructorOptions } from "electron";

import type { DesktopOverlayStatus } from "../../shared/ipc-contract";

export interface DesktopPoint {
  x: number;
  y: number;
}

export interface DesktopScreenBounds {
  x: number;
  y: number;
  width: number;
  height: number;
}

/** Minimal structural subset of Electron BrowserWindow used by the overlay. */
export interface OverlayWindowLike {
  setAlwaysOnTop(flag: boolean, level?: string): void;
  setIgnoreMouseEvents(ignore: boolean, options?: { forward?: boolean }): void;
  setVisibleOnAllWorkspaces(
    visible: boolean,
    options?: { visibleOnFullScreen?: boolean },
  ): void;
  setContentProtection(enable: boolean): void;
  setBounds?(bounds: DesktopScreenBounds): void;
  setPosition?(x: number, y: number): void;
  showInactive(): void;
  hide(): void;
  isDestroyed(): boolean;
  destroy(): void;
  loadURL(url: string): Promise<unknown> | void;
  webContents: {
    executeJavaScript(code: string, userGesture?: boolean): Promise<unknown> | unknown;
  };
}

export type OverlayWindowFactory = (
  options: BrowserWindowConstructorOptions,
) => OverlayWindowLike;

export interface OverlayScreenHelper {
  getCursorScreenPoint(): DesktopPoint;
  /** Bounds of the display containing (or nearest to) the point. */
  getDisplayBounds(point: DesktopPoint): DesktopScreenBounds;
}

export const OVERLAY_WIDTH = 380;
export const OVERLAY_HEIGHT = 64;
export const OVERLAY_EDGE_MARGIN = 8;
export const OVERLAY_CURSOR_OFFSET_X = 16;
export const OVERLAY_CURSOR_OFFSET_Y = 20;
export const OVERLAY_HINT = "按 Esc 或移动鼠标即可接管";
export const OVERLAY_STOP_LABEL = "Stop";
export const OVERLAY_DEFAULT_ACTION = "OvO 正在操作桌面";
export const OVERLAY_CSP =
  "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'";

/** JSON literal safe to embed in an evaluated JS expression. */
function safeJsonLiteral(value: unknown): string {
  return JSON.stringify(value).replace(/[<>&\u2028\u2029]/g, (char) => {
    return `\\u${char.charCodeAt(0).toString(16).padStart(4, "0")}`;
  });
}

/** Normalize arbitrary overlay status payloads (renderer/IPC may pass strings). */
export function normalizeOverlayStatus(
  status: DesktopOverlayStatus | string | null | undefined,
): DesktopOverlayStatus {
  if (typeof status === "string") {
    const action = status.trim();
    return { action: action || OVERLAY_DEFAULT_ACTION };
  }
  const action =
    status && typeof status.action === "string" && status.action.trim()
      ? status.action
      : OVERLAY_DEFAULT_ACTION;
  const detail =
    status && typeof status.detail === "string" && status.detail.length > 0
      ? status.detail
      : null;
  return detail === null ? { action } : { action, detail };
}

export function buildOverlayWindowOptions(
  width: number = OVERLAY_WIDTH,
  height: number = OVERLAY_HEIGHT,
): BrowserWindowConstructorOptions {
  return {
    width,
    height,
    frame: false,
    transparent: true,
    resizable: false,
    movable: false,
    focusable: false,
    skipTaskbar: true,
    hasShadow: false,
    show: false,
    alwaysOnTop: true,
    acceptFirstMouse: false,
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      devTools: false,
      spellcheck: false,
    },
  };
}

/** Static inline HTML for the dark translucent status pill (no interpolation). */
export function buildOverlayHtml(): string {
  return `<!doctype html>
<html>
<head>
<meta charset="utf-8" />
<meta http-equiv="Content-Security-Policy" content="${OVERLAY_CSP}" />
<style>
  :root { color-scheme: dark; }
  html, body {
    margin: 0;
    padding: 0;
    width: 100%;
    height: 100%;
    overflow: hidden;
    background: transparent;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    -webkit-user-select: none;
    user-select: none;
  }
  #ovo-pill {
    box-sizing: border-box;
    margin: 4px;
    width: calc(100% - 8px);
    height: calc(100% - 8px);
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 8px 12px;
    border-radius: 14px;
    background: rgba(14, 17, 19, 0.86);
    border: 1px solid rgba(20, 184, 166, 0.55);
    box-shadow: 0 10px 30px rgba(0, 0, 0, 0.45);
    color: #f8fafc;
    backdrop-filter: blur(14px);
  }
  #ovo-dot {
    width: 9px;
    height: 9px;
    border-radius: 50%;
    background: #14b8a6;
    box-shadow: 0 0 0 4px rgba(20, 184, 166, 0.16);
    flex: 0 0 auto;
  }
  #ovo-copy {
    display: flex;
    flex-direction: column;
    min-width: 0;
    flex: 1 1 auto;
    gap: 2px;
  }
  #ovo-action {
    font-size: 13px;
    font-weight: 600;
    letter-spacing: 0.01em;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  #ovo-detail {
    display: none;
    font-size: 11px;
    color: #99f6e4;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  #ovo-hint {
    font-size: 11px;
    color: #94a3b8;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  #ovo-stop {
    flex: 0 0 auto;
    padding: 3px 8px;
    border-radius: 999px;
    border: 1px solid rgba(248, 113, 113, 0.55);
    background: rgba(127, 29, 29, 0.55);
    color: #fecaca;
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.04em;
  }
</style>
</head>
<body>
  <div id="ovo-pill" role="status" aria-live="polite">
    <span id="ovo-dot"></span>
    <div id="ovo-copy">
      <span id="ovo-action">${OVERLAY_DEFAULT_ACTION}</span>
      <span id="ovo-detail"></span>
      <span id="ovo-hint">${OVERLAY_HINT}</span>
    </div>
    <span id="ovo-stop">${OVERLAY_STOP_LABEL}</span>
  </div>
</body>
</html>`;
}

export function buildOverlayDataUrl(): string {
  return `data:text/html;charset=utf-8,${encodeURIComponent(buildOverlayHtml())}`;
}

/**
 * Build the executeJavaScript expression that updates the pill content.
 * All values go through JSON.stringify + script-context escaping and are
 * written via textContent — never raw HTML interpolation.
 */
export function buildOverlayUpdateExpression(
  status: DesktopOverlayStatus | string | null | undefined,
): string {
  const normalized = normalizeOverlayStatus(status);
  return `(() => {
  const status = ${safeJsonLiteral(normalized)};
  const actionEl = document.getElementById("ovo-action");
  if (actionEl) actionEl.textContent = String(status.action || "");
  const detailEl = document.getElementById("ovo-detail");
  if (detailEl) {
    const detail = status.detail == null ? "" : String(status.detail);
    detailEl.textContent = detail;
    detailEl.style.display = detail ? "block" : "none";
  }
  const hintEl = document.getElementById("ovo-hint");
  if (hintEl) hintEl.textContent = ${safeJsonLiteral(OVERLAY_HINT)};
  const stopEl = document.getElementById("ovo-stop");
  if (stopEl) stopEl.textContent = ${safeJsonLiteral(OVERLAY_STOP_LABEL)};
  return true;
})()`;
}

/** Position the pill near the cursor without overflowing the screen edges. */
export function computeOverlayBounds(
  cursorPoint: DesktopPoint,
  displayBounds: DesktopScreenBounds,
  width: number = OVERLAY_WIDTH,
  height: number = OVERLAY_HEIGHT,
): DesktopScreenBounds {
  const margin = OVERLAY_EDGE_MARGIN;
  let x = cursorPoint.x + OVERLAY_CURSOR_OFFSET_X;
  let y = cursorPoint.y + OVERLAY_CURSOR_OFFSET_Y;

  // Flip to the other side of the cursor when the pill would overflow.
  if (x + width > displayBounds.x + displayBounds.width - margin) {
    x = cursorPoint.x - width - OVERLAY_CURSOR_OFFSET_X;
  }
  if (y + height > displayBounds.y + displayBounds.height - margin) {
    y = cursorPoint.y - height - OVERLAY_CURSOR_OFFSET_Y;
  }

  const minX = displayBounds.x + margin;
  const maxX = Math.max(minX, displayBounds.x + displayBounds.width - width - margin);
  const minY = displayBounds.y + margin;
  const maxY = Math.max(minY, displayBounds.y + displayBounds.height - height - margin);

  x = Math.min(Math.max(x, minX), maxX);
  y = Math.min(Math.max(y, minY), maxY);

  return { x: Math.round(x), y: Math.round(y), width, height };
}

export interface CursorOverlayOptions {
  createWindow?: OverlayWindowFactory;
  windowFactory?: OverlayWindowFactory;
  screen: OverlayScreenHelper;
  width?: number;
  height?: number;
}

export class CursorOverlay {
  private readonly win: OverlayWindowLike;
  private readonly screen: OverlayScreenHelper;
  private readonly width: number;
  private readonly height: number;
  private readonly ready: Promise<void>;
  private visible = false;
  private destroyed = false;

  constructor(options: CursorOverlayOptions) {
    const factory = options.createWindow ?? options.windowFactory;
    if (!factory) throw new Error("CursorOverlay requires a window factory");
    this.screen = options.screen;
    this.width = options.width ?? OVERLAY_WIDTH;
    this.height = options.height ?? OVERLAY_HEIGHT;
    this.win = factory(buildOverlayWindowOptions(this.width, this.height));

    // Security + UX baseline for a click-through, non-focusable overlay.
    this.win.setAlwaysOnTop(true, "screen-saver");
    this.win.setIgnoreMouseEvents(true, { forward: true });
    this.win.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });
    this.win.setContentProtection(true);

    this.ready = Promise.resolve(this.win.loadURL(buildOverlayDataUrl()))
      .then(() => undefined)
      .catch(() => undefined);
  }

  private applyStatus(status: DesktopOverlayStatus): void {
    if (this.destroyed) return;
    const expression = buildOverlayUpdateExpression(status);
    void this.ready
      .then(() => {
        if (this.destroyed || this.win.isDestroyed()) return;
        return this.win.webContents.executeJavaScript(expression);
      })
      .catch(() => undefined);
  }

  updatePosition(
    cursorPoint: DesktopPoint,
    displayBounds: DesktopScreenBounds,
  ): DesktopScreenBounds {
    const bounds = computeOverlayBounds(
      cursorPoint,
      displayBounds,
      this.width,
      this.height,
    );
    if (!this.destroyed && !this.win.isDestroyed()) {
      if (typeof this.win.setBounds === "function") {
        this.win.setBounds(bounds);
      } else {
        this.win.setPosition?.(bounds.x, bounds.y);
      }
    }
    return bounds;
  }

  show(status?: DesktopOverlayStatus | string | null): void {
    if (this.destroyed) return;
    const normalized = normalizeOverlayStatus(status);
    const cursor = this.screen.getCursorScreenPoint();
    const display = this.screen.getDisplayBounds(cursor);
    this.updatePosition(cursor, display);
    this.applyStatus(normalized);
    this.visible = true;
    this.win.showInactive();
  }

  update(
    status: DesktopOverlayStatus | string,
    cursorPoint?: DesktopPoint,
  ): void {
    if (this.destroyed) return;
    const normalized = normalizeOverlayStatus(status);
    if (cursorPoint) {
      this.updatePosition(
        cursorPoint,
        this.screen.getDisplayBounds(cursorPoint),
      );
    }
    this.applyStatus(normalized);
  }

  hide(): void {
    if (this.destroyed) return;
    this.visible = false;
    if (!this.win.isDestroyed()) this.win.hide();
  }

  destroy(): void {
    if (this.destroyed) return;
    this.destroyed = true;
    this.visible = false;
    if (!this.win.isDestroyed()) this.win.destroy();
  }

  isVisible(): boolean {
    return this.visible;
  }

  getWindow(): OverlayWindowLike {
    return this.win;
  }
}

export { CursorOverlay as DesktopOverlay };
export { CursorOverlay as ClickThroughOverlay };
