/**
 * Browser handler contract — the extension point for the Phase 3 P3-PR3
 * Electron `WebContentsView` + CDP co-browser. The shared engine only knows
 * this interface, so the Electron app injects the real CDP driver while the
 * headless CLI (and unit tests) inject the null/fake handlers.
 */

export interface BrowserActionResult {
  ok: boolean;
  result: Record<string, unknown>;
  error?: { code: string; message: string };
}

export interface BrowserHandler {
  /** `action`: "open" | "navigate" | "snapshot" (v4 browser.* ops). */
  action(action: string, payload: Record<string, unknown>): Promise<BrowserActionResult>;
}

/** Headless environments (and tests) get an explicit, honest refusal. */
export class NullBrowserHandler implements BrowserHandler {
  async action(action: string): Promise<BrowserActionResult> {
    return {
      ok: false,
      result: {},
      error: {
        code: "browser_unavailable",
        message: `no browser surface on this device (action '${action}' needs the co-browser)`,
      },
    };
  }
}