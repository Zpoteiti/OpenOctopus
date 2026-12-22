# packages/protocol — cross-platform contracts (Device RPC v4, LIVE)

The shared wire contract between **any ovo-server replica** and **any paired
device** (desktop app, headless host). Phase 3 Electron/Web clients consume
the same contract; the server consumes the Pydantic mirror.

## Files

| File | Role |
|---|---|
| `schema/device_rpc_v4.schema.json` | JSON Schema (draft 2020-12). **Fully inlined: zero `$defs`, zero `$ref`; every object `additionalProperties: false`.** |
| `schema/desktop_control_ext_v1.schema.json` | Additive Desktop Control extension (7 native desktop tools riding v4 `device.mcp_call`; error-code enum). |
| `types.ts` | TypeScript mirror (interfaces + per-op payload contracts) for Electron/Web. |
| `../../apps/server/src/ovo_server/protocol/device_rpc.py` | Pydantic mirror (`extra="forbid"` on every model). |

`apps/server/tests/test_protocol_contract.py` asserts the three stay in sync:
title↔model mapping, identical field sets, closed objects everywhere, and the
recursive zero-`$defs`/zero-`$ref` walk.

**Freeze rule (from the Phase 2 execution roadmap):** this package is frozen
once Phase 2 ships. Later PRs may only EXTEND it with a NEW schema file
(e.g. `automations_v1.schema.json`) — never rewrite `device_rpc_v4`.

## NATS subjects (single source of truth — blueprint §2.1)

- `ovo.device.{team_id}.{device_id}.rpc` — request/reply. ANY replica publishes
  the `nats_rpc_request` envelope; NATS routes it to the replica holding the
  device WebSocket, which bridges it to the device and answers the inbox with
  the `nats_rpc_response` envelope.
- `ovo.device.{team_id}.{device_id}.presence` — ephemeral `presence_event`
  (online/offline/heartbeat), published by the WS-holding replica.

## WebSocket frames (device ↔ server)

First frame must be `pair` (one-time, 10-minute, hash-stored pairing code);
the server answers `paired` or `pair_failed`. After pairing the device sends
`heartbeat` / `rpc.response` / `event` / `ping`; the server pushes
`rpc.request` / `pong` / `paired` / `pair_failed`.

### QA P1-5 additive extension (frozen contract preserved)

- `pair_request.device_id` (optional): a reconnecting engine declares the
  device record it already holds, so the server rebinds the SAME row.
- `pair_response.device_credential` (optional): the persistent `ovo_dev_...`
  credential, minted at first pairing and shown to the engine exactly once.
- The gateway also accepts a connection with NO token at all: the one-time
  pairing code alone registers the device under its own team (the documented
  code-only flow) and mints the credential. Reconnecting with the credential
  (`?token=ovo_dev_...`) resumes the same `(device_id, team_id)` — no
  Personal-Space drift, no duplicate device records. `--token` (JWT/PAT)
  flows keep working unchanged.

## Registered ops and hard capability gates

Server-side enforcement (audited on denial) — the device is never touched
when the gate is closed:

| op | capability flag (devices column) |
|---|---|
| `ping`, `file.list`, `file.read`, `file.glob`, `file.grep` | — (always allowed) |
| `file.write`, `file.delete` | `allow_file_write` |
| `exec.run` | `allow_exec` |
| `web.fetch` | `allow_web_fetch` |
| `browser.open`, `browser.navigate`, `browser.snapshot` | `allow_browser` |
| `browser.action` | `allow_browser` |
| `device.mcp_call` | — (the device's own MCP policy governs) |

### Phase 3 P3-PR3 additive extension (frozen contract preserved)

`device_rpc_v4` is extended **additively only** — every pre-existing
definition (enums, branches, models) is untouched:

- `browser.action` — the generic co-browser op: one closed branch with an
  `action` discriminator (`open` / `navigate` / `snapshot` / `click` / `type`
  / `press` / `scroll` / `screenshot` / `tabs.list` / `tabs.open` /
  `tabs.close` / `wait`) plus per-action parameters (`url`, `x`, `y`, `text`,
  `key`, `deltaX`, `deltaY`, `ms`, `tabId`). Answered by the Electron
  co-browser over CDP (`webContents.debugger`) — zero system permissions,
  never steals the physical mouse.
- `device.mcp_call` — invokes a tool of an MCP server mounted **on the
  device** (`{tool, arguments?}`); this is how the cloud Agent reaches
  third-party MCP servers and the native desktop tools through `target_device`
  routing.

### Desktop Control additive extension v1 (frozen contract preserved)

`schema/desktop_control_ext_v1.schema.json` defines the 7 native desktop tools
that ride the existing v4 `device.mcp_call` op (no change to `device_rpc_v4`):
`desktop_screen_capture`, `desktop_input_elements` (`allow_screen`), and
`desktop_input_click`, `desktop_input_scroll`, `desktop_input_type`,
`desktop_input_hotkey`, `desktop_fast_action` (`allow_input`). Standard error
codes: `paused_for_fullscreen_game`, `paused_by_human`, `capability_disabled`,
`confirmation_required`, `confirmation_denied`, `adapter_unavailable`.

## Per-op payload contracts

- `file.list` — in: `{path?}` (`""`/missing/`"/"` all normalize to `"."`);
  out: `{entries: [{path, is_dir, size, modified_at}]}`.
- `file.read` — in: `{path, offset?, limit?}` (0-indexed lines; `limit: 0`
  omits pagination fields); out: `{file_data?: {content, encoding},
  start_line?, end_line?, total_lines?, next_offset?, no_lines_requested?}`
  (1-indexed lines — deepagents protocol semantics).
- `file.write` — in: `{path, content}`; out: `{path, error?}`.
- `file.delete` — in: `{path}`; out: `{path, error?}`.
- `file.glob` — in: `{pattern, path?}`; out: `{matches: [{path, size, modified_at}], truncated}`.
- `file.grep` — in: `{pattern, path?, glob?, max_count?, ignore_case?}`;
  out: `{matches: [{path, line, text}], truncated}`.
- `exec.run` — in: `{command, timeout?}`; out: `{output, exit_code, truncated}`.
- `web.fetch` — in: `{url}` (gated by `allow_web_fetch`; full client lands
  with the channels PR).
- `browser.*` — declared slots gated by `allow_browser` (Phase 3).

## Path normalization iron law

Every path that reaches a device or workspace funnels through
`normalize_relative_path` (server) / the device's own resolver: `""`, `None`,
`"/"` and `"."` all mean the root `"."`. v1's classic empty-path 500 is
structurally impossible on any v2 surface.