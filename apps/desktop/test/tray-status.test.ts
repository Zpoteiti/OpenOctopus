/** Tray status mapping: every DeviceAgent lifecycle state maps to a dot. */

import { describe, expect, it } from "vitest";

import type { DeviceAgentStatus } from "@ovo/device-agent";

import {
  statusToTrayDot,
  TRAY_DOT_COLORS,
  trayIconPath,
  trayTooltip,
} from "../src/main/tray-status";

describe("tray status mapping", () => {
  it("maps the full lifecycle onto dot states", () => {
    expect(statusToTrayDot("online")).toBe("online");
    expect(statusToTrayDot("pairing")).toBe("reconnecting");
    expect(statusToTrayDot("reconnecting")).toBe("reconnecting");
    expect(statusToTrayDot("needs_pairing")).toBe("needs_pairing");
    expect(statusToTrayDot("idle")).toBe("idle");
    expect(statusToTrayDot("error")).toBe("idle");
  });

  it("every dot state has a color and an icon file name", () => {
    const states = ["online", "reconnecting", "needs_pairing", "idle"] as const;
    for (const state of states) {
      expect(TRAY_DOT_COLORS[state]).toMatch(/^#[0-9a-f]{6}$/);
      expect(trayIconPath(state)).toBe(`tray-${state}.png`);
    }
  });

  it("tooltips carry the device name when known", () => {
    expect(trayTooltip("online", "macbook-pro")).toBe("OpenOctopus device online — macbook-pro");
    expect(trayTooltip("needs_pairing", null)).toBe("OpenOctopus needs a fresh pairing code");
    const all: DeviceAgentStatus[] = [
      "idle",
      "pairing",
      "online",
      "reconnecting",
      "needs_pairing",
      "error",
    ];
    for (const status of all) {
      expect(trayTooltip(status).length).toBeGreaterThan(0);
    }
  });
});