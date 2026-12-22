/**
 * esbuild bundling for the Electron main + preload processes.
 * Both bundle to CJS (Electron main-process compatibility) with the shared
 * @ovo/device-agent engine inlined (pure Node — no Electron/X11 leakage).
 */

import { build } from "esbuild";

const shared = {
  bundle: true,
  platform: "node",
  target: "node22",
  format: "cjs",
  sourcemap: false,
  logLevel: "info",
  external: ["electron", "node:sqlite"],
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