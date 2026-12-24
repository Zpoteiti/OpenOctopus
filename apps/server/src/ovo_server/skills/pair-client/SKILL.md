---
name: pair-client
description: Pair the OpenOctopus Desktop app or a headless CLI device, set its permissions, and share it with teammates. Use when connecting a new device body.
---

# Pair a Client Device

OpenOctopus devices (Desktop app, headless CLI) act as "bodies" for the cloud
brain. Pairing follows PAT discipline: short-lived, single-use codes.

## Pairing flow

1. Tell the user to open the **Devices** page (`/devices`) to download the Desktop GUI installer (Windows `.exe`, Linux `.AppImage`/`.deb`, macOS `.dmg`) or headless Linux CLI and create a pairing code.
   The code is **single-use and expires after 10 minutes**; the plaintext is
   shown exactly once (only its hash is stored). The user reads it from the UI —
   the agent never needs to see or handle it.
2. The user starts the Desktop/CLI client and enters the code. The device
   registers as owned by the user who created the code, and receives a persistent
   credential token so restarts resume the same device record (no duplicates).
3. Verify with `ovo_list_self_config(kind="devices")` (read-only): id, name,
   effective role, allow_exec, allow_file_write.

## Device permissions

Capabilities are toggled per device in Settings and enforced on every RPC:

- `allow_exec` — shell command execution on the device.
- `allow_file_write` — file write/delete on the device.
- `allow_web_fetch` / `allow_browser` — device-side web access.

Denied operations are audited, not silently ignored. Recommend the minimum set
the user actually needs; exec and file-write are the powerful ones.

## Sharing — 3 tiers

Roles rank `viewer` < `editor` < `owner`:

- **viewer** — read-only access to the device.
- **editor** — can use the device within its granted capabilities.
- **owner** — full control, including ownership transfer (owner-only, done in
  Settings -> Devices).

First unlock sharing tools with `ovo_load_tool_group(group="sharing")`.
To share with another user, call `ovo_share_device(device="<name or id>",
target_user_email="...", role="viewer"|"editor")`. It is **approval-gated
(HITL)**: state the device, recipient, and role before calling, and wait for the
user's approval. The tool grants `viewer` or `editor` on devices the invoker
owns; ownership transfer stays in the UI.

## Notes

- A device is private to its home team by default; cross-team access needs an
  explicit grant.
- A device counts as online only while its liveness signal is fresh; offline
  devices are skipped by routing, so ask the user to keep the client running.
