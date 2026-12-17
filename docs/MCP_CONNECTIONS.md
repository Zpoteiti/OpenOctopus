# MCP connections

Connections separates an installation (where and how an MCP server runs) from
an account grant (whose credentials and capabilities it uses). The Connections
page supports Server and Device installations, configuration, sign-in, checks,
enabling, disconnecting and deletion. Saving a definition does not authenticate
it or enable capabilities automatically.

## Ownership

- Administrators install Server connections. Personal authentication is the
  default: every user signs in separately and sees only their own discovery
  results. Installation privileges do not grant access to another user's tokens,
  catalogs, browser URLs or conversations.
  Administrators can see aggregate conversation-client counts for an installation.
- A Server installation may explicitly use a shared service account. Only an
  administrator changes that account; enabled capabilities are shared with users.
- Device connections belong to the device owner. Even an administrator cannot
  read or operate another user's Device connections through these endpoints.
- Runtime clients belong to a user and conversation; credentials also bind to
  the connection target and grant revision. Target, issuer, ownership, scope or
  application-credential changes invalidate previous grants and callbacks.
- A missing, expired or unavailable connection is omitted from that user's
  available capabilities. Other connections remain usable. Dispatch rechecks
  ownership and the current revisions before issuing a call and returning data.

## Server setup

Set `OPENOCTOPUS_MCP_SECRET_KEY` to a base64-encoded 32-byte random key. For example:

```sh
python -c 'import base64,secrets; print(base64.b64encode(secrets.token_bytes(32)).decode())'
```

Keep this key outside PostgreSQL and include it in private deployment backups.
AES-GCM binds stored secrets to their connection, target, owner and revision.
Changing or losing the key makes existing ciphertext unreadable; no automatic
key rotation or data migration is included. An empty key permits connections
that do not need to store secrets, but credential writes fail clearly.

Set `OPENOCTOPUS_MCP_OAUTH_CALLBACK_ORIGIN` to the browser-visible origin, such as
`https://octopus.example`. Register `/api/mcp/oauth/callback` under that origin
with providers that need a pre-registered client. HTTPS is required, with HTTP
permitted for loopback development. Use the same browser account for starting
and completing authorization. The callback cookie uses SameSite=Lax; callbacks
also validate the current user, one-time state, issuer and revisions.

For Compose, these two values are read from the root `.env`. For a source
Server, use `server/.env`. Run one Server process/ASGI worker as required by the
existing runtime. Restarting cancels incomplete browser authorization; already
stored grants survive restart. The PKCE verifier stays in the SDK's memory.

This development change bootstraps the new schema on an empty database. It does
not migrate an existing database or reset it automatically.

## Authentication and browser interaction

HTTP connections support OAuth Authorization Code + PKCE, protocol discovery,
SDK-supported client registration, pre-registered client ID/issuer/secret and
scopes. Static authentication accepts HTTP headers or declared stdio environment
variables. Credential updates explicitly select keep, replace or clear; secret
values are never read back in connection responses.

Device OAuth runs in the Client core with a one-time loopback callback. Tokens
and refresh metadata live in the OS credential store, keyed by Server, device,
owner, connection, target and grant revision. The tray asks before opening the
browser. The private core/GUI pipe carries the URL; WebSocket results contain
status and discovered capabilities, never OAuth tokens or browser URLs.

MCP servers can also request URL-mode browser interaction. Server requests appear
on the initiating user's Connections page; Device requests appear in its tray.
After completing a Server browser flow, select **Continue after browser sign-in**.
Form-mode secret collection is declined. Background startup never opens a browser.
Interactive waits have a ten-minute limit and pause the ordinary call deadline.

Checks discover tools, resources, resource templates and prompts using the
caller's grant. An administrator's personal catalog is never a substitute for
another user's discovery. Enabled capability selection intersects this catalog.
Expired tokens refresh serially per grant. Invalid refresh or resource-level
401 removes authorization and requires explicit sign-in; a tool is not replayed
as part of that recovery.

## Disconnect and trust boundary

Disconnect first removes local authorization/routing. When the provider
advertises a revocation endpoint, the credential owner attempts revocation.
The page distinguishes successful revocation, unsuccessful/unconfirmed remote
revocation, unsupported revocation and pending device cleanup. An offline Device
cannot acknowledge local deletion until it reconnects; Server routing is already
blocked. Deleting or changing a connection also fences old callbacks and clients.

Stdio home/cache directories are separate per grant and cleared when that
identity is invalidated. Admin-installed Server processes and owner-installed
Device processes retain their OS account's filesystem/network privileges. This
is not protection against a deliberately malicious installed executable.

## HTTP API

See [API.yaml](API.yaml) for request and response schemas.

| Action | Endpoint |
| --- | --- |
| List/create installations | `GET/POST /api/mcp/connections` |
| Read/edit/delete one installation | `GET/PUT/DELETE /api/mcp/connections/{id}` |
| Create/replace static credentials in one step | `POST`/`PUT /api/mcp/connections` with `credential_values` (static only) |
| Keep/replace/clear static credentials | `PUT /api/mcp/connections/{id}/credentials` |
| Start/cancel OAuth | `POST .../{id}/authorize`, `DELETE .../{id}/authorization` |
| Check capabilities | `POST .../{id}/check` |
| Disconnect account | `POST .../{id}/disconnect` |
| Read/respond to own browser attempt | `GET /api/mcp/authorizations/{id}`, `POST .../{id}/reply` |

Mutations carry the displayed connection revision. A stale revision returns a
conflict and requires a fresh read. All connection responses use `Cache-Control:
no-store` and `Referrer-Policy: no-referrer`. Application access logs strip callback
queries; configure an external proxy's access logging to do the same.

The bulk `/api/admin/server-mcp` endpoint and the `mcp_servers` field on Device
config PATCH are removed. Ordinary Device settings remain on the Device config
endpoint. Windows/macOS physical desktop and live external-provider acceptance
are tracked separately in the validation record.
