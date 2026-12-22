/** Cursor-adjacent click-through overlay (M4 desktop shell). */

import { describe, expect, it, vi } from "vitest";
import type { BrowserWindowConstructorOptions } from "electron";

import {
  CursorOverlay,
  OVERLAY_CSP,
  OVERLAY_HEIGHT,
  OVERLAY_HINT,
  OVERLAY_STOP_LABEL,
  OVERLAY_WIDTH,
  buildOverlayDataUrl,
  buildOverlayHtml,
  buildOverlayUpdateExpression,
  computeOverlayBounds,
  type OverlayScreenHelper,
  type OverlayWindowLike,
} from "../src/main/desktop/overlay";

class FakeOverlayWindow implements OverlayWindowLike {
  options: BrowserWindowConstructorOptions;
  loadedUrl = "";
  calls: string[] = [];
  destroyed = false;
  hidden = false;
  bounds = { x: 0, y: 0, width: 0, height: 0 };
  executeJavaScript = vi.fn(
    async (_code: string, _userGesture?: boolean): Promise<boolean> => true,
  );

  webContents = {
    executeJavaScript: (code: string, userGesture?: boolean) =>
      this.executeJavaScript(code, userGesture),
  };

  constructor(options: BrowserWindowConstructorOptions) {
    this.options = options;
  }

  setAlwaysOnTop = vi.fn((flag: boolean, level?: string) => {
    this.calls.push(`alwaysOnTop:${flag}:${level}`);
  });
  setIgnoreMouseEvents = vi.fn(
    (ignore: boolean, options?: { forward?: boolean }) => {
      this.calls.push(`ignoreMouse:${ignore}:${String(options?.forward)}`);
    },
  );
  setVisibleOnAllWorkspaces = vi.fn(
    (visible: boolean, options?: { visibleOnFullScreen?: boolean }) => {
      this.calls.push(
        `allWorkspaces:${visible}:${String(options?.visibleOnFullScreen)}`,
      );
    },
  );
  setContentProtection = vi.fn((enable: boolean) => {
    this.calls.push(`contentProtection:${enable}`);
  });
  setBounds = vi.fn((bounds: { x: number; y: number; width: number; height: number }) => {
    this.bounds = bounds;
  });
  showInactive = vi.fn(() => {
    this.hidden = false;
  });
  hide = vi.fn(() => {
    this.hidden = true;
  });
  isDestroyed = vi.fn(() => this.destroyed);
  destroy = vi.fn(() => {
    this.destroyed = true;
  });
  loadURL = vi.fn((url: string) => {
    this.loadedUrl = url;
    return Promise.resolve();
  });
}

function makeOverlay(cursor = { x: 100, y: 100 }) {
  const windows: FakeOverlayWindow[] = [];
  const screen: OverlayScreenHelper = {
    getCursorScreenPoint: () => cursor,
    getDisplayBounds: () => ({ x: 0, y: 0, width: 1920, height: 1080 }),
  };
  const overlay = new CursorOverlay({
    createWindow: (options) => {
      const win = new FakeOverlayWindow(options);
      windows.push(win);
      return win;
    },
    screen,
  });
  return { overlay, windows, win: windows[0]!, screen };
}

async function flush(): Promise<void> {
  await Promise.resolve();
  await Promise.resolve();
  await Promise.resolve();
}

