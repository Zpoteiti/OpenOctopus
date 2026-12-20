/** CDP action mapping: every co-browser action maps to the right CDP plan. */

import { describe, expect, it } from "vitest";

import {
  COBROWSER_ACTIONS,
  condenseAxTree,
  isCobrowserAction,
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

  it("condenses an AX tree into role/name pairs", () => {
    const tree = {
      nodes: [
        { role: { value: "WebArea" }, name: { value: "Login" } },
        { role: { value: "button" }, name: { value: "Sign in" } },
        { role: { value: "generic" } },
        { ignored: true },
      ],
    };
    expect(condenseAxTree(tree)).toEqual([
      { role: "WebArea", name: "Login" },
      { role: "button", name: "Sign in" },
      { role: "generic", name: undefined },
    ]);
    expect(condenseAxTree(null)).toEqual([]);
  });
});