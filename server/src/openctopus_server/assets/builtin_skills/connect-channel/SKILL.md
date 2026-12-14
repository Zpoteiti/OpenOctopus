---
name: connect-channel
description: Configure shared Discord or DingTalk bots, link user chat identities, and bind resources to group chats
always_on: false
---
# Connect an external channel

OpenOctopus uses **one shared organization bot per platform** (currently Discord and DingTalk), managed by deployment administrators in **Channels**, while individual team members link their own chat accounts and collaborate in shared groups and personal DMs.

## Administrator bot setup

An administrator enters the shared bot credentials directly in **Channels**:
- **Discord**: Bot Token (plus optional OAuth Client ID / Client Secret for one-click account linking). Enable **Message Content Intent** and grant **View Channels**, **Read Message History**, **Send Messages**, **Send Messages in Threads**, and **Attach Files**.
- **DingTalk**: Client ID and Client Secret (plus optional OAuth Client ID / Client Secret) using Stream mode.

Saving uses authenticated `PATCH /api/channels/{channel}` (`DELETE /api/channels/{channel}` removes it; `GET /api/channels` inspects configured status). Do not request secrets in conversation.

## Link your chat identity

Team members link their Discord or DingTalk account to OpenOctopus so `@OvO` knows who is invoking it:
- **OAuth (when configured)**: Click **Connect Discord / DingTalk** in **Account** or **Channels** (`/api/channels/{channel}/oauth/start`).
- **One-time `/link` flow**: Message `@OvO` in Discord/DingTalk to receive a time-limited `/link?token=...` URL, then confirm it while signed in (`/api/identities/claim`).

Manage or remove linked accounts in **Account** (`GET /api/me/identities`, `DELETE /api/me/identities/{platform}`). Unlinked participants in shared groups cannot trigger `@OvO` actions or access personal resources.

## Shared group bindings and resource scope

Administrators bind shared groups via **Channels** (`POST /api/channel-bindings`) and grant shared Workspaces or devices to specific channel bindings or users with `viewer` or `editor` roles:
- Every group chat shares one conversation timeline anchored to that channel binding.
- **By default in a shared group**, `@OvO` sees only shared resources granted to that channel—never callers' personal devices, personal Workspaces, or personal MCP connections.
- Each member can enable **Allow @OvO to access my personal resources in this group** per session in the browser (`PUT /api/sessions/{session_id}/settings`), allowing `@OvO` to temporarily use that caller's personal tools only when that caller invokes `@OvO`. Raw tool outputs from personal resources remain hidden or fenced from other participants' turns.

When an Agent conversation lacks permission to mutate channel settings, prepare clear UI instructions for the user or administrator instead of claiming changes took effect.
