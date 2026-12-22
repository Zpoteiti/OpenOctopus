/** CDP action mapping: every co-browser action maps to the right CDP plan. */

import { describe, expect, it } from "vitest";

import {
  COBROWSER_ACTIONS,
  buildSelectorValidityExpression,
  buildWaitConditionExpression,
  condenseAxTree,
  isCobrowserAction,
  normalizeUserAgent,
  parseRefFromPayload,
  planAction,
  truncateEvaluateValue,
  wrapEvaluateExpression,
} from "../src/main/cobrowser/cdp-actions";

describe("CDP action planning", () => {
  it("recognizes the full co-browser vocabulary (classic + evaluate)", () => {
    expect([...COBROWSER_ACTIONS].sort()).toEqual(
      [
        "click",
        "evaluate",
        "navigate",
        "open",
        "press",
        "scroll",
        "screenshot",
        "snapshot",
        "tabs.close",
        "tabs.list",
        "tabs.open",
        "type",
        "wait",
      ].sort(),
    );
    for (const action of COBROWSER_ACTIONS) {
      expect(isCobrowserAction(action)).toBe(true);
    }
    expect(isCobrowserAction("teleport")).toBe(false);
  });

  it("plans navigate/open as Page.navigate", () => {
    for (const action of ["open", "navigate"]) {
      const plan = planAction(action, { url: "https://ovo.example" });
      expect(plan.managerLevel).toBe(false);
      expect(plan.commands).toHaveLength(1);
      expect(plan.commands[0]?.method).toBe("Page.navigate");
      expect(plan.commands[0]?.params).toEqual({ url: "https://ovo.example" });
    }
  });

  it("plans snapshot as Accessibility enable + full AX tree", () => {
    const plan = planAction("snapshot", {});
    expect(plan.commands.map((command) => command.method)).toEqual([
      "Accessibility.enable",
      "Accessibility.getFullAXTree",
    ]);
  });

  it("plans click as synthesized mouse press+release (never grabs the real mouse)", () => {
    const plan = planAction("click", { x: 120, y: 240 });
    expect(plan.commands).toHaveLength(2);
    expect(plan.commands[0]?.method).toBe("Input.dispatchMouseEvent");
    expect(plan.commands[0]?.params).toMatchObject({ type: "mousePressed", x: 120, y: 240, button: "left" });
    expect(plan.commands[1]?.params).toMatchObject({ type: "mouseReleased", x: 120, y: 240 });
  });

  it("plans type as Input.insertText and press as key events", () => {
    const typePlan = planAction("type", { text: "hello" });
    expect(typePlan.commands[0]?.method).toBe("Input.insertText");
    expect(typePlan.commands[0]?.params).toEqual({ text: "hello" });

    const pressPlan = planAction("press", { key: "Enter" });
    expect(pressPlan.commands.map((command) => command.method)).toEqual([
      "Input.dispatchKeyEvent",
      "Input.dispatchKeyEvent",
    ]);
    expect(pressPlan.commands[0]?.params).toMatchObject({ type: "keyDown", key: "Enter" });

    const charPress = planAction("press", { key: "a" });
    expect(charPress.commands[0]?.method).toBe("Input.dispatchKeyEvent");
    expect(charPress.commands[1]?.method).toBe("Input.insertText");
  });

  it("plans scroll as a mouseWheel event", () => {
    const plan = planAction("scroll", { deltaX: 0, deltaY: 300 });
    expect(plan.commands[0]?.method).toBe("Input.dispatchMouseEvent");
    expect(plan.commands[0]?.params).toMatchObject({ type: "mouseWheel", deltaY: 300 });
  });

  it("plans screenshot as a bounded-size JPEG (quality 75 by default, caller may lower it)", () => {
    const plan = planAction("screenshot", {});
    expect(plan.commands[0]?.method).toBe("Page.captureScreenshot");
    expect(plan.commands[0]?.params).toEqual({ format: "jpeg", quality: 75 });
    expect(plan.managerLevel).toBe(false);

    const recapture = planAction("screenshot", { quality: 45 });
    expect(recapture.commands[0]?.params).toEqual({ format: "jpeg", quality: 45 });
    // Out-of-range quality is clamped rather than sent to CDP verbatim.
    expect(planAction("screenshot", { quality: 500 }).commands[0]?.params).toEqual({
      format: "jpeg",
      quality: 100,
    });
  });

  it("treats evaluate as manager-level (Runtime.evaluate is driven by the manager)", () => {
    const plan = planAction("evaluate", { script: "document.title" });
    expect(plan.managerLevel).toBe(true);
    expect(plan.commands).toHaveLength(0);
  });

  it("manager-level actions carry no raw CDP commands", () => {
    for (const action of ["tabs.list", "tabs.open", "tabs.close", "wait"]) {
      const plan = planAction(action, {});
      expect(plan.managerLevel).toBe(true);
      expect(plan.commands).toHaveLength(0);
    }
  });
});

