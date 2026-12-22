/**
 * Presence overlay + page-context extraction expressions (PURE — strings
 * injected via CDP / executeJavaScript; unit-testable without Electron).
 *
 * The overlay lives in an isolated fixed container with `pointer-events:
 * none` and max z-index, so it never intercepts human clicks. All embedded
 * strings go through `safeJsString` (JSON.stringify + HTML-significant
 * escaping) — zero injection risk.
 */

export const OVERLAY_ROOT_ID = "__ovo_agent_overlay_root__";

const OVERLAY_TIMER_KEY = "__ovo_agent_overlay_timer__";

/** JSON-encode a string safely for embedding in an evaluated JS expression. */
function safeJsString(value: string): string {
  return JSON.stringify(value).replace(/[<>&\u2028\u2029]/g, (char) => {
    return `\\u${char.charCodeAt(0).toString(16).padStart(4, "0")}`;
  });
}

export interface OverlayShowParams {
  label: string;
  box?: { x: number; y: number; width: number; height: number } | null;
  point?: { x: number; y: number } | null;
  autoHideMs?: number;
}

function finiteNumber(value: unknown, fallback: number): number {
  return typeof value === "number" && Number.isFinite(value) ? value : fallback;
}

export function buildShowOverlayExpression(params: OverlayShowParams): string {
  const label = `OvO · ${params.label ?? ""}`;
  const box = params.box ?? null;
  const point = params.point ?? null;
  const autoHideMs = Math.max(0, finiteNumber(params.autoHideMs, 1800));

  const boxLiteral = box
    ? `{ x: ${finiteNumber(box.x, 0)}, y: ${finiteNumber(box.y, 0)}, width: ${Math.max(0, finiteNumber(box.width, 0))}, height: ${Math.max(0, finiteNumber(box.height, 0))} }`
    : "null";
  const pointLiteral = point
    ? `{ x: ${finiteNumber(point.x, 0)}, y: ${finiteNumber(point.y, 0)} }`
    : "null";

  return `(() => {
  const ROOT_ID = ${safeJsString(OVERLAY_ROOT_ID)};
  const TIMER_KEY = ${safeJsString(OVERLAY_TIMER_KEY)};
  const LABEL = ${safeJsString(label)};
  const BOX = ${boxLiteral};
  const POINT = ${pointLiteral};
  const AUTO_HIDE_MS = ${autoHideMs};

  const previousTimer = window[TIMER_KEY];
  if (previousTimer) {
    clearTimeout(previousTimer);
    window[TIMER_KEY] = null;
  }
  const previous = document.getElementById(ROOT_ID);
  if (previous) previous.remove();

  const root = document.createElement("div");
  root.id = ROOT_ID;
  root.style.position = "fixed";
  root.style.inset = "0";
  root.style.zIndex = "2147483647";
  root.style.pointerEvents = "none";
  root.style.overflow = "hidden";
  root.style.fontFamily = "-apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif";
  // Keep the presence overlay out of the accessibility tree so snapshots and
  // screen readers only see real page content.
  root.setAttribute("aria-hidden", "true");
  root.setAttribute("data-ovo-overlay", "true");

  // Abyssal Slate floating step pill at top-center.
  const pill = document.createElement("div");
  pill.style.position = "fixed";
  pill.style.top = "14px";
  pill.style.left = "50%";
  pill.style.transform = "translateX(-50%)";
  pill.style.display = "flex";
  pill.style.alignItems = "center";
  pill.style.gap = "8px";
  pill.style.padding = "7px 14px";
  pill.style.borderRadius = "999px";
  pill.style.backgroundColor = "#0e1113";
  pill.style.color = "#f8fafc";
  pill.style.border = "1px solid #14b8a6";
  pill.style.boxShadow = "0 8px 24px rgba(0, 0, 0, 0.35)";
  pill.style.fontSize = "12px";
  pill.style.fontWeight = "600";
  pill.style.letterSpacing = "0.01em";
  pill.style.whiteSpace = "nowrap";
  pill.style.maxWidth = "80vw";
  pill.style.overflow = "hidden";
  pill.style.textOverflow = "ellipsis";

  const dot = document.createElement("span");
  dot.style.width = "8px";
  dot.style.height = "8px";
  dot.style.borderRadius = "50%";
  dot.style.backgroundColor = "#14b8a6";
  dot.style.flex = "0 0 auto";
  pill.appendChild(dot);

  const text = document.createElement("span");
  text.textContent = LABEL;
  pill.appendChild(text);
  root.appendChild(pill);

  if (BOX) {
    const rect = document.createElement("div");
    rect.style.position = "fixed";
    rect.style.left = BOX.x + "px";
    rect.style.top = BOX.y + "px";
    rect.style.width = BOX.width + "px";
    rect.style.height = BOX.height + "px";
    rect.style.boxSizing = "border-box";
    rect.style.border = "2px solid #14b8a6";
    rect.style.borderRadius = "6px";
    rect.style.backgroundColor = "rgba(20, 184, 166, 0.12)";
    rect.style.boxShadow = "0 0 0 3px rgba(20, 184, 166, 0.18)";
    root.appendChild(rect);
  }

  const cursorPoint = POINT || (BOX ? { x: BOX.x + BOX.width / 2, y: BOX.y + BOX.height / 2 } : null);
  if (cursorPoint) {
    const ring = document.createElement("div");
    ring.style.position = "fixed";
    ring.style.left = (cursorPoint.x - 11) + "px";
    ring.style.top = (cursorPoint.y - 11) + "px";
    ring.style.width = "22px";
    ring.style.height = "22px";
    ring.style.borderRadius = "50%";
    ring.style.border = "2px solid #14b8a6";
    ring.style.backgroundColor = "rgba(20, 184, 166, 0.15)";
    ring.style.boxSizing = "border-box";

    const inner = document.createElement("span");
    inner.style.position = "absolute";
    inner.style.left = "50%";
    inner.style.top = "50%";
    inner.style.width = "6px";
    inner.style.height = "6px";
    inner.style.marginLeft = "-3px";
    inner.style.marginTop = "-3px";
    inner.style.borderRadius = "50%";
    inner.style.backgroundColor = "#14b8a6";
    ring.appendChild(inner);
    root.appendChild(ring);
  }

  (document.body || document.documentElement).appendChild(root);

  if (AUTO_HIDE_MS > 0) {
    window[TIMER_KEY] = setTimeout(() => {
      root.style.transition = "opacity 200ms ease";
      root.style.opacity = "0";
      window[TIMER_KEY] = setTimeout(() => {
        if (root.parentNode) root.remove();
        window[TIMER_KEY] = null;
      }, 200);
    }, AUTO_HIDE_MS);
  }
})()`;
}