describe("desktop cursor overlay", () => {
  it("creates a transparent click-through, non-focusable, content-protected window", () => {
    const { windows, win } = makeOverlay();
    expect(windows).toHaveLength(1);
    const options = win.options;
    expect(options.frame).toBe(false);
    expect(options.transparent).toBe(true);
    expect(options.resizable).toBe(false);
    expect(options.movable).toBe(false);
    expect(options.focusable).toBe(false);
    expect(options.skipTaskbar).toBe(true);
    expect(options.hasShadow).toBe(false);
    expect(options.show).toBe(false);
    expect(options.width).toBe(OVERLAY_WIDTH);
    expect(options.height).toBe(OVERLAY_HEIGHT);

    expect(win.setAlwaysOnTop).toHaveBeenCalledWith(true, "screen-saver");
    expect(win.setIgnoreMouseEvents).toHaveBeenCalledWith(true, { forward: true });
    expect(win.setVisibleOnAllWorkspaces).toHaveBeenCalledWith(true, {
      visibleOnFullScreen: true,
    });
    expect(win.setContentProtection).toHaveBeenCalledWith(true);
  });

  it("renders strict-CSP inline HTML with the hint and Stop badge", () => {
    const html = buildOverlayHtml();
    expect(html).toContain(`Content-Security-Policy" content="${OVERLAY_CSP}"`);
    expect(html).toContain("default-src 'none'");
    expect(html).toContain("style-src 'unsafe-inline'");
    expect(html).toContain(OVERLAY_HINT);
    expect(html).toContain(OVERLAY_STOP_LABEL);
    expect(html).toContain("transparent");

    const url = buildOverlayDataUrl();
    expect(url.startsWith("data:text/html;charset=utf-8,")).toBe(true);
    expect(decodeURIComponent(url)).toContain(OVERLAY_HINT);
  });

  it("clamps the pill near the cursor without overflowing screen edges", () => {
    const display = { x: 0, y: 0, width: 800, height: 600 };
    // Bottom-right: flips to the left/above the cursor.
    const bottomRight = computeOverlayBounds(
      { x: 790, y: 590 },
      display,
      OVERLAY_WIDTH,
      OVERLAY_HEIGHT,
    );
    expect(bottomRight.x).toBe(790 - OVERLAY_WIDTH - 16);
    expect(bottomRight.y).toBe(590 - OVERLAY_HEIGHT - 20);
    expect(bottomRight.x + bottomRight.width).toBeLessThanOrEqual(800 - 8);
    expect(bottomRight.y + bottomRight.height).toBeLessThanOrEqual(600 - 8);

    // Top-left negative cursor is clamped inside the display.
    const topLeft = computeOverlayBounds(
      { x: -100, y: -100 },
      display,
      OVERLAY_WIDTH,
      OVERLAY_HEIGHT,
    );
    expect(topLeft.x).toBe(8);
    expect(topLeft.y).toBe(8);

    // Secondary monitor coordinates keep the display offset.
    const secondary = computeOverlayBounds(
      { x: 1930, y: 30 },
      { x: 1920, y: 0, width: 1920, height: 1080 },
      OVERLAY_WIDTH,
      OVERLAY_HEIGHT,
    );
    expect(secondary.x).toBeGreaterThanOrEqual(1920 + 8);
    expect(secondary.y).toBeGreaterThanOrEqual(8);
  });

  it("shows, updates position/content, hides and destroys cleanly", async () => {
    const cursor = { x: 100, y: 120 };
    const { overlay, win } = makeOverlay(cursor);
    overlay.show({ action: "正在点击「登录」" });
    await flush();

    expect(win.showInactive).toHaveBeenCalledTimes(1);
    expect(overlay.isVisible()).toBe(true);
    expect(win.setBounds).toHaveBeenCalled();
    expect(win.bounds).toMatchObject({ x: 116, y: 140, width: OVERLAY_WIDTH, height: OVERLAY_HEIGHT });
    expect(win.executeJavaScript).toHaveBeenCalled();
    const showExpr = String(win.executeJavaScript.mock.calls[0]?.[0]);
    expect(showExpr).toContain("正在点击「登录」");
    expect(showExpr).toContain("textContent");

    overlay.update({ action: "正在输入" }, { x: 400, y: 300 });
    await flush();
    expect(win.bounds).toMatchObject({ x: 416, y: 320 });
    const updateExpr = String(win.executeJavaScript.mock.calls.at(-1)?.[0]);
    expect(updateExpr).toContain("正在输入");

    overlay.hide();
    expect(win.hide).toHaveBeenCalledTimes(1);
    expect(overlay.isVisible()).toBe(false);

    overlay.destroy();
    expect(win.destroy).toHaveBeenCalledTimes(1);
  });

  it("passes status updates through JSON-escaped textContent (XSS-safe)", async () => {
    const hostile = `"><img src=x onerror="alert('x')"></script>`;
    const expression = buildOverlayUpdateExpression({ action: hostile });
    expect(expression).not.toContain("<img");
    expect(expression).not.toContain("</script>");
    expect(expression).toContain("\\u003cimg");
    expect(expression).toContain("textContent");
    expect(expression).not.toContain("innerHTML");

    const { overlay, win } = makeOverlay();
    overlay.show({ action: hostile });
    await flush();
    const executed = String(win.executeJavaScript.mock.calls.at(-1)?.[0]);
    expect(executed).not.toContain("<img");
    expect(executed).toContain("\\u003cimg");
  });
});
