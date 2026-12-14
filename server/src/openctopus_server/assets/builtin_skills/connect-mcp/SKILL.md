---
name: connect-mcp
description: Configure Device MCP or administrator-installed Server MCP connections in the Connections UI
always_on: false
---
# Connect an MCP service

First establish where the service should run:
- **Server MCP**: Installed by an administrator under **Connections → Server** (`/admin/mcp`, authenticated `/api/mcp/connections`), available across users. Each conversation owns its own runtime connection (idle timeout 10 minutes). Server MCP supports both **per-user OAuth/PKCE or personal static credentials** (each user signs in under **Connections**) and optional **shared service accounts** configured by the administrator.
- **Device MCP**: Installed on a paired Client under **Devices → Manage Device MCP** (`/devices/:name/mcp` or **Connections** filtered to a device). Device `owner` and `editor` roles can manage and invoke Device MCP tools (`viewer` cannot call third-party Device MCP tools). Server MCP names reserve matching names over Device MCP.

Supported transports are `stdio`, `streamable_http`, and `sse`. For `stdio`, supply the executable, arguments, optional working directory, and explicit environment variables; for remote HTTP/SSE services, configure HTTPS URLs, headers, OAuth scopes, or static credentials directly in the UI fields—never ask users to paste secrets in chat or personal skill files.

Adding or editing a connection runs real `initialize`/discovery validation and checks authorization state (OAuth/PKCE browser sign-in or static credential check) via `/api/mcp/connections/{id}/check`. Large MCP catalogs are progressively disclosed to `@OvO` through `mcp_search` and `mcp_load`, so inspect or load tools as needed rather than assuming every schema is pre-loaded. Device OAuth tokens remain in the Client OS credential store (headless Linux Clients support static/unauthenticated connections).

This skill grants no new MCP configuration tools. When authorized configuration tools are unavailable, prepare accurate settings and guide the user through **Connections** or `/api/mcp/connections`.