describe("condenseAxTree", () => {
  it("emits stable refs with role/name/value/backendDOMNodeId/bounds and filters noise", () => {
    const tree = {
      nodes: [
        { role: { value: "WebArea" }, name: { value: "Login" } },
        {
          role: { value: "button" },
          name: { value: "Sign in" },
          backendDOMNodeId: 42,
        },
        {
          role: { value: "textbox" },
          name: { value: "Email" },
          value: { value: "me@example.com" },
          backendDOMNodeId: 43,
        },
        { role: { value: "generic" } },
        { ignored: true, role: { value: "button" }, name: { value: "Hidden" } },
        { role: { value: "InlineTextBox" } },
        { role: { value: "none" } },
        {
          role: { value: "heading" },
          name: { value: "Welcome" },
          bounds: { x: 1, y: 2, width: 3, height: 4 },
        },
      ],
    };

    expect(condenseAxTree(tree)).toEqual([
      { ref: "e1", role: "WebArea", name: "Login" },
      { ref: "e2", role: "button", name: "Sign in", backendDOMNodeId: 42 },
      { ref: "e3", role: "textbox", name: "Email", value: "me@example.com", backendDOMNodeId: 43 },
      { ref: "e4", role: "heading", name: "Welcome", bounds: { x: 1, y: 2, width: 3, height: 4 } },
    ]);
    expect(condenseAxTree(null)).toEqual([]);
  });

  it("retains noisy-role nodes that carry meaningful content and caps node count", () => {
    const tree = {
      nodes: [
        { role: { value: "generic" }, name: { value: "Card container" } },
        { role: { value: "button" }, name: { value: "One" } },
        { role: { value: "button" }, name: { value: "Two" } },
        { role: { value: "button" }, name: { value: "Three" } },
      ],
    };
    const all = condenseAxTree(tree);
    expect(all.map((node) => node.ref)).toEqual(["e1", "e2", "e3", "e4"]);
    expect(all[0]?.role).toBe("generic");
    expect(all[0]?.name).toBe("Card container");

    const capped = condenseAxTree(tree, 2);
    expect(capped).toHaveLength(2);
    expect(capped.map((node) => node.ref)).toEqual(["e1", "e2"]);
  });
});

describe("parseRefFromPayload", () => {
  it("recognizes ref:eN in text and falls back to key", () => {
    expect(parseRefFromPayload({ text: "ref:e12" })).toBe("e12");
    expect(parseRefFromPayload({ text: " REF:E3 " })).toBe("e3");
    expect(parseRefFromPayload({ key: "ref:e7" })).toBe("e7");
    expect(parseRefFromPayload({ text: "not a ref", key: "ref:e9" })).toBe("e9");
    expect(parseRefFromPayload({ text: "ref:button" })).toBeNull();
    expect(parseRefFromPayload({ x: 10, y: 20 })).toBeNull();
    expect(parseRefFromPayload({})).toBeNull();
  });
});

describe("normalizeUserAgent", () => {
  it("strips Electron/OpenOctopus tokens and collapses whitespace", () => {
    expect(
      normalizeUserAgent(
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) OpenOctopus/0.1.0 Electron/36.4.0 Chrome/136.0.0.0 Safari/537.36",
      ),
    ).toBe(
      "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
    );
  });

  it("leaves a clean UA untouched", () => {
    const ua = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/136.0.0.0 Safari/537.36";
    expect(normalizeUserAgent(ua)).toBe(ua);
  });
});

describe("wrapEvaluateExpression", () => {
  const run = async (script: string): Promise<unknown> =>
    // The wrapped expression is evaluated for real (Node supports async IIFEs),
    // so these checks prove semantics, not just string shape.
    // eslint-disable-next-line no-eval
    (await eval(wrapEvaluateExpression(script))) as unknown;

  it("returns a bare expression from inside an async IIFE", async () => {
    const expression = wrapEvaluateExpression("document.title");
    expect(expression).toBe("(async () => { return (document.title); })()");
    expect(await run("1 + 2")).toBe(3);
    expect(await run("'a' + `b`")).toBe("ab");
  });

  it("uses a script with `return`, `;` or a newline as the IIFE body", async () => {
    expect(wrapEvaluateExpression("const a = 1;\nreturn a + 1")).toBe(
      "(async () => { const a = 1;\nreturn a + 1\n })()",
    );
    expect(await run("const a = 1;\nreturn a + 1")).toBe(2);
    expect(await run("const x = 1; return x * 3;")).toBe(3);
    // Multi-line expression without `return` still evaluates (value undefined -> caller nulls it).
    expect(await run("1 +\n2")).toBeUndefined();
    // The word `return` inside an identifier is not a statement marker.
    expect(wrapEvaluateExpression("myreturn value")).toContain("return (myreturn value)");
  });

  it("supports top-level await in both forms", async () => {
    expect(await run("Promise.resolve(7)")).toBe(7);
    expect(await run("const v = await Promise.resolve(8); return v;")).toBe(8);
  });

  it("isolates top-level declarations between evaluations", async () => {
    await run("const scoped = 1; return scoped;");
    await expect(run("const scoped = 2; return scoped;")).resolves.toBe(2);
  });
});

