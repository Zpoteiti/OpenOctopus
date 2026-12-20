import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// The web client is served two ways:
//  - standalone (vite dev / static hosting inside ovo-server);
//  - inside the Electron desktop shell, which loads the SAME build output
//    (100% shared UI — never two copies).
export default defineConfig({
  plugins: [react(), tailwindcss()],
  // Relative asset paths so the Electron shell can load dist/index.html
  // from disk without a server.
  base: "./",
  server: {
    port: 5173,
    proxy: {
      "/api": { target: "http://127.0.0.1:8090", changeOrigin: true },
    },
  },
  build: {
    outDir: "dist",
    sourcemap: false,
  },
  test: {
    globals: true,
    environment: "jsdom",
    setupFiles: ["./vitest.setup.ts"],
    css: false,
  },
});