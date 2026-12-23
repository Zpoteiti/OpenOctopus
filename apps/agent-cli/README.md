# apps/agent-cli — Headless Linux CLI client (Phase 3 P3-PR4)

The **4th client form factor**: a pure Node/TS headless client with ZERO
Electron/X11/Wayland dependencies. It reuses **100%** of the
`packages/device-agent` engine — Protocol v4 WSS pairing, local file tools,
terminal execution and the local Device MCP manager are identical to the
graphical desktop client (same code path, same wire contract).

## Commands

```bash
ovo-agent pair   --server <url> --code <code> --name <name> [--token <jwt-or-pat>] [--platform <p>] [--file-root <path>]
ovo-agent start                              # run the device engine in the foreground
ovo-agent status                             # local config + server-side live online state
ovo-agent unpair                             # forget the local configuration
ovo-agent install-service [--service-name <n>] [--install]   # systemd --user unit
```

- `pair` saves the configuration and performs ONE verification pairing
  attempt (WSS → server registers the device → device/team ids recorded).
  **`--token` is OPTIONAL**: the one-time 10-minute pairing code alone is
  enough — the server mints a persistent device credential (`ovo_dev_...`)
  bound to `(device_id, team_id)`, shown to the engine exactly once.
- `start` runs the engine until SIGINT/SIGTERM; the engine owns its own
  exponential-backoff reconnect loop. Reconnects reuse the stored device
  credential and resume the SAME device record in the SAME team — no
  Personal-Space drift, no duplicate device rows (JWT/PAT flows keep
  working and also receive a credential).
- `status` probes `GET /api/v2/devices/me` with the device credential when
  present (no user token needed).
- `install-service` renders (or with `--install` writes + enables) a
  `systemd --user` unit — the headless box stays online across reboots.

## device.hello contract

The headless client declares its capabilities explicitly at pairing:

```json
{ "allow_exec": true, "allow_file_write": true, "allow_web_fetch": true, "allow_browser": false }
```

`browser: false` — no co-browser surface on a headless Linux client (the
WebContentsView co-browser lives only in the Electron desktop). File /
terminal / Device MCP are 100% identical to the desktop client.

## Linux packaging & install

```bash
./install.sh                 # node>=24 check + workspace install + build + systemd --user
npm run pack                 # dist/ovo-agent-cli-<version>.tar.gz (offline-ready bundle)
```

## Gates

```bash
npm ci                                   # workspace root
npm run typecheck --workspace apps/agent-cli
npm run test    --workspace apps/agent-cli      # unit tests
OVO_E2E_SERVER_URL=http://127.0.0.1:8090 npm run test --workspace apps/agent-cli
```

The E2E pairs TWO headless devices against a real ovo-server and proves
multi-device `target_device` routing hits the headless Linux precisely
(name → device id → NATS Device RPC → shell/file execution), plus the
online/offline transition on disconnect. CI runs it automatically-skipped
without a server URL (the `cli-ci` job).