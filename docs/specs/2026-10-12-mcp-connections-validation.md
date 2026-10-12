# MCP connection management validation

Date: 2026-10-12. Branch: `codex/mcp-connections`, based on the unmerged tray
client `c13d9fd`. Package upgrades are recorded separately in
[package validation](2026-10-12-package-upgrade-validation.md).

## Implemented

- Stable connection IDs and revision-checked CRUD replace bulk MCP editing.
  Definitions, user/shared grants and browser attempts have separate lifetimes.
- Server OAuth/PKCE, registration/discovery, pre-registered applications, static
  credentials, serialized refresh, cancellation, disconnect and revocation.
- Device OAuth through the tray/core and a loopback callback. Tokens remain in
  the native credential store; authenticated WebSockets carry only status/catalog
  results. Static Device credentials and Server grants are encrypted at rest.
- Per-user discovery, capability selection and dispatch fencing, including
  tools, resources, resource templates and prompts. Administrator installation
  privileges expose aggregate runtime counts, not another user's personal grant.
- URL-mode elicitation on both legacy and modern MCP, with private interaction
  channels, explicit replies, bounded waiting and generation/revision checks.
  Form-mode credential collection is declined.
- Connections UI, owner-scoped Device pages, explicit keep/replace/clear secret
  actions, independent authorization/availability states and offline cleanup.
- Updated OpenAPI, protocol documentation and deployment environment examples.

## Verified locally

Tests used independent Python environments, isolated PostgreSQL/RustFS containers
and a separate browser-test database. Existing development data was not reset.

- Server Ruff and strict Mypy: 191 source files.
- Client Ruff and strict Mypy: 94 source/test files.
- Server full suite with real device/exec/MCP/directory-transfer and RustFS
  integration enabled: **2373 passed, 6 skipped, 1 failed**. The failure was a
  static contract test expecting the removed `ServerMcpResponse` schema. That
  assertion was replaced with the new connection/grant contract. Final focused
  run of the two OpenAPI suites and connection tests: **30 passed**, including
  the repaired assertion and the latest runtime changes. The earlier full run
  is not presented as an entirely green run of the final tree.
- Client final full suite: **733 passed, 30 skipped, 10 subtests**. The five
  focused OAuth/elicitation tests also passed independently.
- Frontend lint, type check and production build; **181 component/unit tests**.
- **3 Chrome browser tests**: the existing application flows, Dream/built-in
  skills, and installing/checking/disconnecting/deleting a real stdio connection.
  The scoped Device page is also tested to select the intended device.
- Source HTTP/stdio Server MCP acceptance: **3 passed**. Source Device acceptance
  and the rebuilt frozen Linux Core both passed real WebSocket, stdio,
  Streamable HTTP and SSE execution across all four capability surfaces.
- Linux frozen bundle rebuilt. Runtime/pipe/exec/stdio MCP, conversion child,
  tray single-instance and document corpus smoke checks passed. These checks do
  not establish interactive tray visibility or native keyring consent behavior.

## Isolation evidence

The local OAuth fixture implements actual HTTP metadata discovery, registration,
PKCE code exchange, account-specific MCP content and rotating refresh tokens.
The Server tests give A and B different tools, messages, resources and prompts
at the same endpoint. They verify owner/session/state guessing, administrator
separation, explicit shared credentials, restart, logout, cancellation, deletion,
mode/target changes and serialized refresh. Rejected cross-user calls never
reach the upstream endpoint. Ciphertext and API/bridge outputs are inspected
for credential disclosure.

Additional tests exercise:

- Real Server/Client WebSocket OAuth and private GUI/core browser messages.
- Native credential-store failures using a test backend, owner changes and
  offline clear acknowledgements; provider revocation after local removal.
- Separate A/B stdio credentials and home/cache directories; clearing A's cache
  leaves B's cache intact.
- Old HTTP 401 responses cannot erase a newer rotated token; failed refresh
  requires login before an unauthenticated business request is sent.
- Cancellation and ambiguous database commit acknowledgements restore the
  durable configuration boundary, including a stale-edit rejection afterward.
- Legacy and modern URL elicitation, human-wait deadline accounting, rejection
  of form elicitation, unsafe browser URLs and old GUI process generations.

## Remaining acceptance

- No live Notion, GitHub, Slack or enterprise account was available. The local
  fixtures establish protocol/ownership behavior, not provider certification.
- Windows/macOS CI for these new commits has not run. Physical Windows/macOS
  tray/keyring/browser behavior, plus interactive Linux native-keyring consent,
  remain unverified. The tray parent PR remains unmerged.
- Stdio installations retain the host OS user's privileges; per-grant homes
  are not an OS sandbox for arbitrary executables.
- New schema bootstrap is for a fresh development database. There is no existing
  database migration or automated reset. Configure the MCP encryption key and
  callback origin before using credential-based connections; see
  [setup and user flows](../MCP_CONNECTIONS.md).
