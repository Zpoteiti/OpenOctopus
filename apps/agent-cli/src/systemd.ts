/**
 * systemd --user service template generation (PURE — fully unit-testable).
 * `ovo-agent install-service` renders the unit and (with --install) places it
 * under ~/.config/systemd/user/ and enables it — the headless device stays
 * online across reboots with zero GUI stack.
 */

import { homedir } from "node:os";
import { join } from "node:path";

export interface SystemdUnitOptions {
  /** Service name (default: "ovo-agent"). */
  serviceName?: string;
  /** Command that starts the agent in the foreground (already quoted). */
  execStart: string;
  workingDirectory?: string;
  environment?: Record<string, string>;
}

export const DEFAULT_SERVICE_NAME = "ovo-agent";

export function renderSystemdUnit(options: SystemdUnitOptions): string {
  const name = options.serviceName ?? DEFAULT_SERVICE_NAME;
  const lines: string[] = [
    "[Unit]",
    `Description=OpenOctopus headless device agent (${name})`,
    "Documentation=https://github.com/Zpoteiti/OpenOctopus",
    "After=network-online.target",
    "Wants=network-online.target",
    "",
    "[Service]",
    "Type=simple",
  ];

  if (options.workingDirectory) {
    lines.push(`WorkingDirectory=${options.workingDirectory}`);
  }
  for (const [key, value] of Object.entries(options.environment ?? {})) {
    lines.push(`Environment=${key}=${value}`);
  }
  lines.push(`ExecStart=${options.execStart}`);
  lines.push("Restart=always");
  lines.push("RestartSec=5");
  lines.push("# The agent engine owns exponential-backoff reconnect internally;");
  lines.push("# systemd only restarts a crashed process.");
  lines.push("StandardOutput=append:%h/.config/ovo-agent/agent.log");
  lines.push("StandardError=append:%h/.config/ovo-agent/agent.log");
  lines.push("", "[Install]", "WantedBy=default.target", "");
  return lines.join("\n");
}

const SAFE_SERVICE_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;

export function assertValidServiceName(serviceName: string): string {
  if (!SAFE_SERVICE_NAME_RE.test(serviceName) || serviceName.includes("..")) {
    throw new Error(
      `Invalid service name "${serviceName}": must match ${SAFE_SERVICE_NAME_RE.source}`,
    );
  }
  return serviceName;
}

export function userUnitPath(serviceName: string): string {
  const safeName = assertValidServiceName(serviceName);
  const xdg = process.env.XDG_CONFIG_HOME;
  const base = xdg && xdg.length > 0 ? xdg : join(homedir(), ".config");
  return join(base, "systemd", "user", `${safeName}.service`);
}

/** The exact systemctl commands install-service runs (printed + executed). */
export function systemdCommandArgvs(serviceName: string): string[][] {
  const safeName = assertValidServiceName(serviceName);
  return [
    ["systemctl", "--user", "daemon-reload"],
    ["systemctl", "--user", "enable", "--now", `${safeName}.service`],
    ["systemctl", "--user", "status", `${safeName}.service`, "--no-pager"],
  ];
}

export function systemdCommands(serviceName: string): string[] {
  return systemdCommandArgvs(serviceName).map((argv) => argv.join(" "));
}