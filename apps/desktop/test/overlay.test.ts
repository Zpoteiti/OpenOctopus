/** Presence overlay + page-context extraction expressions (pure strings). */

import { describe, expect, it } from "vitest";

import {
  OVERLAY_ROOT_ID,
  buildClearOverlayExpression,
  buildExtractPageContextExpression,
  buildShowOverlayExpression,
} from "../src/main/cobrowser/overlay";

describe("presence overlay expressions", () => {
  it("builds an Abyssal Slate pill + teal box/point marker with default fade", () => {
    const expr = buildShowOverlayExpression({
      label: "正在点击「Sign in」",
      box: { x: 10, y: 20, width: 100, height: 40 },
      point: { x: 60, y: 40 },
    });
    expect(expr).toContain(OVERLAY_ROOT_ID);
    expect(expr).toContain("pointerEvents = \"none\"");
    expect(expr).toContain("zIndex = \"2147483647\"");
    expect(expr).toContain("#0e1113");
    expect(expr).toContain("#14b8a6");
    expect(expr).toContain("OvO · ");
    expect(expr).toContain("正在点击「Sign in」");
    expect(expr).toContain("AUTO_HIDE_MS = 1800");
    expect(expr).toContain("x: 10");
    expect(expr).toContain("width: 100");
    expect(expr).toContain("x: 60");
    expect(expr).toContain("textContent = LABEL");
  });

  it("honours a custom autoHideMs and null box/point", () => {
    const expr = buildShowOverlayExpression({ label: "正在输入", autoHideMs: 600 });
    expect(expr).toContain("AUTO_HIDE_MS = 600");
    expect(expr).toContain("const BOX = null");
    expect(expr).toContain("const POINT = null");
  });

  it("safely JSON-escapes quotes and HTML in labels (zero injection)", () => {
    const hostile = `"><img src=x onerror="alert('x')"></script>`;
    const expr = buildShowOverlayExpression({ label: hostile });
    expect(expr).not.toContain("<img");
    expect(expr).not.toContain("</script>");
    expect(expr).not.toContain('onerror="alert');
    expect(expr).toContain("\\u003cimg");
    expect(expr).toContain("\\u003e");
    expect(expr).toContain("textContent = LABEL");
  });

  it("clears the overlay root and cancels the fade timer", () => {
    const expr = buildClearOverlayExpression();
    expect(expr).toContain(OVERLAY_ROOT_ID);
    expect(expr).toContain("clearTimeout");
    expect(expr).toContain("document.getElementById(ROOT_ID)");
    expect(expr).toContain(".remove()");
  });
});

describe("page context extraction expression", () => {
  it("caps selection/excerpt and detects password fields without reading values", () => {
    const expr = buildExtractPageContextExpression();
    expect(expr).toContain("MAX_SELECTION = 1000");
    expect(expr).toContain("MAX_EXCERPT = 2000");
    expect(expr).toContain("document.body");
    expect(expr).toContain("innerText");
    expect(expr).toContain("getSelection");
    expect(expr).toContain("location.href");
    expect(expr).toContain("document.title");
    expect(expr).toContain('input[type="password"]');
    expect(expr).toContain("hasPasswordField");
    expect(expr).not.toMatch(/querySelector\([^)]*password[^)]*\)\s*\.\s*value/);
    expect(expr).not.toContain(".value");
  });
});
