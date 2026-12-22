/**
 * CDP action mapping (PURE — unit-testable without Electron).
 *
 * Maps every co-browser action to Chrome DevTools Protocol commands that run
 * over `webContents.debugger` (Electron's CDP surface). Zero system
 * permissions on Win/Mac/Linux; the physical mouse is NEVER grabbed — every
 * pointer event is synthesized through CDP.
 */

export interface CdpCommand {
  method: string;
  params?: Record<string, unknown>;
}

/**
 * The action vocabulary of the co-browser. Classic actions ride the v4
 * `browser.action` op; `evaluate` (and a conditional `wait`) ride
 * `device.mcp_call` instead, because their free-form parameters do not fit the
 * closed `browser.action` branch (see `packages/protocol`).
 */
export const COBROWSER_ACTIONS = [
  "open",
  "navigate",
  "snapshot",
  "click",
  "type",
  "press",
  "scroll",
  "screenshot",
  "tabs.list",
  "tabs.open",
  "tabs.close",
  "wait",
  "evaluate",
] as const;

export type CobrowserAction = (typeof COBROWSER_ACTIONS)[number];

export interface ActionPlan {
  /** CDP commands to send, in order (empty for manager-level actions). */
  commands: CdpCommand[];
  /** True when the action is handled by the manager itself (tabs.*, wait). */
  managerLevel: boolean;
}