describe("buildWaitConditionExpression", () => {
  function evalWithDom(expression: string, dom: Record<string, unknown>): boolean {
    // eslint-disable-next-line @typescript-eslint/no-implied-eval
    return new Function(
      "document",
      "window",
      `"use strict"; return (${expression});`,
    )(dom.document, dom.window) as boolean;
  }

  const visible = { offsetParent: {}, getClientRects: () => [{ width: 1 }] };
  const hidden = { offsetParent: null, getClientRects: () => [] };

  function stubs(opts: {
    selector?: unknown | (() => unknown);
    text?: string;
    href?: string;
    visibility?: string;
  }): Record<string, unknown> {
    return {
      document: {
        body: { innerText: opts.text ?? "" },
        querySelector:
          typeof opts.selector === "function"
            ? opts.selector
            : () => opts.selector ?? null,
        readyState: "loading",
      },
      window: {
        location: { href: opts.href ?? "" },
        getComputedStyle: () => ({ visibility: opts.visibility ?? "visible" }),
      },
    };
  }

  it("selector: requires an existing, visible element", () => {
    const expression = buildWaitConditionExpression({ selector: "#submit" });
    expect(evalWithDom(expression, stubs({ selector: visible }))).toBe(true);
    expect(evalWithDom(expression, stubs({ selector: null }))).toBe(false);
    expect(evalWithDom(expression, stubs({ selector: hidden }))).toBe(false);
    expect(
      evalWithDom(expression, stubs({ selector: { ...visible, getClientRects: () => [] }, visibility: "hidden" })),
    ).toBe(false);
    // position: fixed elements have offsetParent === null but do have client rects.
    expect(
      evalWithDom(expression, stubs({ selector: { offsetParent: null, getClientRects: () => [{}] } })),
    ).toBe(true);
    expect(
      evalWithDom(expression, stubs({ selector: { offsetParent: null, getClientRects: () => [] } })),
    ).toBe(false);
  });

  it("an invalid CSS selector evaluates to false instead of throwing", () => {
    const expression = buildWaitConditionExpression({ selector: "a[" });
    expect(() =>
      evalWithDom(expression, stubs({ selector: () => { throw new SyntaxError("bad selector"); } })),
    ).not.toThrow();
    expect(
      evalWithDom(expression, stubs({ selector: () => { throw new SyntaxError("bad selector"); } })),
    ).toBe(false);
    expect(buildSelectorValidityExpression("a[")).toContain('"a["');
    expect(
      new Function("document", "window", `"use strict"; return (${buildSelectorValidityExpression("#ok")});`)(
        { querySelector: () => ({}) } as unknown,
        {} as unknown,
      ),
    ).toBe(true);
  });

  it("text and url: substring checks on body text and the location href", () => {
    const text = buildWaitConditionExpression({ text: "Signed in" });
    expect(evalWithDom(text, stubs({ text: "Welcome — Signed in as Ada" }))).toBe(true);
    expect(evalWithDom(text, stubs({ text: "Please sign in" }))).toBe(false);

    const url = buildWaitConditionExpression({ url: "/watch?v=abc" });
    expect(evalWithDom(url, stubs({ href: "https://www.youtube.com/watch?v=abc&t=5" }))).toBe(true);
    expect(evalWithDom(url, stubs({ href: "https://www.youtube.com/" }))).toBe(false);
  });

  it("combines conditions with AND and degrades to the load condition", () => {
    const both = buildWaitConditionExpression({ selector: "#a", url: "/x" });
    expect(evalWithDom(both, stubs({ selector: visible, href: "https://e.com/x" }))).toBe(true);
    expect(evalWithDom(both, stubs({ selector: visible, href: "https://e.com/y" }))).toBe(false);
    expect(evalWithDom(both, stubs({ selector: null, href: "https://e.com/x" }))).toBe(false);

    expect(buildWaitConditionExpression({})).toBe('document.readyState === "complete"');
  });

  it("escapes quotes, backslashes and newlines so literals cannot break out of the expression", () => {
    const nasty = 'a[title="x"]; window.__pwned = 1; //\\ \n';
    const expression = buildWaitConditionExpression({ selector: nasty, text: '"); window.__pwned = 1; //', url: '"' });
    for (const piece of [nasty, '"); window.__pwned = 1; //']) {
      expect(expression).toContain(JSON.stringify(piece));
    }
    const windowStub: Record<string, unknown> = {
      location: { href: '"' },
      getComputedStyle: () => ({ visibility: "visible" }),
    };
    const documentStub = {
      body: { innerText: '"); window.__pwned = 1; //' },
      querySelector: (selector: string) => (selector === nasty ? visible : null),
    };
    const result = new Function(
      "document",
      "window",
      `"use strict"; return (${expression});`,
    )(documentStub, windowStub);
    expect(result).toBe(true);
    expect(windowStub.__pwned).toBeUndefined();
    // A single quote needs no escaping in JSON and survives verbatim.
    expect(buildWaitConditionExpression({ text: "it's" })).toContain(JSON.stringify("it's"));
  });
});