export function buildClearOverlayExpression(): string {
  return `(() => {
  const ROOT_ID = ${safeJsString(OVERLAY_ROOT_ID)};
  const TIMER_KEY = ${safeJsString(OVERLAY_TIMER_KEY)};
  const timer = window[TIMER_KEY];
  if (timer) {
    clearTimeout(timer);
    window[TIMER_KEY] = null;
  }
  const root = document.getElementById(ROOT_ID);
  if (root) root.remove();
})()`;
}

export function buildExtractPageContextExpression(): string {
  return `(() => {
  const MAX_SELECTION = 1000;
  const MAX_EXCERPT = 2000;
  let selection = "";
  try {
    const sel = window.getSelection ? window.getSelection() : null;
    selection = String(sel || "").slice(0, MAX_SELECTION);
  } catch (error) {
    selection = "";
  }
  let excerpt = "";
  try {
    const bodyText = document.body && typeof document.body.innerText === "string"
      ? document.body.innerText
      : "";
    excerpt = bodyText.trim().slice(0, MAX_EXCERPT);
  } catch (error) {
    excerpt = "";
  }
  let hasPasswordField = false;
  try {
    hasPasswordField = Boolean(document.querySelector('input[type="password"]'));
  } catch (error) {
    hasPasswordField = false;
  }
  return {
    url: String(location.href || ""),
    title: String(document.title || ""),
    selection: selection,
    excerpt: excerpt,
    hasPasswordField: hasPasswordField,
  };
})()`;
}
