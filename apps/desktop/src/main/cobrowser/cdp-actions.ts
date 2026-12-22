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

/** The full action vocabulary of the v4 `browser.action` op. */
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

    case "screenshot":
      return {
        commands: [{ method: "Page.captureScreenshot", params: { format: "png" } }],
        managerLevel: false,
      };

    case "tabs.list":
    case "tabs.open":
    case "tabs.close":
    case "wait":
    default:
      // tabs.* and wait are managed by the CobrowserManager (multiple
      // WebContentsViews + timers), not by raw CDP commands.
      return { commands: [], managerLevel: true };
  }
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
 * Strip Electron/OpenOctopus tokens from the UA so sites (Google etc.) don't
 * reject the embedded browser as an unsupported client.
 */
export function normalizeUserAgent(ua: string): string {
  return ua
    .replace(/\s*(?:Electron|OpenOctopus)\/[^\s]*/gi, "")
    .replace(/\s{2,}/g, " ")
    .trim();
}
