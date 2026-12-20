import { build } from "esbuild";

// The headless CLI bundles to a single CJS file (node22, zero Electron):
// `ovo-agent` runs anywhere Node runs — no X11/Wayland, no GUI stack.
await build({
  entryPoints: ["src/index.ts"],
  outfile: "dist/cli.cjs",
  bundle: true,
  platform: "node",
  target: "node22",
  format: "cjs",
  sourcemap: false,
  logLevel: "info",
  banner: {
    js: "#!/usr/bin/env node",
  },
});