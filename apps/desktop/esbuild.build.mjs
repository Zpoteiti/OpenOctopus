/**
 * esbuild bundling for the Electron main + preload processes.
 * Both bundle to CJS (Electron main-process compatibility) with the shared
 * @ovo/device-agent engine inlined (pure Node — no Electron/X11 leakage).
 */

import { build } from "esbuild";

// Build-time default server URL (release builds pass OVO_DESKTOP_SERVER_URL);
// the runtime environment variable of the same name still overrides it.
const defaultServerUrl = process.env.OVO_DESKTOP_SERVER_URL?.trim() ?? "";

const shared = {
  bundle: true,
  platform: "node",
  target: "node22",
  format: "cjs",
  sourcemap: false,
  logLevel: "info",
  external: ["electron", "node:sqlite"],
  define: {
    __OVO_DESKTOP_SERVER_URL__: JSON.stringify(defaultServerUrl),
  },
};

await build({
  ...shared,
  entryPoints: ["src/main/index.ts"],
  outfile: "dist/main.cjs",
});

await build({
  ...shared,
  entryPoints: ["src/preload/index.ts"],
  outfile: "dist/preload.cjs",
});