describe("truncateEvaluateValue", () => {
  const jsonBytes = (value: unknown): number => new TextEncoder().encode(JSON.stringify(value)).length;

  it("leaves values that fit untouched", () => {
    expect(truncateEvaluateValue({ a: 1, b: [1, 2, 3] })).toEqual({
      value: { a: 1, b: [1, 2, 3] },
      truncated: false,
    });
    expect(truncateEvaluateValue(null).truncated).toBe(false);
    // 32,766 chars + JSON's two quotes = exactly the 32,768-byte default budget.
    expect(truncateEvaluateValue("x".repeat(32_766)).truncated).toBe(false);
  });

  it("cuts an oversized string to a prefix that fits the byte budget", () => {
    const { value, truncated } = truncateEvaluateValue("abc".repeat(10_000), 1024);
    expect(truncated).toBe(true);
    expect(typeof value).toBe("string");
    expect(jsonBytes(value)).toBeLessThanOrEqual(1024);
    expect((value as string).startsWith("abcabc")).toBe(true);
    expect((value as string).length).toBeGreaterThan(900);
  });

  it("measures UTF-8 bytes, not UTF-16 code units", () => {
    const { value, truncated } = truncateEvaluateValue("€".repeat(2_000), 300);
    expect(truncated).toBe(true);
    expect(jsonBytes(value)).toBeLessThanOrEqual(300);
    expect((value as string).length).toBeLessThan(101); // 3 bytes per "€" + 2 quotes
  });

  it("keeps a leading run of intact array items", () => {
    const items = Array.from({ length: 500 }, (_, index) => ({ id: index, title: `video ${index}` }));
    const { value, truncated } = truncateEvaluateValue(items, 2048);
    expect(truncated).toBe(true);
    const kept = value as typeof items;
    expect(kept.length).toBeGreaterThan(10);
    expect(kept.length).toBeLessThan(500);
    expect(kept.every((item, index) => item.id === index)).toBe(true);
    expect(jsonBytes(kept)).toBeLessThanOrEqual(2048);
  });

  it("keeps a leading run of object keys and truncates an oversized value recursively", () => {
    const wide = Object.fromEntries(Array.from({ length: 200 }, (_, index) => [`k${index}`, "v".repeat(50)]));
    const { value, truncated } = truncateEvaluateValue(wide, 1000);
    expect(truncated).toBe(true);
    const kept = value as Record<string, string>;
    expect(Object.keys(kept).length).toBeGreaterThan(5);
    expect(Object.keys(kept).length).toBeLessThan(200);
    expect(Object.keys(kept)[0]).toBe("k0");
    expect(Object.values(kept)[0]).toBe("v".repeat(50));
    expect(jsonBytes(kept)).toBeLessThanOrEqual(1000);

    const deep = { big: "z".repeat(5_000), other: 1 };
    const nested = truncateEvaluateValue(deep, 256);
    expect(nested.truncated).toBe(true);
    expect(Object.keys(nested.value as object)).toEqual(["big"]);
    expect(jsonBytes(nested.value)).toBeLessThanOrEqual(256);
    expect((nested.value as { big: string }).big.startsWith("zzz")).toBe(true);

    const nestedArray = truncateEvaluateValue(["q".repeat(5_000), 2], 128);
    expect(nestedArray.truncated).toBe(true);
    expect(jsonBytes(nestedArray.value)).toBeLessThanOrEqual(128);
  });

  it("uses a 32 KB default budget and always terminates", () => {
    expect(truncateEvaluateValue("x".repeat(32_766)).truncated).toBe(false);
    expect(truncateEvaluateValue("x".repeat(32_767)).truncated).toBe(true);
    const tiny = truncateEvaluateValue({ a: [1, 2, 3] }, 4);
    expect(tiny.truncated).toBe(true);
    expect(tiny.value).toBeDefined();
  });
});
