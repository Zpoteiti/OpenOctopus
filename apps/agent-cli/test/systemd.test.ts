/** systemd --user unit template generation (pure). */

import { describe, expect, it } from "vitest";

import {
  DEFAULT_SERVICE_NAME,
  renderSystemdUnit,
  systemdCommands,
  userUnitPath,
} from "../src/systemd";

describe("systemd unit generation", () => {
  it("renders a complete user unit with restart policy", () => {
    const unit = renderSystemdUnit({
      execStart: "/usr/bin/node /opt/ovo-agent/dist/cli.cjs start",
      workingDirectory: "/home/ovo",
      environment: { OVO_LOG_LEVEL: "INFO" },
    });
    expect(unit).toContain("[Unit]");
    expect(unit).toContain("Description=OpenOctopus headless device agent (ovo-agent)");
    expect(unit).toContain("After=network-online.target");
    expect(unit).toContain("[Service]");
    expect(unit).toContain("Type=simple");
    expect(unit).toContain("WorkingDirectory=/home/ovo");
    expect(unit).toContain("Environment=OVO_LOG_LEVEL=INFO");
    expect(unit).toContain("ExecStart=/usr/bin/node /opt/ovo-agent/dist/cli.cjs start");
    expect(unit).toContain("Restart=always");
    expect(unit).toContain("RestartSec=5");
    expect(unit).toContain("[Install]");
    expect(unit).toContain("WantedBy=default.target");
  });

  it("honours a custom service name", () => {
    const unit = renderSystemdUnit({
      serviceName: "ovo-agent-lab",
      execStart: "ovo-agent start",
    });
    expect(unit).toContain("(ovo-agent-lab)");
  });

  it("systemd commands target --user scope", () => {
    const commands = systemdCommands(DEFAULT_SERVICE_NAME);
    expect(commands).toEqual([
      "systemctl --user daemon-reload",
      "systemctl --user enable --now ovo-agent.service",
      "systemctl --user status ovo-agent.service --no-pager",
    ]);
  });

  it("userUnitPath lives under ~/.config/systemd/user", () => {
    const original = process.env.XDG_CONFIG_HOME;
    process.env.XDG_CONFIG_HOME = "/xdg-test";
    try {
      expect(userUnitPath("ovo-agent")).toContain("/xdg-test/systemd/user/ovo-agent.service");
    } finally {
      if (original === undefined) delete process.env.XDG_CONFIG_HOME;
      else process.env.XDG_CONFIG_HOME = original;
    }
  });
});