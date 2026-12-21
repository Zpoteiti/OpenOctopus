/**
 * Cross-platform command executor — the device-side implementation of the v4
 * `exec.run` op. Pure Node `child_process` (no native PTY dependency, so CI
 * and containers stay lightweight); `node-pty` can be layered on later for
 * interactive terminals without changing this contract.
 *
 * Shell selection: `cmd /c` on Windows, `/bin/sh -c` elsewhere — the same
 * semantics Node's `shell: true` applies, made explicit for auditability.
 */

import { spawn } from "node:child_process";

export interface ExecResult {
  output: string;
  exit_code: number;
  truncated: boolean;
}

const MAX_OUTPUT_BYTES = 10 * 1024 * 1024;

function sanitizedEnv(): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = {};
  for (const [key, value] of Object.entries(process.env)) {
    if (key.startsWith("OVO_")) continue;
    env[key] = value;
  }
  return env;
}

export class CommandExecutor {
  readonly cwd: string;

  constructor(cwd: string) {
    this.cwd = cwd;
  }

  async run(
    command: string,
    timeoutSeconds: number | null | undefined = null,
  ): Promise<ExecResult> {
    const isWindows = process.platform === "win32";
    const shell = isWindows ? "cmd.exe" : "/bin/sh";
    const shellFlag = isWindows ? "/c" : "-c";

    return await new Promise<ExecResult>((resolve) => {
      const child = spawn(shell, [shellFlag, command], {
        cwd: this.cwd,
        env: sanitizedEnv(),
        detached: !isWindows,
      });
      let output = "";
      let truncated = false;
      let settled = false;

      const killTree = () => {
        if (!isWindows && child.pid) {
          try {
            process.kill(-child.pid, "SIGKILL");
            return;
          } catch {
            // fall through to direct kill
          }
        }
        child.kill("SIGKILL");
      };

      const append = (chunk: Buffer) => {
        if (output.length >= MAX_OUTPUT_BYTES) {
          truncated = true;
          return;
        }
        output += chunk.toString("utf-8");
        if (output.length > MAX_OUTPUT_BYTES) {
          output = output.slice(0, MAX_OUTPUT_BYTES);
          truncated = true;
        }
      };

      const timer =
        timeoutSeconds !== null && timeoutSeconds !== undefined
          ? setTimeout(() => {
              if (settled) return;
              settled = true;
              killTree();
              resolve({ output: truncate(output), exit_code: 124, truncated });
            }, timeoutSeconds * 1000)
          : null;

      child.stdout.on("data", append);
      child.stderr.on("data", append);

      child.on("close", (code) => {
        if (settled) return;
        settled = true;
        if (timer) clearTimeout(timer);
        resolve({ output: truncate(output), exit_code: code ?? 0, truncated });
      });

      child.on("error", (error) => {
        if (settled) return;
        settled = true;
        if (timer) clearTimeout(timer);
        resolve({
          output: `${output}\n${error.message}`,
          exit_code: 127,
          truncated,
        });
      });
    });
  }
}

function truncate(output: string): string {
  return output.length > MAX_OUTPUT_BYTES ? output.slice(0, MAX_OUTPUT_BYTES) : output;
}