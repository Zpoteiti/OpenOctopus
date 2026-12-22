/**
 * Co-Browser → chat composer context formatting + hand-off event helpers.
 */

import type { BrowserContextPayload, BrowserContextTab } from "./types";
import type {
  CoBrowserContextPayloadOut,
  CoBrowserPickedElementOut,
  CoBrowserStateOut,
} from "./desktop";

export const COBROWSER_CONTEXT_EVENT = "ovo:cobrowser-context";
export const COBROWSER_PENDING_CONTEXT_KEY = "ovo:cobrowser-pending-context";

/**
 * Build the sanitized active-tab context sent with a chat message. Only
 * whitelisted fields cross the boundary (no loading/navigation internals).
 */
export function buildBrowserContext(
  state: CoBrowserStateOut | null | undefined,
): BrowserContextPayload | null {
  if (!state?.visible || !Array.isArray(state.tabs) || state.tabs.length === 0) return null;
  const tabs: BrowserContextTab[] = [];
  for (const tab of state.tabs) {
    if (!tab || typeof tab !== "object") continue;
    if (typeof tab.id !== "string" || typeof tab.url !== "string") continue;
    tabs.push({
      id: tab.id,
      title: typeof tab.title === "string" ? tab.title : "",
      url: tab.url,
      active: Boolean(tab.active),
    });
  }
  if (tabs.length === 0) return null;
  const active = tabs.find((tab) => tab.active) ?? tabs[0];
  return {
    active_tab: { id: active.id, title: active.title, url: active.url },
    tabs,
  };
}

/** Intercept normal left-clicks on http(s) markdown links in the desktop shell. */
export function handleDesktopMarkdownLinkClick(event: {
  button: number;
  metaKey: boolean;
  ctrlKey: boolean;
  shiftKey: boolean;
  altKey: boolean;
  target: EventTarget | null;
  preventDefault: () => void;
}): boolean {
  if (typeof window === "undefined") return false;
  const api = window.ovoDesktop;
  if (!api) return false;
  if (event.button !== 0) return false;
  const target = event.target as Element | null;
  const anchor =
    target && typeof target.closest === "function"
      ? target.closest("a[href]")
      : null;
  if (!anchor) return false;
  const href = anchor.getAttribute("href") ?? "";
  if (!/^https?:\/\//i.test(href)) return false;
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
    // Keep modifier-clicks on the system-browser path (Electron window-open
    // handler routes window.open to shell.openExternal).
    event.preventDefault();
    try {
      if (typeof window.open === "function") {
        window.open(href, "_blank", "noopener,noreferrer");
      }
    } catch {
      // Non-fatal: the shell still owns navigation policy.
    }
    return true;
  }
  event.preventDefault();
  try {
    if (typeof api.cobrowserTabOpen === "function") {
      void Promise.resolve(api.cobrowserTabOpen(href)).catch(() => undefined);
    }
    if (typeof api.cobrowserSetVisible === "function") {
      void Promise.resolve(api.cobrowserSetVisible(true)).catch(() => undefined);
    }
  } catch {
    // Non-fatal: never break chat rendering on a desktop IPC failure.
  }
  return true;
}

/** A context that describes a user-picked element (with or without a comment). */
export function isCoBrowserElementContext(ctx: CoBrowserContextPayloadOut): boolean {
  return ctx.kind === "element" || (Boolean(ctx.eref) && Boolean(ctx.selector));
}

/**
 * Build the chat payload for a picked element. The kind stays `"selection"`
 * (plus `eref`/`selector`) so the existing composer hand-off — which only
 * accepts page/selection payloads — accepts it; `formatCoBrowserContext`
 * recognises the element fields and renders the element layout.
 */
export function buildCoBrowserElementContext(
  picked: CoBrowserPickedElementOut,
  comment: string,
): CoBrowserContextPayloadOut {
  const snippet = (picked.textSnippet ?? "").trim();
  return {
    kind: "selection",
    url: picked.url,
    title: picked.title,
    text: snippet,
    eref: picked.eref,
    selector: picked.selector,
    comment: comment.trim(),
    textSnippet: snippet,
  };
}

/** Keep inline markdown intact when a title/selector contains brackets. */
function inline(value: string): string {
  return value.replace(/[[\]]/g, "").trim();
}

/** Format page/selection/element context as Markdown for the chat composer. */
export function formatCoBrowserContext(ctx: CoBrowserContextPayloadOut): string {
  const title = ctx.title || ctx.url || "Untitled";
  const url = ctx.url || "";
  if (isCoBrowserElementContext(ctx)) {
    return formatElementContext(ctx, title, url);
  }
  if (ctx.kind === "selection") {
    return `> ${ctx.text}\n\n[Co-Browser: ${title}](${url})\n`;
  }
  const header = `[Co-Browser: ${title}](${url})\n`;
  return ctx.text ? `${header}> ${ctx.text}\n\n` : header;
}

function formatElementContext(
  ctx: CoBrowserContextPayloadOut,
  title: string,
  url: string,
): string {
  const ref = ctx.eref ? ` ${ctx.eref}` : "";
  const selector = inline((ctx.selector || "").replace(/`/g, "'")) || "(unknown)";
  const snippet = (ctx.textSnippet ?? ctx.text ?? "").trim();
  const comment = (ctx.comment ?? "").trim();
  const lines = [`[Co-Browser Element${ref}: \`${selector}\` on ${inline(title)}](${url})`];
  if (snippet) lines.push(`> ${snippet}`);
  if (comment) lines.push(`Comment: ${comment}`);
  return `${lines.join("\n")}\n`;
}

/**
 * Hand a context payload to the chat composer: stash it (the composer reads
 * the pending key on mount) and broadcast the in-page event for a ChatView
 * that is already mounted. Shared by Layout (IPC path) and the dock's
 * element comment bar.
 */
export function handOffCoBrowserContext(payload: CoBrowserContextPayloadOut): void {
  try {
    sessionStorage.setItem(COBROWSER_PENDING_CONTEXT_KEY, JSON.stringify(payload));
  } catch {
    // Non-fatal: the in-page event still delivers the context.
  }
  window.dispatchEvent(new CustomEvent(COBROWSER_CONTEXT_EVENT, { detail: payload }));
}

/** Append context to an existing draft cleanly. */
export function appendCoBrowserContext(draft: string, formatted: string): string {
  if (!draft.trim()) return formatted;
  const separator = draft.endsWith("\n\n") || formatted.startsWith("\n") ? "" : "\n\n";
  return `${draft}${separator}${formatted}`;
}
