/** Native CDP element picker: inspect-mode wiring + node → element shaping. */

import { describe, expect, it, vi } from "vitest";

import {
  ELEMENT_PICK_FUNCTION,
  HIGHLIGHT_CONFIG,
  clearInspect,
  inspectNodeToElement,
  startInspect,
  type SendCdp,
} from "../src/main/cobrowser/inspector";

interface Call {
  method: string;
  params: Record<string, unknown> | undefined;
}

/** CDP stub: records every call and answers from a per-method result table. */
function makeCdp(results: Record<string, unknown> = {}, options: { fail?: string[] } = {}) {
  const calls: Call[] = [];
  const sendCdp: SendCdp = vi.fn(async (method, params) => {
    calls.push({ method, params });
    if (options.fail?.includes(method)) throw new Error(`${method} failed`);
    const result = results[method];
    if (result instanceof Error) throw result;
    return (result ?? {}) as Record<string, unknown>;
  });
  return { sendCdp, calls, methods: () => calls.map((call) => call.method) };
}

function describedNode(attributes: string[], nodeName = "BUTTON") {
  return { node: { nodeName, attributes } };
}

const AX_BUTTON = {
  nodes: [{ role: { type: "role", value: "button" }, name: { type: "computedString", value: "Sign in" } }],
};

const BOX = {
  model: {
    border: [100, 200, 340, 200, 340, 248, 100, 248],
    content: [0, 0, 0, 0, 0, 0, 0, 0],
  },
};

/** Run the in-page helper against a minimal fake DOM element (no jsdom). */
function pickInPage(element: Record<string, unknown>, queryCount = 1) {
  const document = { querySelectors: 0, querySelectorAll: vi.fn(() => new Array(queryCount)) };
  const fn = new Function("document", `return (${ELEMENT_PICK_FUNCTION});`)(document) as (
    this: unknown,
  ) => { selector: string; textSnippet: string };
  return fn.call(element);
}

describe("startInspect / clearInspect", () => {
  it("arms the DevTools-style picker: DOM.enable → Overlay.enable → searchForNode", async () => {
    const cdp = makeCdp();
    await startInspect(cdp.sendCdp);
    expect(cdp.methods()).toEqual(["DOM.enable", "Overlay.enable", "Overlay.setInspectMode"]);
    expect(cdp.calls[2]?.params).toEqual({
      mode: "searchForNode",
      highlightConfig: HIGHLIGHT_CONFIG,
    });
    expect(HIGHLIGHT_CONFIG).toEqual({
      showInfo: true,
      showAccessibilityInfo: true,
      contentColor: { r: 56, g: 189, b: 248, a: 0.25 },
      borderColor: { r: 56, g: 189, b: 248, a: 0.9 },
    });
  });

  it("propagates a CDP failure so the caller can reset its state", async () => {
    const cdp = makeCdp({}, { fail: ["Overlay.enable"] });
    await expect(startInspect(cdp.sendCdp)).rejects.toThrow("Overlay.enable failed");
    expect(cdp.methods()).toEqual(["DOM.enable", "Overlay.enable"]);
  });

  it("clearInspect disarms the picker and hides the highlight, swallowing CDP errors", async () => {
    const cdp = makeCdp({}, { fail: ["Overlay.setInspectMode"] });
    await expect(clearInspect(cdp.sendCdp)).resolves.toBeUndefined();
    expect(cdp.methods()).toEqual(["Overlay.setInspectMode", "Overlay.hideHighlight"]);
    expect(cdp.calls[0]?.params).toEqual({ mode: "none", highlightConfig: {} });
    expect(cdp.calls[1]?.params).toBeUndefined();

    const failing = makeCdp({}, { fail: ["Overlay.hideHighlight"] });
    await expect(clearInspect(failing.sendCdp)).resolves.toBeUndefined();
  });
});

