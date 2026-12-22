/**
 * Native CDP element picker (M4.2): drives `Overlay.setInspectMode` so the
 * page itself highlights elements under the pointer (DevTools-grade), then
 * turns the picked `backendNodeId` into a compact `CoBrowserPickedElement`.
 *
 * Pure + injectable: every CDP call goes through the supplied `sendCdp`, so
 * this module has ZERO Electron runtime dependency and is trivial to test.
 *
 * Privacy: the in-page helper NEVER reads input values — password fields are
 * skipped entirely (no value, no text), and only public attributes / visible
 * text are used for the selector and snippet.
 */

import type { CoBrowserPickedElement } from "../../shared/ipc-contract";

export type { CoBrowserPickedElement };

/** Minimal CDP transport: resolves with the result object, rejects on error. */
export type SendCdp = (
  method: string,
  params?: Record<string, unknown>,
) => Promise<Record<string, unknown>>;

/** Teal highlight matching the co-browser accent (info + a11y badge). */
export const HIGHLIGHT_CONFIG = {
  showInfo: true,
  showAccessibilityInfo: true,
  contentColor: { r: 56, g: 189, b: 248, a: 0.25 },
  borderColor: { r: 56, g: 189, b: 248, a: 0.9 },
} as const;

export const TEXT_SNIPPET_CAP = 240;

const FALLBACK_CLASS_CAP = 2;
const FALLBACK_CLASS_MAX_LENGTH = 24;

/**
 * Executed on the picked element (`this`) through `Runtime.callFunctionOn`.
 * Kept as a string so bundlers / coverage instrumentation can never alter
 * what actually runs in the page.
 */
export const ELEMENT_PICK_FUNCTION = String.raw`function () {
  var MAX = 240;
  var el = this;
  if (!el || !el.tagName) { return { selector: "", textSnippet: "" }; }
  var tag = String(el.tagName).toLowerCase();
  var isPassword =
    tag === "input" && String(el.getAttribute("type") || "").toLowerCase() === "password";
  var esc = function (value) {
    var raw = String(value);
    try {
      if (typeof CSS !== "undefined" && CSS && CSS.escape) { return CSS.escape(raw); }
    } catch (err) { /* fall through */ }
    return raw.replace(/([^\w-])/g, "\\$1");
  };
  var unique = function (selector) {
    try { return document.querySelectorAll(selector).length === 1; } catch (err) { return false; }
  };
  var partOf = function (node) {
    var name = String(node.tagName).toLowerCase();
    var classes = [];
    try { classes = Array.prototype.slice.call(node.classList || []); } catch (err) { classes = []; }
    classes = classes.filter(function (cls) { return /^[A-Za-z_][\w-]*$/.test(cls); }).slice(0, 2);
    return name + classes.map(function (cls) { return "." + cls; }).join("");
  };

  var selector = "";
  if (el.id) {
    var idSelector = "#" + esc(el.id);
    if (unique(idSelector)) { selector = idSelector; }
  }
  if (!selector) {
    selector = partOf(el);
    if (!unique(selector)) {
      var parts = [selector];
      var ancestor = el.parentElement;
      var depth = 0;
      while (ancestor && depth < 4 && ancestor.tagName && String(ancestor.tagName).toLowerCase() !== "body") {
        parts.unshift(partOf(ancestor));
        var candidate = parts.join(" > ");
        if (unique(candidate)) { selector = candidate; break; }
        ancestor = ancestor.parentElement;
        depth += 1;
      }
      if (!unique(selector) && el.parentElement) {
        var parent = el.parentElement;
        var siblings = Array.prototype.filter.call(parent.children || [], function (child) {
          return child.tagName === el.tagName;
        });
        var index = siblings.indexOf(el) + 1;
        selector = partOf(parent) + " > " + partOf(el) + ":nth-of-type(" + index + ")";
      }
    }
  }

  var snippet = "";
  if (!isPassword) {
    var source = "";
    try {
      if (typeof el.innerText === "string" && el.innerText) {
        source = el.innerText;
      } else if (el.textContent) {
        source = el.textContent;
      }
    } catch (err) { source = ""; }
    if (!source) {
      source = el.getAttribute("placeholder") || el.getAttribute("alt") || el.getAttribute("aria-label") || "";
    }
    snippet = String(source).replace(/\s+/g, " ").trim().slice(0, MAX);
  }
  return { selector: selector, textSnippet: snippet };
}`;

export interface InspectNodeParams {
  sendCdp: SendCdp;
  backendNodeId: number;
  tabId: string;
  eref: string;
  url: string;
  title: string;
}

/** Arm the DevTools-style element picker on a page. */
export async function startInspect(sendCdp: SendCdp): Promise<void> {
  await sendCdp("DOM.enable");
  await sendCdp("Overlay.enable");
  await sendCdp("Overlay.setInspectMode", {
    mode: "searchForNode",
    highlightConfig: HIGHLIGHT_CONFIG,
  });
}

/** Disarm the picker and remove any leftover highlight (best effort). */
export async function clearInspect(sendCdp: SendCdp): Promise<void> {
  await bestEffort(sendCdp, "Overlay.setInspectMode", { mode: "none", highlightConfig: {} });
  await bestEffort(sendCdp, "Overlay.hideHighlight");
}

async function bestEffort(
  sendCdp: SendCdp,
  method: string,
  params?: Record<string, unknown>,
): Promise<Record<string, unknown> | undefined> {
  try {
    return await sendCdp(method, params);
  } catch {
    return undefined;
  }
}

