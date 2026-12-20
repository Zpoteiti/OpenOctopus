/**
 * Freefall environment detection (PURE — injectable probe, unit-testable).
 *
 * The desktop NEVER bundles Freefall source (red line). It only DETECTS the
 * local environment and guides a one-click mount of `freefall mcp` as a child
 * MCP server of the Device MCP manager — the cloud Agent then reaches
 * Freefall-enhanced Computer Use through `target_device` routing.
 */

export interface EnvironmentProbe {
  /** Resolve a binary on PATH (returns absolute path or null). */
  which: (binary: string) => Promise<string | null>;
  /** Run a command; returns stdout on success, null on failure. */
  capture: (command: string, args: string[]) => Promise<string | null>;
}

export type FreefallStrategy =
  | "freefall-mcp" // native `freefall` binary on PATH
  | "uvx-freefall" // uv available -> `uvx freefall mcp`
  | "python-pip" // python available -> guide `pip install freefall`
  | "none"; // nothing usable -> guide the user

export interface FreefallEnvironment {
  freefall: { available: boolean; path: string | null; version: string | null };
  uv: { available: boolean; path: string | null };
  python: { available: boolean; path: string | null; version: string | null };
  strategy: FreefallStrategy;
  /** Human-readable next step shown on the guidance card. */
  guidance: string;
}

const PYTHON_CANDIDATES = ["python3", "python"];

export async function detectFreefallEnvironment(probe: EnvironmentProbe): Promise<FreefallEnvironment> {
  const freefallPath = await probe.which("freefall");
  const freefallVersion = freefallPath
    ? await probe.capture("freefall", ["--version"])
    : null;

  const uvPath = await probe.which("uv");

  let pythonPath: string | null = null;
  let pythonVersion: string | null = null;
  for (const candidate of PYTHON_CANDIDATES) {
    const found = await probe.which(candidate);
    if (found) {
      pythonPath = found;
      pythonVersion = await probe.capture(candidate, ["--version"]);
      break;
    }
  }

  let strategy: FreefallStrategy = "none";
  let guidance = "Install Python or uv to run Freefall, then press detect again.";
  if (freefallPath) {
    strategy = "freefall-mcp";
    guidance = "Freefall detected — mount `freefall mcp` with one click.";
  } else if (uvPath) {
    strategy = "uvx-freefall";
    guidance = "uv detected — mount `uvx freefall mcp` with one click.";
  } else if (pythonPath) {
    strategy = "python-pip";
    guidance = "Python detected — install Freefall (`pip install freefall`), then mount.";
  }

  return {
    freefall: {
      available: freefallPath !== null,
      path: freefallPath,
      version: freefallVersion,
    },
    uv: { available: uvPath !== null, path: uvPath },
    python: { available: pythonPath !== null, path: pythonPath, version: pythonVersion },
    strategy,
    guidance,
  };
}

/** The exact command the one-click mount will run for a strategy. */
export function mountCommandFor(environment: FreefallEnvironment): {
  command: string;
  args: string[];
} | null {
  switch (environment.strategy) {
    case "freefall-mcp":
      return { command: "freefall", args: ["mcp"] };
    case "uvx-freefall":
      return { command: "uvx", args: ["freefall", "mcp"] };
    case "python-pip":
      return { command: "freefall", args: ["mcp"] }; // after `pip install freefall`
    case "none":
    default:
      return null;
  }
}