describe("inspectNodeToElement", () => {
  it("turns inspect mode off, keeps the node highlighted, and gathers metadata", async () => {
    const cdp = makeCdp({
      "DOM.describeNode": describedNode(["id", "signin", "class", "btn primary", "type", "submit"]),
      "DOM.getBoxModel": BOX,
      "Accessibility.getPartialAXTree": AX_BUTTON,
      "DOM.resolveNode": { result: { objectId: "obj-1" } },
      "Runtime.callFunctionOn": {
        result: { value: { selector: "#signin", textSnippet: "Sign in to your account" } },
      },
    });

    const element = await inspectNodeToElement({
      sendCdp: cdp.sendCdp,
      backendNodeId: 4242,
      tabId: "tab-1",
      eref: "@e1",
      url: "https://example.com/login",
      title: "Example",
    });

    expect(cdp.methods()).toEqual([
      "Overlay.setInspectMode",
      "Overlay.highlightNode",
      "DOM.describeNode",
      "DOM.getBoxModel",
      "Accessibility.enable",
      "Accessibility.getPartialAXTree",
      "DOM.resolveNode",
      "Runtime.callFunctionOn",
    ]);
    // Picker off …
    expect(cdp.calls[0]).toEqual({
      method: "Overlay.setInspectMode",
      params: { mode: "none", highlightConfig: {} },
    });
    // … but the chosen node stays highlighted.
    expect(cdp.calls[1]).toEqual({
      method: "Overlay.highlightNode",
      params: { backendNodeId: 4242, highlightConfig: HIGHLIGHT_CONFIG },
    });
    expect(cdp.calls[5]?.params).toEqual({ backendNodeId: 4242, fetchRelatives: false });
    expect(cdp.calls[7]?.params).toMatchObject({ objectId: "obj-1", returnByValue: true });

    expect(element).toEqual({
      tabId: "tab-1",
      eref: "@e1",
      backendNodeId: 4242,
      selector: "#signin",
      tagName: "button",
      label: "button · Sign in",
      role: "button",
      name: "Sign in",
      textSnippet: "Sign in to your account",
      url: "https://example.com/login",
      title: "Example",
      rect: { x: 100, y: 200, width: 240, height: 48 },
    });
  });

  it("extracts the border-box rect from the box model quad", async () => {
    const cdp = makeCdp({ "DOM.getBoxModel": BOX });
    const element = await inspectNodeToElement({
      sendCdp: cdp.sendCdp,
      backendNodeId: 7,
      tabId: "tab-1",
      eref: "@e1",
      url: "https://example.com",
      title: "Example",
    });
    expect(element.rect).toEqual({ x: 100, y: 200, width: 240, height: 48 });
  });

  it("falls back to tag#id.cls1.cls2 from describeNode attributes when the page helper fails", async () => {
    const cdp = makeCdp({
      "DOM.describeNode": describedNode(
        ["id", "search", "class", "box with-a-really-long-generated-class-name another"],
        "DIV",
      ),
      "DOM.resolveNode": new Error("node is detached"),
    });
    const element = await inspectNodeToElement({
      sendCdp: cdp.sendCdp,
      backendNodeId: 9,
      tabId: "tab-2",
      eref: "@e2",
      url: "https://example.com",
      title: "Example",
    });
    // Long (generated) classes are skipped; at most two are kept.
    expect(element.selector).toBe("div#search.box.another");
    expect(element.tagName).toBe("div");
    expect(element.role).toBeNull();
    expect(element.name).toBeNull();
    expect(element.textSnippet).toBeNull();
    expect(element.rect).toBeNull();
    expect(element.label).toBe("div");
  });

  it("falls back to node#<backendNodeId> when nothing is known about the node", async () => {
    const cdp = makeCdp({}, { fail: ["DOM.describeNode"] });
    const element = await inspectNodeToElement({
      sendCdp: cdp.sendCdp,
      backendNodeId: 12,
      tabId: "tab-1",
      eref: "@e3",
      url: "https://example.com",
      title: "Example",
    });
    expect(element.selector).toBe("node#12");
    expect(element.tagName).toBe("node");
  });

  it("never throws when every metadata call fails", async () => {
    const failing = [
      "Overlay.setInspectMode",
      "Overlay.highlightNode",
      "DOM.describeNode",
      "DOM.getBoxModel",
      "Accessibility.enable",
      "Accessibility.getPartialAXTree",
      "DOM.resolveNode",
    ];
    const cdp = makeCdp({}, { fail: failing });
    await expect(
      inspectNodeToElement({
        sendCdp: cdp.sendCdp,
        backendNodeId: 1,
        tabId: "tab-1",
        eref: "@e1",
        url: "https://example.com",
        title: "Example",
      }),
    ).resolves.toMatchObject({ backendNodeId: 1, selector: "node#1" });
  });
});

