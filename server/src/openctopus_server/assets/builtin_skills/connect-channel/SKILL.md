---
name: connect-channel
description: Configure shared Discord, Telegram, or Slack bots, link user chat identities, and bind resources to group chats
always_on: false
---
# Connect an external channel

OpenOctopus uses **one shared organization bot per platform** (**Discord**, **Telegram**, and **Slack**), managed by deployment administrators in **Admin -> Channels**, while individual team members link their own chat accounts in **Channels** and collaborate in shared groups and personal DMs.

## Administrator bot setup

An administrator enters the shared bot credentials in **Admin -> Channels** (`/admin/channels`):
- **Discord**: Bot Token (plus optional OAuth Client ID / Client Secret for one-click account linking). Enable **Message Content Intent** and grant **View Channels**, **Read Message History**, **Send Messages**, **Send Messages in Threads**, and **Attach Files**.
- **Telegram**: Bot Token from `@BotFather` (uses HTTP Long Polling; no public webhook required). Note that Telegram bots do not use OAuth — members link via the one-time `/link` DM flow.
- **Slack**: Bot Token (`xoxb-...`) and Socket Mode App-Level Token (`xapp-...`) with `connections:write` (plus optional OpenID Connect OAuth Client ID / Client Secret).

Saving uses administrator-only `PATCH /api/channels/{channel}` (`DELETE /api/channels/{channel}` removes it; `GET /api/channels` inspects configured status). Do not request secrets in conversation.

## Link your chat identity

Team members link their Discord, Telegram, or Slack account to OpenOctopus so `@OvO` knows who is invoking it:
- **OAuth (when configured on Discord or Slack)**: Click **Connect Discord / Slack via OAuth** in **Channels** or **Account** (`/api/channels/{channel}/oauth/start`), or click **Continue with Discord / Slack** on `/login` or `/register`.
- **One-time `/link` flow**: Message `@OvO` in a DM on Discord, Telegram, or Slack to receive a time-limited `/link?token=...` URL, then confirm it while signed in (`/api/identities/claim`).

Manage or remove linked accounts in **Channels** or **Account** (`GET /api/me/identities`, `DELETE /api/me/identities/{platform}`). Unlinked participants in shared groups cannot trigger `@OvO` actions or access personal resources.

## Shared group bindings and resource scope

Members or administrators can bind shared groups in **Channels** (`POST /api/channel-bindings`) and grant shared Workspaces or devices to specific channel bindings or users with `viewer` or `editor` roles:
- Every group chat shares one conversation timeline anchored to that channel binding.
- **By default in a shared group**, `@OvO` sees only shared resources granted to that channel—never callers' personal devices, personal Workspaces, or personal MCP connections.
- Each member can enable **Allow @OvO to access my personal resources in this group** per session in the browser (`PUT /api/sessions/{session_id}/settings`), allowing `@OvO` to temporarily use that caller's personal tools only when that caller invokes `@OvO`. Raw tool outputs from personal resources remain hidden or fenced from other participants' turns.

When an Agent conversation lacks permission to mutate channel settings, prepare clear UI instructions for the user or administrator instead of claiming changes took effect.
