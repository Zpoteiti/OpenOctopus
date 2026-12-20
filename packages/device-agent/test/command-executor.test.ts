/** Cross-platform command executor: output, exit codes, timeouts. */

import { describe, expect, it } from "vitest";

import { CommandExecutor } from "../src/command-executor";

describe("CommandExecutor", () => {
  it("runs a command and captures stdout", async () => {
    const executor = new CommandExecutor(process.cwd());
    const result = await executor.run("echo hello-ovo");
    expect(result.output.trim()).toBe("hello-ovo");
    expect(result.exit_code).toBe(0);
    expect(result.truncated).toBe(false);
  });

  it("captures stderr and non-zero exit codes", async () => {
    const executor = new CommandExecutor(process.cwd());
    const result = await executor.run("echo oops >&2; exit 3");
    expect(result.output).toContain("oops");
    expect(result.exit_code).toBe(3);
  });

  it("honours the timeout (exit code 124)", async () => {
    const executor = new CommandExecutor(process.cwd());
    const result = await executor.run("sleep 5", 0.2);
    expect(result.exit_code).toBe(124);
  });

  it("runs in the configured working directory", async () => {
    const executor = new CommandExecutor("/");
    const result = await executor.run("pwd");
    expect(result.output.trim()).toBe("/");
  });
});