describe("in-page element helper", () => {
  it("redacts password inputs: no selector-independent value is read, snippet stays empty", () => {
    const result = pickInPage({
      tagName: "INPUT",
      id: "password",
      getAttribute: (name: string) =>
        name === "type" ? "password" : name === "value" ? "hunter2" : null,
      classList: ["field"],
      value: "hunter2",
      textContent: "hunter2",
    });
    expect(result.textSnippet).toBe("");
    expect(result.selector).toBe("#password");
    expect(JSON.stringify(result)).not.toContain("hunter2");
  });

  it("the helper source never touches input values", () => {
    expect(ELEMENT_PICK_FUNCTION).toContain('=== "password"');
    expect(ELEMENT_PICK_FUNCTION).not.toMatch(/\.value\b/);
    expect(ELEMENT_PICK_FUNCTION).not.toContain("innerHTML");
  });

  it("builds a unique selector and a whitespace-collapsed snippet capped at 240 chars", () => {
    const result = pickInPage({
      tagName: "A",
      getAttribute: () => null,
      classList: ["cta", "large", "ignored-third"],
      innerText: `  Sign   in\n\nnow  ${"x".repeat(400)}`,
    });
    expect(result.selector).toBe("a.cta.large");
    expect(result.textSnippet.startsWith("Sign in now x")).toBe(true);
    expect(result.textSnippet).toHaveLength(240);
  });

  it("walks up ancestors / falls back to :nth-of-type when the element is not unique", () => {
    const fakeEl = (tagName: string, classes: string[], parentElement?: unknown): Record<string, unknown> => ({
      tagName,
      classList: classes,
      parentElement,
      children: [] as unknown[],
      getAttribute: () => null,
      innerText: "",
    });
    const parent = fakeEl("UL", ["menu"]);
    const sibling = fakeEl("LI", [], parent);
    const target = fakeEl("LI", [], parent);
    parent.children = [sibling, sibling, target];

    // Nothing unique until the ancestor path is included.
    const byPath = new Function("document", `return (${ELEMENT_PICK_FUNCTION});`)({
      querySelectorAll: (selector: string) => (selector.includes(">") ? [1] : [1, 2]),
    });
    expect(byPath.call(target).selector).toBe("ul.menu > li");

    // Still ambiguous → positional fallback.
    const neverUnique = new Function("document", `return (${ELEMENT_PICK_FUNCTION});`)({
      querySelectorAll: vi.fn(() => new Array(3)),
    });
    expect(neverUnique.call(target).selector).toBe("ul.menu > li:nth-of-type(3)");
  });

  it("uses placeholder / alt / aria-label when there is no text", () => {
    expect(
      pickInPage({ tagName: "INPUT", getAttribute: (name: string) => (name === "placeholder" ? "Search…" : null) })
        .textSnippet,
    ).toBe("Search…");
    expect(
      pickInPage({ tagName: "IMG", getAttribute: (name: string) => (name === "alt" ? "Logo" : null) })
        .textSnippet,
    ).toBe("Logo");
  });

  it("returns empty fields for a missing element", () => {
    expect(pickInPage({})).toEqual({ selector: "", textSnippet: "" });
  });
});
