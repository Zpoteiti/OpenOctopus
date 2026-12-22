---
name: connect-mcp
description: Connect MCP servers (personal remote or org-shared) via HTTP or SSE. Use when the user wants to add or change MCP tool sources.
---

# Connect an MCP Server

Help the user register an MCP server so its tools become available to the agent.

## Red line — secrets never enter chat

NEVER ask the user to paste API keys or bearer tokens into the conversation.
For `auth_mode="bearer"`, `ovo_configure_mcp` creates the server shell without
credentials and returns the secure UI URL so the user can enter the token
directly in the form (or call `ovo_prepare_secret_form` with `target="mcp"` or
`target="org_mcp"`). Stored credentials are AES-256-GCM encrypted; reads expose
only `credentials_set` / masked forms.

## Choose the tier

- `personal` (`personal_remote`) — per-user remote MCP in personal space.
  Speaker-isolated: in a group chat only the speaking user's personal servers
  are mounted for that turn. Managed in **MCP & Skills**.
- `org` (`server`) — org-shared, managed by Admins/Owners, automatically
  available to every member across their personal `OvO` thread and org chats.
  Managed in **Organizations → Shared MCP**.
- `device` — MCP surface backed by a paired device over the NATS RPC bridge
  (requires a paired device; full local `stdio` / loopback OAuth lands with
  Step 8). Managed in **MCP & Skills**.

## Transport — HTTP or SSE only

The server is stateless and horizontally scalable, so **stdio is forbidden**:
the API and `ovo_configure_mcp` reject it with `stdio_transport_forbidden`.
Allowed remote transports are `http` (streamable HTTP) and `sse` (legacy
server-sent events). URLs pass an SSRF guard: private, loopback, link-local
and CGNAT addresses are blocked by default (self-hosted deployments may opt in
with `OVO_MCP_ALLOW_PRIVATE_URLS=1`).

## Auth mode

- `none` — public/unauthenticated remote MCP; ready immediately after approval.
- `oauth` — per-user OAuth 2.1 PKCE + DCR: `ovo_configure_mcp` auto-calls
  `start_oauth_flow` and returns an `authorization_url` for the user to open
  in their browser.
- `bearer` — static bearer token: `ovo_configure_mcp` triggers a HITL card
  with a password field for `bearer_token` (encrypted in memory, never entering
  chat context). If left blank, it registers the shell and returns the secure UI
  link (**MCP & Skills** or **Organizations → Shared MCP**) to fill it later.

## Self-management tools (progressive disclosure + HITL-gated writes)

0. `ovo_load_tool_group(group="mcp")` — unlock MCP self-management tools first.
1. `ovo_list_self_config(kind="mcp")` — read-only list across personal space
   and all joined orgs (shows `id`, `team_id`, `org_name`, `name`, `tier`,
   `transport`, `auth_mode`, `url`, `device_id`, `credentials_set`, `enabled`).
2. `ovo_configure_mcp(name, scope, url, transport, auth_mode, device, org)` —
   HITL-gated creation for `scope="personal"`, `"device"`, or `"org"` (org
   admin/owner required for `org`).
3. `ovo_manage_mcp(server, action)` — HITL-gated `enable`, `disable`, or
   `delete` by server ID or name (org admin/owner required for `server` /
   `device` tiers).

## Steps

1. Call `ovo_load_tool_group(group="mcp")`, then inspect current servers (read-only): `ovo_list_self_config(kind="mcp")`.
2. Confirm with the user: name, scope (`personal`, `device`, or `org`), and
   for remote scopes: URL, transport (`http` or `sse`), and auth mode
   (`none`, `oauth`, or `bearer`).
3. Call `ovo_configure_mcp(...)` (triggers HITL approval). Never accept secret
   tokens in chat.
4. For `oauth`, share the returned `authorization_url` so the user can finish
   browser sign-in. For `bearer`, share the returned `settings_url`.
5. Confirm `enabled: true`; tools mount on the next agent turn (personal
   servers stay speaker-isolated).
