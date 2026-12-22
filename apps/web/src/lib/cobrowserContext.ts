/**
 * Co-Browser → chat composer context formatting + hand-off event helpers.
 */

import type { CoBrowserContextPayloadOut } from "./desktop";

export const COBROWSER_CONTEXT_EVENT = "ovo:cobrowser-context";
export const COBROWSER_PENDING_CONTEXT_KEY = "ovo:cobrowser-pending-context";

/** Format page/selection context as Markdown for the chat composer. */
export function formatCoBrowserContext(ctx: CoBrowserContextPayloadOut): string {
  const title = ctx.title || ctx.url || "Untitled";
  const url = ctx.url || "";
  if (ctx.kind === "selection") {
    return `> ${ctx.text}\n\n[Co-Browser: ${title}](${url})\n`;
  }
  const header = `[Co-Browser: ${title}](${url})\n`;
  return ctx.text ? `${header}> ${ctx.text}\n\n` : header;
}

/** Append context to an existing draft cleanly. */
export function appendCoBrowserContext(draft: string, formatted: string): string {
  if (!draft.trim()) return formatted;
  const separator = draft.endsWith("\n\n") || formatted.startsWith("\n") ? "" : "\n\n";
  return `${draft}${separator}${formatted}`;
}
