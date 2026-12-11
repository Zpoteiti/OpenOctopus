---
name: pair-client
description: Pair a user-owned computer with the Server and verify the Client connection
always_on: false
---
# Pair an OpenOctopus Client

Guide the user through **Devices → Add device**. Creating a device returns a one-time `openoctopus_dev_...` token; the user should copy it directly into the Client's connection settings dialog. Do not paste a real token into conversation, source files, or a skill.

On a desktop computer, install the native tray Client for its operating system (a `.deb` on Linux x64, the per-user `.exe` installer on Windows x64, or the `.dmg` on macOS). Open its tray menu, choose **连接设置** (connection settings), enter the Server URL and the issued token, and click **保存并连接**. The tray stores the token in the operating system credential store; it is never kept in a configuration file, environment variable, or log. Running from source requires Python 3.12 and the repository's Client installation instructions.

On a headless Linux server without X11/Wayland, install the zero-Qt headless package (`openoctopus-client-headless_<version>_amd64.deb` or `openoctopus-client-headless-<version>-linux-x64.tar.gz`). Configure it with `openoctopus-client-headless configure --server-url <URL> --token-stdin` (which writes a `0600` config file) and start it with `openoctopus-client-headless run` or a systemd unit from `openoctopus-client-headless print-systemd`. Headless clients support static/unauthenticated Device MCP, while browser OAuth requires the desktop tray.

Verify **Devices** reports the device online (the tray menu shows 状态：在线) and that the tray's status stays stable for a minute. A registered entry alone does not establish a live connection. Use an available file tool against the exact advertised device name for a small read/list check. Device tools require ownership and a live connection; Server tools cannot execute host commands.

The paired computer uses the Workspace path and policies configured for that device on the Server. A leading `~` expands against the Client user's home directory. Client exec and MCP run with the host user's privileges; the Workspace restriction is not an operating-system sandbox. Explain that boundary before the user chooses the policy.

If the token was lost, use **Regenerate Token**, then paste the new value into the tray's connection settings and save; rotation invalidates the old token and disconnects the Client. Deleting the device also revokes access. Account/device setup uses the browser UI or authenticated `/api/devices` routes. This guide adds no device-management tool to the Agent; prepare instructions for the user when configuration tools are unavailable.
