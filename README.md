# OpenOctopus

**Chat with `@OvO` in WeChat, WeCom, Discord, or Slack — and let it work on your own Linux, macOS, and Windows computers. When they are off, `@OvO` keeps working in your always-on cloud workspace.**

OpenOctopus is one self-hosted agent server that connects the chat apps your team already uses, the computers you actually own, and a durable cloud Workspace that survives reboots.

![OpenOctopus connects browser and team/personal messaging channels with paired Linux, Windows, and macOS clients.](docs/images/openoctopus-architecture.png)

> OpenOctopus is an alpha/demo release. Its Client can run commands and local MCP services with the permissions of your operating-system user. Read [Security and current boundaries](#security-and-current-boundaries) before exposing a Server or pairing a computer.

## Why OpenOctopus

| | Cloud-only chat agent | Local single-machine agent | **OpenOctopus** |
|---|---|---|---|
| Where you talk to it | Its own web/app | A terminal on one machine | **WeChat / WeCom / Discord / Slack / browser** |
| What it can touch | Cloud files and APIs | One computer | **Many paired computers + cloud Workspace + remote MCP** |
| When your computer sleeps | n/a | Agent stops | **Cloud Workspace, Cron, Heartbeat, and personal Remote MCP keep running** |
| Team use | Shared account, shared data | Not designed for it | **`Owner` / `Editor` / `Viewer` isolation; each member authorizes their own accounts** |

## Three “aha” moments

### 1. Direct your home computer from a WeChat group

Send `@OvO check the Nginx log on my home box and tail the last 50 lines` from your phone. OvO routes the turn to the paired Linux/Windows machine, runs the command there, and replies in the same chat. No VPN, no SSH client, no port forwarding.

### 2. Laptop closed, OvO still working

Close the lid. The cloud Workspace stays online: scheduled Cron jobs still fire, Heartbeat still checks active tasks, Dream still consolidates memory, and personal Remote MCP servers (Gmail, Composio, GitHub, …) remain reachable because they run in the Server — not on your laptop.

### 3. Add OvO to a team group without leaking anyone’s accounts

Invite `@OvO` to a Discord or Slack channel. Every member signs in with their **own** OAuth grants, and shared Workspaces/devices are granted per role. `Viewer` can read but not execute; `Editor` can work on granted files; nobody can reach another member’s personal devices or credentials.

## Try it

### Join the public beta

1. Open **<https://openoctopus.yzzyc.workers.dev>** and create an account.
2. Configure the LLM Provider once as the administrator (or ask your admin).
3. Open **Devices → Add device**, then run the one-line installer on the computer you want OvO to use:

   ```bash
   # Linux / macOS
   curl -fsSL https://openoctopus.yzzyc.workers.dev/install.sh | sh
   ```

   ```powershell
   # Windows PowerShell
   irm https://openoctopus.yzzyc.workers.dev/install.ps1 | iex
   ```

4. Pair the device, then message `@OvO` from the browser or any connected chat app.

### Self-host with Docker

```bash
git clone https://github.com/Zpoteiti/OpenOctopus.git
cd OpenOctopus
cp .env.example .env   # replace every replace-with-... secret
docker compose --env-file .env up -d --wait
curl --fail http://127.0.0.1:8080/health
```

Full provider, channel, HTTPS, and client instructions are below. Pin production deployments behind TLS and set `OPENOCTOPUS_COOKIE_SECURE=true`.

## See it in action

### Server Workspace

Browse the Server Workspace alongside paired Clients, then manage files and agent instructions in one place.

![OpenOctopus Workspace with personal files and an online paired Client.](docs/images/openoctopus-workspace.jpg)

### Paired Clients

Pair a computer once, see whether it is online, and route the Agent to its Workspace, commands, and MCP services.

![OpenOctopus Devices page showing an online paired Linux devbox.](docs/images/openoctopus-devices.jpg)

### External Channels

Connect shared organization bots (Discord, Telegram, Slack, WeCom) or scan a Personal WeChat iLink QR code in **Channels** so external chats flow into the same durable agent runtime as the browser.

![OpenOctopus Channels page for organization and personal channel configuration.](docs/images/openoctopus-channels.jpg)

<!-- Demo video slot: record the three 30-second scripts in docs/demo-playbook.md and embed the exported GIF/MP4 here. -->

## What it does

- Serves a desktop- and mobile-responsive browser UI and API from the same Docker image.
- Stores durable users, conversations, configuration, MCP catalogs, and per-user LLM telemetry in PostgreSQL, with Server Workspace files in RustFS.
- Provides personal and role-controlled shared Workspaces, file management, browser attachments, and transfers between the Server and paired computers.
- Grants fine-grained **Owner / Editor / Viewer** permissions across devices and shared Workspaces for both individual users and channel group bindings (`viewer` is strictly read-only for files and cannot execute shell commands or third-party MCP tools).
- Routes file tools and `web_fetch` to the Server or an authorized Client, provides optional native `web_search` via SearXNG, and runs pipe commands and line-oriented PTY/ConPTY sessions on paired Clients.
- Connects admin-managed organization Server MCP (`stdio`, Streamable HTTP, or SSE), **user-owned Personal Remote Server MCP** (HTTP/SSE with zero-config OAuth DCR or one-step static credentials, without needing an online device), and per-device MCP, with progressive tool discovery (`search_mcp_tools` / `load_mcp_tools(server=...)`), `@capability` Chat autocomplete and Turn-1 preloading, personal OAuth/PKCE or shared service accounts, and OS keyring storage for Device OAuth tokens.
- Connects **shared organization bots (Discord, Telegram, Slack, WeCom / 企业微信 `@OvO`)** to team group chats and DMs (via OAuth or `/link` account binding and per-session personal resource controls), plus **Personal WeChat (`wechat` via iLink QR scan)** isolated per user.
- Uses native Pydantic AI Providers for **Anthropic Messages** and **OpenAI-compatible Chat Completions**, running the Pydantic AI Harness with a pure-async PostgreSQL durable coordinator for main and background child agents and 4-tier context compaction.
- Ships six read-only built-in skill guides (`/builtin/skills/`), available to every agent and in Workspace.
- Tracks per-user **Token Usage & Activity** (`/usage` KPIs, Daily heatmap, Weekly/Cumulative charts, and tool/reasoning insights; 7-day rolling totals and per-user drill-down in **Admin → Users**).
- Runs scheduled Cron jobs, primary-LLM-gated Heartbeat checks, and Dream memory consolidation (with change history and undo in Automations) for both personal users and shared channels.
- Supports **email verification and password reset** when an SMTP or Resend provider is configured; the default `none` provider keeps self-hosted instances zero-config.

New accounts receive an editable `SOUL.md` file in their personal Workspace.
The Memory page edits the same versioned PostgreSQL notes used by agents and Dream.
Administrators can configure the default SOUL, Provider, Workspace quotas, per-user usage inspection, Server Web Fetch policy, shared channels, Server MCP installations, and email delivery from the UI.

## Architecture

```text
Browser
  | REST + best-effort NDJSON stream
  v
OpenOctopus Server (one pure-async ASGI orchestrator)
  |-- PostgreSQL (single unified asyncpg pool): users, conversations, configuration, MCP catalogs, durable turn/automation state, token usage telemetry
  |-- RustFS (pure-async httpx + SigV4 S3 client): Server Workspaces, attachments, and ephemeral device-bridge staging
  |-- Isolated Converter Sidecar (HTTP): PDF/Office/HTML extraction (MarkItDown / pypdf) outside the orchestrator process
  |-- Native Web Search (SearXNG HTTP): optional web_search with fair admission, singleflight, TTL cache, and Admin UI toggle
  |-- Pydantic AI Harness + native Anthropic/OpenAI Providers + 4-tier compaction + PG crash recovery
  |-- Structured primary-LLM boolean classifier for Heartbeat Phase 1 and Dream
  |-- Shared Discord Gateway + REST adapter (@OvO)
  |-- Shared Telegram long-polling & Slack Socket Mode adapters (@OvO)
  |-- Shared WeCom (企业微信) AI Bot pure-async WebSocket adapter (@OvO)
  |-- Personal WeChat (微信 iLink) per-user pure-async long-polling manager + QR login
  |-- Identity-pooled organization & user-isolated Personal Remote Server MCP services with per-user OAuth/DCR isolation
  `-- Protocol v3 JSON-only WebSocket control plane + HTTP streaming data plane (/api/device-transfers/{ticket})
        `-- OpenOctopus Client (Desktop Tray & Headless CLI)
              |-- local file tools and HTTP-streaming transfers
              |-- exec: pipes + POSIX PTY / Windows ConPTY
              |-- Client web_fetch
              `-- Device MCP runtimes
```

The Server does not run Client shell commands. Device MCP and Client tools run
on the paired computer. Admins install Server MCP once for all users. Each
user authorizes their own account; administrators can explicitly select a shared
service account. Ready Server MCP transports are identity-pooled by
`(server, config, credential_owner)` with per-session OAuth isolation so
concurrent conversations reuse healthy connections without leaking credentials.
Idle clients are retained for up to 10 minutes, subject to process-wide client
and stdio limits. Server `stdio` services run as child processes with the Server
OS user's permissions; HTTP/SSE clients connect to their configured remote
endpoints.

## Full Docker quickstart

Requirements: Git, Docker, Docker Compose v2, and `curl`.

```bash
git clone https://github.com/Zpoteiti/OpenOctopus.git
cd OpenOctopus
cp .env.example .env
```

Edit `.env` and replace every `replace-with-...` value. In particular, use
independent long random values for the PostgreSQL password, RustFS secret,
JWT signing secret, and administrator registration token.

```bash
docker compose --env-file .env pull
docker compose --env-file .env up -d --wait
curl --fail http://127.0.0.1:8080/health
```

Compose starts PostgreSQL, RustFS, the isolated document/HTML Converter sidecar,
and OpenOctopus, creates the RustFS bucket, bootstraps the database schema, and
preserves both data stores in named volumes. It listens on `127.0.0.1:8080` by default.

Open <http://127.0.0.1:8080/register>. Register the first administrator with
the value of `OPENOCTOPUS_ADMIN_TOKEN` from `.env`. The same token can create
additional administrators; omit it to create a regular member.

### Configure the LLM Provider

Sign in as an administrator, open **Admin settings**, and configure:

- **API base URL**: the unversioned origin, such as
  `https://api.siliconflow.cn` — do not append `/v1`;
- **API key**;
- **Model**, such as `Qwen/Qwen3.5-4B`;
- the model context window and desired output/compaction limits.

Before saving, OpenOctopus calls `GET {base_url}/v1/models` and verifies that
the configured model exists. Chat uses either **Anthropic Messages** (`/v1/messages`)
or **OpenAI-compatible Chat Completions** (`/v1/chat/completions`), selected in
**Admin settings**. A Provider running on the Docker host must be addressed by an
address reachable from the Server container; `localhost` inside the container
refers to the container itself.

The administrator owns this shared Provider configuration and API key, and
therefore bears Provider usage and cost for browser, channel, Cron, Heartbeat, and
Dream turns across the deployment. Every account can monitor its own consumption
under **Usage** (`/usage`), and administrators can view 7-day rolling totals and
per-user activity heatmaps under **Admin → Users** (`/admin/users`).

### Stop or remove the stack

Stop containers while preserving data:

```bash
docker compose --env-file .env down
```

Delete containers and all local PostgreSQL/RustFS data:

```bash
docker compose --env-file .env down --volumes
```

The second command is destructive.

To build the Server image from the current checkout instead of pulling it:

```bash
docker compose --env-file .env up -d --build --wait
```

## Pair a Client

### Option A: One-line install and pairing (recommended)

1. In the browser, open **Devices** and create a device (or open an existing
   device's detail page). OpenOctopus immediately issues a **10-minute one-time
   pairing code** and copyable one-line commands for Linux/macOS (`/install.sh`)
   and Windows PowerShell (`/install.ps1`).
2. Run the command on the target machine:
   - On Linux with a graphical desktop, the installer automatically chooses the
     desktop tray package (`.deb`/`.rpm`/portable `.tar.gz`); on headless Linux
     servers without X11/Wayland, it installs the zero-Qt `openoctopus-client-headless`
     package or tarball.
   - The installer then exchanges the one-time pairing code (`POST /api/devices/pair`)
     for a persistent device token and connects automatically.

### Option B: Manual installer & token setup

1. Download and run the installer for your platform from
   [GitHub Releases](https://github.com/Zpoteiti/OpenOctopus/releases) (a
   desktop `.deb` or portable `.tar.gz`, a zero-Qt headless Linux `.deb`/`.tar.gz`,
   a per-user Windows `.exe`, or a macOS `.dmg`), or run the Client from source.
2. For the desktop tray, open **连接设置** (connection settings), enter the
   Server address and the `openoctopus_dev_...` token, and click **保存并连接**.
   The token is kept in the operating system's credential store; the tray shows the
   live status (未配置 / 连接中 / 在线 / 重连中 / 已停止 / 需要处理).
3. For headless Linux servers without a GUI, run
   `openoctopus-client-headless configure --server-url <URL> --token-stdin` and
   then `openoctopus-client-headless run` (or generate a unit with
   `openoctopus-client-headless print-systemd`).

The Server address must be an HTTP(S) origin without a path, query, or
fragment. Use HTTPS/WSS for a remote Server. Configure the Client Workspace
path and share grants (`owner` / `editor` / `viewer`) in the Server web UI. See
[client/README.md](client/README.md) for installer names, source installation,
lifecycle, and Client policy details.

## `ovo` CLI

The `ovo` command-line tool is OpenOctopus's terminal control plane. It
authenticates with a Personal Access Token created in the web app under
**Account → API tokens & ovo CLI** (the raw token is shown once):

```bash
pip install ./client   # installs the openoctopus-client package and the `ovo` entry point
ovo auth login --url https://openoctopus.yzzyc.workers.dev --token ovo_pat_...
ovo status
ovo chat send "@ovo check my devices and summarize this week's spend"
```

Every subcommand supports `--json` for scripts and external agents:
`auth login/status/logout`, `status`, `devices list`, `plugins
catalog/list/enable/disable`, `skills list/get/push/delete`, `soul
get/set`, `cron list/create/delete`, `memory list/search`, `chat send`, and
`audit list`. Credentials live in `~/.config/openoctopus/ovo.json` (mode
`0600`); the `OVO_URL` and `OVO_TOKEN` environment variables override them.

## Connect External Channels

Administrators open **Admin → Channels** to configure organization-wide `@OvO`
bots:
- **Discord**: `Bot Token` (plus optional OAuth client credentials). Enable **Message Content Intent** and grant **View Channels**, **Read Message History**, **Send Messages**, **Send Messages in Threads**, and **Attach Files**.
- **Telegram**: `Bot Token`.
- **Slack**: `Bot Token` (`xoxb-`) and Socket Mode `App Token` (`xapp-`), plus optional OAuth client credentials.
- **WeCom (企业微信)**: AI Bot `Bot ID` and `Secret` (pure-async WebSocket long connection).

### Link accounts, Personal WeChat, and groups

- **Link user identity**: Individual team members connect their Discord, Telegram, Slack, or WeCom account in **Channels** (one-click OAuth when configured on Discord/Slack) or by messaging `@OvO` in the platform to obtain a one-time `/link?token=...` link.
- **Personal WeChat (iLink QR)**: Any user can connect their own personal WeChat directly from **Channels** by scanning an ephemeral iLink QR code (`POST /api/channels/wechat/personal/qr`). Connections, cursors, and chats are strictly isolated per user.
- **Shared group bindings**: Administrators bind group chats in **Channels**
  and grant shared Workspaces or devices (`viewer` or `editor`) to specific
  groups or users. Unlinked participants cannot invoke `@OvO` actions.
- **Personal resources in groups**: Group chats share a single conversation
  timeline. By default, `@OvO` can only access resources explicitly granted to
  that group; a linked member can enable per-session personal resource access
  in the web UI for their own invocations in that chat.

External channel history is visible in the browser as read-only history. The
Server persists a complete Agent reply before the platform adapter splits it
into bounded platform messages. Each platform action is issued at
most once and its outcome is stored; partial, failed, or unknown delivery is
not retried automatically. Send a new message in the original channel to start
a new Agent turn and try again.

## Security and current boundaries

- `restrict_to_workspace=true` confines OpenOctopus-resolved file paths and an
  exec session's initial working directory. It is an application path guard,
  not an operating-system sandbox, and it does not constrain shell commands,
  MCP, or networking.
- Exec, PTY/ConPTY, and Device MCP inherit the permissions of the user running
  the Client. Install and pair them only on computers you trust.
- Server and Client `web_fetch` have independent configurable denylists. Exec
  and MCP networking is open by design and can bypass those denylists.
- Server MCP grants and static Device credentials are encrypted in PostgreSQL
  using a separately configured key. Personal grants, catalogs and browser
  authorization attempts belong to their user. Device OAuth tokens stay in the
  native credential store. See [MCP connections](docs/MCP_CONNECTIONS.md). Remote
  MCP headers require an HTTPS endpoint; sending secret-bearing Device MCP
  configuration to a Client also requires WSS.
- Attachments from allow-listed non-owners are rejected before any byte
  download, so they cannot reach the owner's Workspace or Client. Attachments
  sent by the paired owner may enter the owner's Workspace as authorized data;
  they are not executed automatically and OpenOctopus does not claim antivirus
  scanning.
- The current Server uses one ASGI worker and process-local coordination. Do
  not run multiple workers or multiple Server replicas against one deployment.
- The release installers are unsigned, per-user, platform-native packages
  (`.deb`, per-user `.exe`, `.dmg`); they are not services, and they are not
  notarized or vendor-vetted.
- PTY/ConPTY targets line-oriented REPLs and simple prompts. Full-screen TUI
  applications and reliable secret/password entry are outside the current
  support boundary.
- Document conversion supports PDF, DOCX, XLSX, PPTX, and downloaded HTML. OCR,
  audio/video, archive recursion, and direct remote PDF/Office conversion are
  not enabled.
- `/health` checks PostgreSQL and RustFS. The Connections page shows the caller's
  authorization, availability and sanitized check errors.

For an Internet-facing deployment, keep OpenOctopus behind a TLS reverse proxy,
use HTTPS/WSS, and set `OPENOCTOPUS_COOKIE_SECURE=true` in a private copy of
`server/.env.example` selected through `OPENOCTOPUS_SERVER_ENV_FILE`.

## Development and verification

Python packages support Python 3.12–3.14. The frontend uses Node.js 24.
Install uv 0.13.0 for Python dependency management; each package has a checked-in
`uv.lock`. Use `--locked` to keep local verification on the same versions as CI.
See [Implementation ownership](docs/DEVELOPMENT.md) for module boundaries and
the lifecycle rules that refactors must preserve.

Frontend:

```bash
cd frontend
npm ci
npm run generate:api
npm run lint
npm run typecheck
npm test
npm run build
```

Run the Vite frontend against a Docker Server at `127.0.0.1:8080`:

```bash
cd frontend
npm run dev
```

Client:

```bash
cd client
uv sync --locked --python 3.12 --extra dev --extra build
. .venv/bin/activate
python -m ruff check .
python -m mypy --strict src tests
python -m pytest -q
python -m PyInstaller --noconfirm --clean openoctopus_client.spec
```

Server, with PostgreSQL, RustFS, and the configured bucket available:

```bash
cd server
cp .env.example .env
uv sync --locked --python 3.12 --extra dev
. .venv/bin/activate
ruff check .
mypy src
pytest -v
```

The Server development extra includes the source Client used by integration tests.
When changing dependencies, update the relevant lock with `uv lock --upgrade` and
repeat verification. CI and image builds export pinned requirements from these
locks; do not maintain a second requirements list by hand. TypeScript stays on
5.9 because the OpenAPI generator and lint tooling do not yet support TypeScript 7.

Frontend browser smoke tests additionally require Chromium, the Server test
dependencies, PostgreSQL, RustFS, and the configured bucket:

```bash
cd frontend
npx playwright install --with-deps chromium
npm run e2e
```

CI verifies the Server on Python 3.12 and 3.13, native Client tests, frozen
smokes, and installer packaging on Linux x64, macOS arm64/x64, and Windows
x64, the frontend unit and browser suites, and Linux amd64/arm64 Server
images.

## Reference

- [HTTP API](docs/API.yaml)
- [Agent tool catalog](docs/TOOLS.md)
- [Client guide](client/README.md)
- [Server environment reference](server/.env.example)
- [30-second demo playbook](docs/demo-playbook.md)

## License

[MIT](LICENSE)
