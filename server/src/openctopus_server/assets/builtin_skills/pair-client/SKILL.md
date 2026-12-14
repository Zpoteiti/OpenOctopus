---
name: pair-client
description: Pair a user-owned computer with the Server via one-line install/pairing or token setup, and verify the Client connection
always_on: false
---
# Pair an OpenOctopus Client

Guide the user through **Devices → Add device** (or the **Quick pair** panel on an existing device's detail page). Creating a device returns both:

- a **10-minute one-time pairing code** and ready-to-run one-line install/pair commands (`POST /api/devices/{name}/pairing-codes`, exchanged once at `POST /api/devices/pair`); and
- a persistent fallback `openoctopus_dev_...` device token shown once.

Do not paste a real pairing code or device token into conversation, source files, or a skill.

## Recommended one-line install and pairing

1. In **Devices**, copy the one-line command for the target machine:
   - **Linux / macOS**: `curl -fsSL <SERVER>/install.sh | bash -s -- --server <SERVER> --pair-code <code>`
   - **Windows PowerShell**: `& ([scriptblock]::Create((irm '<SERVER>/install.ps1'))) -Server '<SERVER>' -PairCode '<code>'`
2. On Linux, `/install.sh` auto-detects whether a graphical desktop (X11/Wayland) is running and chooses the Debian/RPM package or portable tarball (`openoctopus-client-<version>-linux-x64.tar.gz` for the desktop tray, or the zero-Qt `openoctopus-client-headless` package/tarball on headless servers), then runs `openoctopus-client pair` / `openoctopus-client-headless pair` to exchange the pairing code for a persistent device token.

## Manual token pairing (fallback)

- **Desktop tray (Linux, macOS, Windows)**: Open the tray menu, choose **连接设置** (connection settings), enter the Server URL and `openoctopus_dev_...` token, and click **保存并连接**. The tray stores the token in the operating system credential store rather than a config file, environment variable, or log.
- **Headless Linux server**: Configure with `openoctopus-client-headless configure --server-url <URL> --token-stdin` (writes a `0600` config file) and start with `openoctopus-client-headless run` or `openoctopus-client-headless print-systemd`. Headless clients support static/unauthenticated Device MCP, while browser OAuth requires the desktop tray.

## Verification, boundaries, and sharing

Verify **Devices** reports the device online (and the tray shows 状态：在线) before running file checks against the exact device name. A leading `~` in `workspace_path` expands against the Client user's home directory. Client exec and Device MCP run with the host user's privileges; `restrict_to_workspace` is an application path guardrail, not an OS sandbox.

Devices support owner-managed user and channel grants (`POST/PUT/DELETE /api/devices/{device_id}/grants`, ownership transfer via `POST /api/devices/{device_id}/transfer`):
- `owner`: full access, token regeneration (**Regenerate Token**), deletion, security settings, and grant management.
- `editor`: can read/write files, execute shell commands, and manage/use Device MCP.
- `viewer`: read-only access inside the device workspace path; cannot execute shell commands or invoke third-party Device MCP tools.

This guide adds no device-management tool to the Agent; prepare UI or API steps for the user when configuration tools are unavailable.
