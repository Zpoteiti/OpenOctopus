/** CDP action mapping: every co-browser action maps to the right CDP plan. */

import { describe, expect, it } from "vitest";

import {
  COBROWSER_ACTIONS,
  condenseAxTree,
  isCobrowserAction,
  normalizeUserAgent,
  parseRefFromPayload,
  planAction,
} from "../src/main/cobrowser/cdp-actions";

describe("CDP action planning", () => {
  it("recognizes the full v4 browser.action vocabulary", () => {
    expect([...COBROWSER_ACTIONS].sort()).toEqual(
      [
        "click",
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

  it("plans screenshot as Page.captureScreenshot png", () => {
    const plan = planAction("screenshot", {});
    expect(plan.commands[0]?.method).toBe("Page.captureScreenshot");
    expect(plan.commands[0]?.params).toEqual({ format: "png" });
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
