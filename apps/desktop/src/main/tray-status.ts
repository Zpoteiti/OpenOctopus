/**
 * Tray status mapping (PURE — no Electron imports, fully unit-testable).
 * The tray icon is swapped between four pre-composited PNGs (octopus mark +
 * colored bottom-right dot); this module maps the DeviceAgent lifecycle onto
 * the dot states and tooltip copy.
 */

import type { DeviceAgentStatus } from "@ovo/device-agent";

export type TrayDotState = "online" | "reconnecting" | "needs_pairing" | "idle";

export const TRAY_DOT_COLORS: Record<TrayDotState, string> = {
  online: "#10b981", // emerald
  reconnecting: "#f59e0b", // amber
  needs_pairing: "#8b5cf6", // violet
  idle: "#94a3b8", // slate
};

export function statusToTrayDot(status: DeviceAgentStatus): TrayDotState {
  switch (status) {
    case "online":
      return "online";
    case "reconnecting":
    case "pairing":
      return "reconnecting";
    case "needs_pairing":
      return "needs_pairing";
    case "idle":
    case "error":
    default:
      return "idle";
  }
}

export function trayIconPath(state: TrayDotState): string {
  return `tray-${state}.png`;
}

export function trayTooltip(status: DeviceAgentStatus, deviceName?: string | null): string {
  const name = deviceName ? ` — ${deviceName}` : "";
  switch (status) {
    case "online":
      return `OpenOctopus device online${name}`;
    case "pairing":
      return `Pairing${name}…`;
    case "reconnecting":
      return `Reconnecting${name}…`;
    case "needs_pairing":
      return `OpenOctopus needs a fresh pairing code${name}`;
    case "error":
      return `OpenOctopus device error${name}`;
    case "idle":
    default:
      return "OpenOctopus device idle";
  }
}