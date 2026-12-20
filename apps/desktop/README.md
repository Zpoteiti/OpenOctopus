# apps/desktop — Electron super-desktop app (Phase 3 P3-PR2)

Win / macOS / Linux graphical client. **100% reuses** two shared packages —
there is never a second copy of the UI or of the device engine:

| Shared piece | Package | What it is |
|---|---|---|
| UI | `apps/web/dist` | The SAME React build the standalone web client uses (HashRouter works from `file://`). |
| Device engine | `@ovo/device-agent` (`packages/device-agent`) | PURE Node/TS — zero Electron/X11: Protocol v4 WSS gateway client (10-minute pairing code, heartbeat, exponential-backoff reconnect with token-based code refresh), local file executor (empty-path normalization iron law), cross-platform command executor, local Device MCP manager on the official `@modelcontextprotocol/sdk`. The same engine powers the headless Linux CLI (`apps/agent-cli`, P3-PR4). |

## Security baseline (red line)

- `contextIsolation: true`, `nodeIntegration: false`, `sandbox: true`.
- The renderer talks to the main process ONLY through the whitelisted preload
  API (`ovoDesktop.*`: get-state / pair / unpair / set-server / status events);
  no Node globals leak across the bridge.
- External links open in the system browser (`setWindowOpenHandler` → deny +
  `shell.openExternal`).

## Tray + connection status dot

The tray uses the unified octopus mark (`assets/ovo-mark.png`) composited at
build time with a colored bottom-right dot for every lifecycle state
(`scripts/generate-tray-icons.mjs` — pure Node PNG codec, no canvas/image
libraries): emerald = online, amber = reconnecting, violet = needs pairing,
slate = idle. Status changes swap the icon and push an event to the renderer
(online device indicator in the shared UI).

## Co-browser slot (Phase 3 P3-PR3)

The engine's `browserHandler` injection point is wired from the main process;
P3-PR3 injects the `WebContentsView` + CDP driver (persistent cookie partition,
one-click human takeover / hand-back). Until then the desktop declares
`allow_browser: false` and browser ops answer `browser_unavailable`.

## Four-platform packaging (Phase 3 P3-PR4)

`electron-builder.yml` ships the desktop on every platform, every target
embedding the unified octopus mark (`assets/ovo-mark.png`):

| Platform | Targets |
|---|---|
| Windows | NSIS installer (x64) + portable executable (x64) |
| macOS | DMG — arm64 + x64 |
| Linux | AppImage (x64) + deb (x64) |

`extraResources` bakes the **SAME** `apps/web/dist` build (100% shared UI)
plus the tray icons + brand mark into every package. Build:

```bash
npm run build:main --workspace apps/desktop     # esbuild -> dist/main.cjs + preload.cjs
npm run package --workspace apps/desktop        # electron-builder -> dist-pkg/
```

## Gates

```bash
npm ci                                  # workspace root
npm run typecheck --workspace apps/desktop
npm run test    --workspace apps/desktop   # unit tests; E2E needs OVO_E2E_SERVER_URL
npm run build:main                      # esbuild -> dist/main.cjs + dist/preload.cjs
OVO_E2E_SERVER_URL=http://127.0.0.1:8090 npm run test --workspace apps/desktop  # real WSS+NATS E2E
```

CI: the `desktop-ci` job of `.github/workflows/ci-v2.yml` runs device-agent +
desktop typecheck and tests (E2E auto-skips without a server URL).