---
name: connect-mcp
description: Connect MCP servers (personal remote or org-shared) via HTTP or SSE. Use when the user wants to add or change MCP tool sources.
---

# Connect an MCP Server

Help the user register an MCP server so its tools become available to the agent.

## Red line — secrets never enter chat

NEVER ask the user to paste API keys or bearer tokens into the conversation.
Call `ovo_prepare_secret_form` (e.g. `target="mcp"`) to point them at the secure
UI form, or direct them to **Settings -> MCP**. Stored credentials are
AES-256-GCM encrypted; reads expose only `credentials_set` / masked forms.

## Choose the tier

- `personal_remote` — per-user remote MCP. Speaker-isolated: in a group chat
  only the speaking user's personal servers are mounted for that turn, so
  speakers never see each other's credentials or tools. Members manage their own.
- `server` — org-shared, managed by Admins, available to every team member.
- `device` — MCP surface backed by a paired device over the NATS RPC bridge
  (requires transport `device` + a `device_id`; a separate concern from remote).

## Transport — HTTP or SSE only

The server is stateless and horizontally scalable, so **stdio is forbidden**:
the API rejects it with `stdio_transport_forbidden` (422). Allowed remote
transports are `http` (streamable HTTP) and `sse` (legacy server-sent events).
URLs pass an SSRF guard: private, loopback, link-local and CGNAT addresses are
blocked by default (self-hosted deployments may opt in with
`OVO_MCP_ALLOW_PRIVATE_URLS=1`).

## Auth mode

- `static` — shared auth headers / API key, entered once in the secure form.
- `oauth` — per-user OAuth: each member completes a PKCE browser authorization;
  client info and tokens are stored encrypted per user. Prefer OAuth when the
  provider supports it and access should be per-user.

## Steps

1. Inspect current servers (read-only): `ovo_list_self_config(kind="mcp")`
   shows name, tier, transport, auth_mode, url, enabled.
2. Ask the user for: name, tier (`personal_remote`, or `server` — org tier
   needs an Admin), URL, transport (`http` or `sse`), and auth mode.
3. Route all secret entry through `ovo_prepare_secret_form` / Settings -> MCP;
   never accept key values in chat.
4. For `oauth` servers, tell each user to complete the browser authorization
   from the MCP settings page before expecting tools to work.
5. Confirm the server is `enabled: true`; its tools mount on the next agent turn
   (personal servers only for the speaking user).
