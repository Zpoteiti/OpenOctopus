/**
 * Co-Browser → chat composer context formatting + hand-off event helpers.
 */

import type {
  CoBrowserContextPayloadOut,
  CoBrowserPickedElementOut,
} from "./desktop";

export const COBROWSER_CONTEXT_EVENT = "ovo:cobrowser-context";
export const COBROWSER_PENDING_CONTEXT_KEY = "ovo:cobrowser-pending-context";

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