function quadToRect(quad: unknown): CoBrowserPickedElement["rect"] {
  if (!Array.isArray(quad) || quad.length < 8) return null;
  const [x1, y1, x2, y2, x3, y3, x4, y4] = quad.slice(0, 8).map(Number);
  if (![x1, y1, x2, y2, x3, y3, x4, y4].every(Number.isFinite)) return null;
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

/** `["id", "main", "class", "a b"]` → `{ id, classes, type }`. */
function readAttributes(attributes: unknown): { id: string; classes: string[]; type: string } {
  const out = { id: "", classes: [] as string[], type: "" };
  if (!Array.isArray(attributes)) return out;
  for (let index = 0; index + 1 < attributes.length; index += 2) {
    const key = String(attributes[index] ?? "").toLowerCase();
    const value = String(attributes[index + 1] ?? "");
    if (key === "id" && value) out.id = value;
    else if (key === "class" && value) {
      out.classes = value
        .split(/\s+/)
        .map((item) => item.trim())
        .filter((item) => item.length > 0 && item.length <= FALLBACK_CLASS_MAX_LENGTH)
        .slice(0, FALLBACK_CLASS_CAP);
    } else if (key === "type" && value) out.type = value;
  }
  return out;
}

/**
 * Turn the picked node into a `CoBrowserPickedElement`: the picker is
 * disarmed, the chosen node stays highlighted, and metadata is gathered with
 * best-effort CDP calls (any failure degrades gracefully to a fallback).
 */
export async function inspectNodeToElement(params: InspectNodeParams): Promise<CoBrowserPickedElement> {
  const { sendCdp, backendNodeId, tabId, eref, url, title } = params;
  const safeBackendNodeId = Number.isFinite(backendNodeId) ? Math.trunc(backendNodeId) : 0;

  // 1. Leave "searchForNode" mode, keep the chosen element highlighted.
  await bestEffort(sendCdp, "Overlay.setInspectMode", { mode: "none", highlightConfig: {} });
  await bestEffort(sendCdp, "Overlay.highlightNode", {
    backendNodeId: safeBackendNodeId,
    highlightConfig: HIGHLIGHT_CONFIG,
  });

  // 2. Tag name + id/class/type attributes.
  let tagName = "";
  let attributeInfo = readAttributes(undefined);
  const described = await bestEffort(sendCdp, "DOM.describeNode", { backendNodeId: safeBackendNodeId });
  const node = (described as { node?: Record<string, unknown> } | undefined)?.node;
  if (node && typeof node === "object") {
    const nodeName = typeof node.nodeName === "string" ? node.nodeName : "";
    tagName = nodeName.toLowerCase();
    attributeInfo = readAttributes(node.attributes);
  }

  // 3. Border-box rect.
  let rect: CoBrowserPickedElement["rect"] = null;
  const boxModel = await bestEffort(sendCdp, "DOM.getBoxModel", { backendNodeId: safeBackendNodeId });
  const model = (boxModel as { model?: { border?: unknown } } | undefined)?.model;
  rect = quadToRect(model?.border);

  // 4. Accessibility role + name.
  let role: string | null = null;
  let name: string | null = null;
  await bestEffort(sendCdp, "Accessibility.enable");
  const ax = await bestEffort(sendCdp, "Accessibility.getPartialAXTree", {
    backendNodeId: safeBackendNodeId,
    fetchRelatives: false,
  });
  const axNodes = (ax as { nodes?: unknown } | undefined)?.nodes;
  if (Array.isArray(axNodes) && axNodes[0] && typeof axNodes[0] === "object") {
    const first = axNodes[0] as { role?: { value?: unknown }; name?: { value?: unknown } };
    if (typeof first.role?.value === "string") role = first.role.value;
    if (typeof first.name?.value === "string") name = first.name.value;
  }

  // 5. In-page selector + text snippet (password values are never read).
  let selector = "";
  let textSnippet = "";
  const resolved = await bestEffort(sendCdp, "DOM.resolveNode", { backendNodeId: safeBackendNodeId });
  const objectId = (resolved as { result?: { objectId?: unknown } } | undefined)?.result?.objectId;
  if (typeof objectId === "string" && objectId) {
    const called = await bestEffort(sendCdp, "Runtime.callFunctionOn", {
      objectId,
      functionDeclaration: ELEMENT_PICK_FUNCTION,
      returnByValue: true,
    });
    const value = (called as { result?: { value?: unknown } } | undefined)?.result?.value;
    if (value && typeof value === "object") {
      const record = value as { selector?: unknown; textSnippet?: unknown };
      if (typeof record.selector === "string") selector = record.selector;
      if (typeof record.textSnippet === "string") textSnippet = record.textSnippet;
    }
  }

  if (!selector) {
    const idPart = attributeInfo.id ? `#${attributeInfo.id}` : "";
    const classPart = attributeInfo.classes.map((item) => `.${item}`).join("");
    selector =
      tagName || idPart || classPart
        ? `${tagName}${idPart}${classPart}`
        : `node#${safeBackendNodeId}`;
  }

  const finalTagName = tagName || "node";
  const snippet = textSnippet.replace(/\s+/g, " ").trim().slice(0, TEXT_SNIPPET_CAP);
  const label = [role, name].filter(Boolean).join(" · ") || finalTagName;

  return {
    tabId,
    eref,
    backendNodeId: safeBackendNodeId,
    selector,
    tagName: finalTagName,
    label,
    role,
    name,
    textSnippet: snippet || null,
    url,
    title,
    rect,
  };
}