export interface AxBounds {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface CondensedAxNode {
  ref: string;
  role?: string;
  name?: string;
  value?: string;
  backendDOMNodeId?: number;
  bounds?: AxBounds;
}

export function isCobrowserAction(value: string): value is CobrowserAction {
  return (COBROWSER_ACTIONS as readonly string[]).includes(value);
}

/** Mouse-key codes for Input.dispatchKeyEvent (the common subset). */
const KEY_CODES: Record<string, { keyCode: number; key: string }> = {
  enter: { keyCode: 13, key: "Enter" },
  tab: { keyCode: 9, key: "Tab" },
  escape: { keyCode: 27, key: "Escape" },
  space: { keyCode: 32, key: " " },
  backspace: { keyCode: 8, key: "Backspace" },
  arrowup: { keyCode: 38, key: "ArrowUp" },
  arrowdown: { keyCode: 40, key: "ArrowDown" },
  arrowleft: { keyCode: 37, key: "ArrowLeft" },
  arrowright: { keyCode: 39, key: "ArrowRight" },
};

export function planAction(action: string, payload: Record<string, unknown>): ActionPlan {
  switch (action) {
    case "open":
    case "navigate": {
      const rawUrl = typeof payload.url === "string" ? payload.url.trim() : "";
      if (!isAllowedBrowserUrl(rawUrl)) {
        return { commands: [], managerLevel: true };
      }
      return {
        commands: [
          {
            method: "Page.navigate",
            params: { url: rawUrl },
          },
        ],
        managerLevel: false,
      };
    }

    case "snapshot":
      // Accessibility tree snapshot (role/name/value condensed by the caller).
      return {
        commands: [
          { method: "Accessibility.enable" },
          { method: "Accessibility.getFullAXTree" },
        ],
        managerLevel: false,
      };

    case "click": {
      const x = num(payload.x);
      const y = num(payload.y);
      return {
        commands: [
          {
            method: "Input.dispatchMouseEvent",
            params: { type: "mousePressed", x, y, button: "left", clickCount: 1 },
          },
          {
            method: "Input.dispatchMouseEvent",
            params: { type: "mouseReleased", x, y, button: "left", clickCount: 1 },
          },
        ],
        managerLevel: false,
      };
    }

    case "type": {
      const text = typeof payload.text === "string" ? payload.text : "";
      return {
        commands: [{ method: "Input.insertText", params: { text } }],
        managerLevel: false,
      };
    }

    case "press": {
      const key = String(payload.key ?? "").toLowerCase();
      const mapped = KEY_CODES[key];
      if (mapped) {
        return {
          commands: [
            {
              method: "Input.dispatchKeyEvent",
              params: { type: "keyDown", key: mapped.key, windowsVirtualKeyCode: mapped.keyCode, nativeVirtualKeyCode: mapped.keyCode },
            },
            {
              method: "Input.dispatchKeyEvent",
              params: { type: "keyUp", key: mapped.key, windowsVirtualKeyCode: mapped.keyCode, nativeVirtualKeyCode: mapped.keyCode },
            },
          ],
          managerLevel: false,
        };
      }
      // Unknown key: synthesize from the character itself.
      const character = key.length > 0 ? key : " ";
      return {
        commands: [
          {
            method: "Input.dispatchKeyEvent",
            params: { type: "keyDown", key: character, windowsVirtualKeyCode: character.charCodeAt(0), nativeVirtualKeyCode: character.charCodeAt(0) },
          },
          {
            method: "Input.insertText",
            params: { text: character },
          },
          {
            method: "Input.dispatchKeyEvent",
            params: { type: "keyUp", key: character, windowsVirtualKeyCode: character.charCodeAt(0), nativeVirtualKeyCode: character.charCodeAt(0) },
          },
        ],
        managerLevel: false,
      };
    }

    case "scroll": {
      const deltaX = num(payload.deltaX) ?? 0;
      const deltaY = num(payload.deltaY) ?? 0;
      return {
        commands: [
          {
            method: "Input.dispatchMouseEvent",
            params: { type: "mouseWheel", x: num(payload.x) ?? 0, y: num(payload.y) ?? 0, deltaX, deltaY },
          },
        ],
        managerLevel: false,
      };
    }

    case "screenshot": {
      // JPEG keeps the base64 payload small enough for SSE / DB / LLM limits.
      // The caller may lower `quality` to re-capture an oversized image.
      const quality = num(payload.quality);
      return {
        commands: [
          {
            method: "Page.captureScreenshot",
            params: { format: "jpeg", quality: quality !== undefined ? clampQuality(quality) : 75 },
          },
        ],
        managerLevel: false,
      };
    }

    case "evaluate":
    case "tabs.list":
    case "tabs.open":
    case "tabs.close":
    case "wait":
    default:
      // tabs.*, wait and evaluate are managed by the CobrowserManager (multiple
      // WebContentsViews, timers and Runtime.evaluate), not by raw CDP commands
      // planned here.
      return { commands: [], managerLevel: true };
  }
}

function clampQuality(quality: number): number {
  return Math.min(100, Math.max(1, Math.round(quality)));
}

function isAllowedBrowserUrl(raw: string): boolean {
  try {
    const parsed = new URL(raw);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

function num(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) ? value : undefined;
}

/** Noisy structural roles that only earn a slot when they carry real content. */
const NOISY_ROLES = new Set(["generic", "none", "InlineTextBox", "LineBreak"]);

function axString(value: unknown): string | undefined {
  if (!value || typeof value !== "object") return undefined;
  const raw = (value as { value?: unknown }).value;
  if (typeof raw === "string") {
    return raw.trim().length > 0 ? raw : undefined;
  }
  if (typeof raw === "number" && Number.isFinite(raw)) return String(raw);
  return undefined;
}

function axBounds(value: unknown): AxBounds | undefined {
  if (!value || typeof value !== "object") return undefined;
  const box = value as Record<string, unknown>;
  if (
    typeof box.x === "number" &&
    typeof box.y === "number" &&
    typeof box.width === "number" &&
    typeof box.height === "number" &&
    Number.isFinite(box.x) &&
    Number.isFinite(box.y) &&
    Number.isFinite(box.width) &&
    Number.isFinite(box.height)
  ) {
    return { x: box.x, y: box.y, width: box.width, height: box.height };
  }
  return undefined;
}

/**
 * Condense an Accessibility.getFullAXTree payload into stable ref-addressed
 * nodes: `{ ref: "e1", role, name, value?, backendDOMNodeId?, bounds? }`.
 * Drops ignored nodes and noisy generic/none/InlineTextBox nodes without
 * meaningful names or values, while retaining interactive + structural roles.
 */
export function condenseAxTree(axTree: unknown, maxNodes = 250): CondensedAxNode[] {
  const nodes = (axTree as { nodes?: Array<Record<string, unknown>> })?.nodes ?? [];
  const condensed: CondensedAxNode[] = [];
  for (const node of nodes) {
    if (condensed.length >= maxNodes) break;
    if (!node || typeof node !== "object") continue;
    if (node.ignored === true) continue;

    const role = axString(node.role);
    const name = axString(node.name);
    const value = axString(node.value);
    const hasContent = name !== undefined || value !== undefined;

    if (role !== undefined && NOISY_ROLES.has(role) && !hasContent) continue;
    if (role === undefined && !hasContent) continue;

    const item: CondensedAxNode = {
      ref: `e${condensed.length + 1}`,
      role,
      name,
    };
    if (value !== undefined) item.value = value;
    if (typeof node.backendDOMNodeId === "number" && Number.isFinite(node.backendDOMNodeId)) {
      item.backendDOMNodeId = node.backendDOMNodeId;
    }
    const bounds = axBounds(node.bounds);
    if (bounds !== undefined) item.bounds = bounds;
    condensed.push(item);
  }
  return condensed;
}

/**
 * Parse a ref-based click payload: `text: "ref:e12"` (with `key` as a
 * backwards-compatible fallback). Returns the canonical ref (`"e12"`) or null
 * when the payload is a raw coordinate click.
 */
export function parseRefFromPayload(payload: Record<string, unknown>): string | null {
  for (const candidate of [payload.text, payload.key]) {
    if (typeof candidate !== "string") continue;
    const match = /^ref:(e\d+)$/i.exec(candidate.trim());
    if (match && match[1]) return match[1].toLowerCase();
  }
  return null;
}

/**
 * Wrap an agent-supplied JS snippet in an async IIFE for `Runtime.evaluate`.
 *
 * - Snippets that look like statements (they `return`, or contain `;` / a
 *   newline) become the IIFE body: `(async () => { <script> })()`.
 * - Anything else is treated as an expression and returned:
 *   `(async () => { return (<script>); })()`.
 *
 * `await` works in both forms. Wrapping in an IIFE keeps `return` legal and
 * stops top-level `const`/`let` from colliding across repeated evaluations.
 */
export function wrapEvaluateExpression(script: string): string {
  const looksLikeStatements =
    /\breturn\b/.test(script) || script.includes(";") || script.includes("\n");
  if (looksLikeStatements) {
    return `(async () => { ${script}\n })()`;
  }
  return `(async () => { return (${script}); })()`;
}

/** Load condition used by a bare `wait` (no selector / text / url). */
export const LOAD_CONDITION_EXPRESSION = 'document.readyState === "complete"';

/**
 * Build the boolean JS expression polled by a conditional `wait`.
 *
 * Every literal is embedded through `JSON.stringify`, so a selector or text
 * containing quotes/backslashes/newlines can never break out of the string.
 * - `selector` — an element matches AND is visible (`offsetParent !== null`
 *   or it has client rects, and it is not `visibility: hidden`). An invalid
 *   selector evaluates to `false` instead of throwing.
 * - `text` — `document.body.innerText` contains the text.
 * - `url` — `window.location.href` contains the URL fragment.
 *
 * Conditions combine with AND; with none set it degrades to the load
 * condition.
 */
export function buildWaitConditionExpression(opts: {
  selector?: string;
  text?: string;
  url?: string;
}): string {
  const checks: string[] = [];
  if (opts.selector) {
    checks.push(
      "(() => {" +
        `try { const el = document.querySelector(${JSON.stringify(opts.selector)});` +
        " if (!el) return false;" +
        " if (window.getComputedStyle(el).visibility === \"hidden\") return false;" +
        " return el.offsetParent !== null || el.getClientRects().length > 0;" +
        "} catch { return false; }" +
        "})()",
    );
  }
  if (opts.text) {
    checks.push(
      `(document.body !== null && document.body !== undefined && document.body.innerText.includes(${JSON.stringify(opts.text)}))`,
    );
  }
  if (opts.url) {
    checks.push(`window.location.href.includes(${JSON.stringify(opts.url)})`);
  }
  return checks.length > 0 ? checks.join(" && ") : LOAD_CONDITION_EXPRESSION;
}

/**
 * Boolean JS expression telling whether `selector` is a valid CSS selector.
 * Lets a conditional wait fail fast with `invalid_selector` instead of polling
 * an always-false condition until the timeout.
 */
export function buildSelectorValidityExpression(selector: string): string {
  return (
    "(() => { try { document.querySelector(" +
    JSON.stringify(selector) +
    "); return true; } catch { return false; } })()"
  );
}

export interface TruncatedEvaluateValue {
  value: unknown;
  truncated: boolean;
}

const utf8 = new TextEncoder();

/** UTF-8 byte length of the JSON encoding of `value` (0 when not serializable). */
function jsonByteLength(value: unknown): number {
  const encoded = JSON.stringify(value);
  return encoded === undefined ? 0 : utf8.encode(encoded).length;
}

/**
 * Largest `n` in `[0, total]` for which `fits(n)` holds, assuming `fits` is
 * monotonic (true for `n` implies true for every smaller `n`).
 */
function largestFittingPrefix(total: number, fits: (count: number) => boolean): number {
  let low = 0;
  let high = total;
  while (low < high) {
    const mid = Math.ceil((low + high) / 2);
    if (fits(mid)) {
      low = mid;
    } else {
      high = mid - 1;
    }
  }
  return low;
}

const WRAPPER_BUDGET = 8;

/**
 * Shrink an `evaluate` result until its JSON encoding fits in `maxBytes`.
 *
 * Strings are cut, arrays keep a leading run of items, objects keep a leading
 * run of keys; an item that is oversized on its own is truncated recursively.
 * Values that already fit are returned untouched (`truncated: false`).
 */
export function truncateEvaluateValue(
  value: unknown,
  maxBytes = 32768,
): TruncatedEvaluateValue {
  if (jsonByteLength(value) <= maxBytes) {
    return { value, truncated: false };
  }
  const budget = Math.max(1, maxBytes);

  if (typeof value === "string") {
    const keep = largestFittingPrefix(value.length, (count) => jsonByteLength(value.slice(0, count)) <= budget);
    return { value: value.slice(0, keep), truncated: true };
  }

  if (Array.isArray(value)) {
    const keep = largestFittingPrefix(value.length, (count) => jsonByteLength(value.slice(0, count)) <= budget);
    if (keep > 0) {
      return { value: value.slice(0, keep), truncated: true };
    }
    return {
      value: [truncateEvaluateValue(value[0], budget - WRAPPER_BUDGET).value],
      truncated: true,
    };
  }

  if (value !== null && typeof value === "object") {
    const entries = Object.entries(value as Record<string, unknown>);
    const keep = largestFittingPrefix(entries.length, (count) =>
      jsonByteLength(Object.fromEntries(entries.slice(0, count))) <= budget,
    );
    if (keep > 0) {
      return { value: Object.fromEntries(entries.slice(0, keep)), truncated: true };
    }
    const [firstKey, firstValue] = entries[0] ?? ["value", null];
    return {
      value: { [firstKey]: truncateEvaluateValue(firstValue, budget - WRAPPER_BUDGET).value },
      truncated: true,
    };
  }

  return { value, truncated: true };
}

/**
 * Strip Electron/OpenOctopus tokens from the UA so sites (Google etc.) don't
 * reject the embedded browser as an unsupported client.
 */
export function normalizeUserAgent(ua: string): string {
  return ua
    .replace(/\s*(?:Electron|OpenOctopus)\/[^\s]*/gi, "")
    .replace(/\s{2,}/g, " ")
    .trim();
}
