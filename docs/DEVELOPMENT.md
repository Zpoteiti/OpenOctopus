# Implementation ownership

This guide maps the main execution paths to their owning modules. Public HTTP,
tool, and device protocol contracts remain in [API.yaml](API.yaml),
[TOOLS.md](TOOLS.md), and [PROTOCOL.md](PROTOCOL.md).

## Server chat

[`chat/runner.py`](../server/src/openctopus_server/chat/runner.py) owns session
product turn transitions, authorized inputs, and routed tool execution.
[`chat/agent.py`](../server/src/openctopus_server/chat/agent.py) composes the
official Pydantic AI loop and Harness capabilities;
[`chat/durable.py`](../server/src/openctopus_server/chat/durable.py) owns
pure-async PostgreSQL durable coordination, post-commit turn dispatch, and startup crash recovery.
[`chat/session_streams.py`](../server/src/openctopus_server/chat/session_streams.py)
owns live preview subscribers, pending-message selection, and stream handoff.

The runtime holds the **same session lock** around database-dependent registration
and subscriber changes. `SessionStreams` methods are synchronous and run under
that lock. A turn claims only subscribers belonging to its captured message IDs;
messages arriving after that boundary remain queued. Persisted history remains
authoritative when a preview closes, is replaced, or disconnects.

Browser stream admission caps the process at 2,048 open streams and each session
at 32 queued previews. Full capacity returns `429 chat_stream_busy` before
message persistence. Completion, replacement, disconnect and cancellation release
the slot. Pending-turn reservation retries database failures up to three times;
accepted inputs commit in PostgreSQL and trigger post-commit async execution, with
startup crash recovery resuming interrupted runs and queued pending messages.
Account deletion cancels owned session runners and queued starts, closes their
previews, and releases their MCP leases.

The [Pydantic AI Harness runtime design](specs/2026-10-03-pydantic-ai-harness-runtime.md)
describes the implemented loop, Memory, compaction, delegation, and scheduling.
Run one ASGI process backed by a single unified `asyncpg` pool (`pool_size=20`,
`max_overflow=30`). Agent history lives in `agent_contexts`; original `messages`
remain unchanged by compaction. Model configurations are private versioned records;
durable rows store revision IDs rather than API keys. Official Memory tables are
initialized by the store. Development schemas must be recreated for schema changes;
no migration is supplied.

`chat/delegation.py` wraps official foreground delegation and starts durable
background child tasks. Each root can create eight children, with fifty model requests
per child and two hundred across the tree. The session list exposes child transcripts;
users continue the task in the parent conversation. Stop/deletion intent is committed
in `workflow_cancellations` before cancelling live tasks and survives restart. An
issued external operation without a committed result is reported as outcome unknown,
without automatic retry.

`automations/durable.py` owns pure-async periodic schedulers (Cron, Heartbeat,
and Dream) backed by PostgreSQL state. Cron expressions/time zones remain parsed
by croniter; configuration and the next trigger commit in one transaction.
Heartbeat and Dream deduplicate by user while work is pending. Accepted work
resumes after restart; missed pulses are skipped.

## Built-in skills and memory automation

[`workspace/builtin_skills.py`](../server/src/openctopus_server/workspace/builtin_skills.py)
validates and indexes the packaged library; workspace authorization enforces its
reserved read-only namespace. Packaged files are under `assets/builtin_skills/`.

[`provider/jev.py`](../server/src/openctopus_server/provider/jev.py) uses the official TypeSafe provider for bounded
HTTP decisions and configuration-revision-fenced availability. Heartbeat Phase 1
selects existing parsed tasks through this service. Phase 2 uses the normal agent.

[`automations/dream.py`](../server/src/openctopus_server/automations/dream.py)
owns midnight eligibility, bounded text batches, durable progress, prepared
memory changes and undo through the official PostgresMemoryStore.
The `/memory` editor uses the same authenticated notebook with version-checked
updates; workspace `MEMORY.md` files are ordinary files and are not injected. `ChatRuntime.propose_memory_update` shares the normal
provider and limiter for a single constrained proposal; it never dispatches
executable tools. Missing Jev configuration defers new decisions before run
creation and memory reads, while prepared writes and restores remain recoverable.
New database tables bootstrap with the development schema.
Test with mock Jev transport until credentials are available; do not substitute a
runtime fake or imply live model acceptance. See the
[workflow contract](specs/2026-09-29-builtin-skills-and-dream-direction.md).

## Server device control plane & HTTP transfers

| Module | Responsibility |
|---|---|
| [`devices/registry.py`](../server/src/openctopus_server/devices/registry.py) | Thin public facade composing connection storage, config sync, MCP registration, tool dispatch, and HTTP transfer coordination |
| [`devices/connection_store.py`](../server/src/openctopus_server/devices/connection_store.py) | Per-device connection storage, generation fencing, and per-device lifecycle locks |
| [`devices/config_sync.py`](../server/src/openctopus_server/devices/config_sync.py) | Authoritative config push and `config_applied` / `config_applied_ack` coordination |
| [`devices/mcp_registrar.py`](../server/src/openctopus_server/devices/mcp_registrar.py) | Device MCP validation/registration handling and bounded LRU schema cache |
| [`devices/tool_dispatcher.py`](../server/src/openctopus_server/devices/tool_dispatcher.py) | Generation-fenced JSON `tool_call` / `tool_result` dispatch with per-user pending call/byte credits |
| [`devices/transfer.py`](../server/src/openctopus_server/devices/transfer.py) | Single-use HTTP transfer ticket lifecycle (`PUT`/`GET`/`POST /commit`/`POST /abort`), RustFS temporary staging for Client-to-Client bridges, idle timeouts, and generation fencing |
| [`api/device_transfers.py`](../server/src/openctopus_server/api/device_transfers.py) | HTTP streaming data-plane endpoints (`/api/device-transfers/{ticket}`) with short-lived Bearer auth and zero DB session held during streaming |
| [`devices/transfer_admission.py`](../server/src/openctopus_server/devices/transfer_admission.py) | Fair per-user admission and operation-lease ownership |
| [`devices/transfer_types.py`](../server/src/openctopus_server/devices/transfer_types.py) | Ticket metadata, commit result types, and terminal-result helpers |
| [`devices/transfer_io.py`](../server/src/openctopus_server/devices/transfer_io.py) | Fenced JSON `transfer_ticket` control-frame writes and transport-error normalization |

`/ws/device` carries **JSON control frames only** (binary WebSocket frames are
rejected with WS close code `1002`). Bulk file payloads stream over authenticated
HTTP endpoints (`/api/device-transfers/{ticket}`), eliminating WebSocket
head-of-line blocking and simplifying distinct-Client transfers to two streamed
legs staged through an auto-cleaned ephemeral RustFS object
(`_openoctopus-transfers/bridge-<uuid>.bin`).

Cancellation after an irreversible commit retains the committed result. Cleanup
continues to own its tasks and admission until they finish; directory children
reuse the parent operation lease without a second admission acquisition.

## Client tools

The [tray Client design](specs/2026-10-04-tray-client-design.zh.md) is a draft
for a tray application, saved connection settings, and native installation
packages. Implementation is pending user review; the current Client behavior
described below remains the baseline.

[`tools/dispatcher.py`](../client/src/openoctopus_client/tools/dispatcher.py)
validates arguments, selects the implementation, applies time limits, and maps
errors to tool results. Implementations live in:

- [`tools/file_tools.py`](../client/src/openoctopus_client/tools/file_tools.py):
  local file tools and workspace REST operations using the same path policy and
  path locks.
- [`tools/web_fetch.py`](../client/src/openoctopus_client/tools/web_fetch.py):
  bounded downloads, DNS pinning, redirect validation, and HTML conversion.
- [`tools/local_transfer.py`](../client/src/openoctopus_client/tools/local_transfer.py):
  local copy/move, platform-specific exclusive commits, and transfer cleanup.
- [`tools/blocking.py`](../client/src/openoctopus_client/tools/blocking.py):
  worker-thread tracking and cancellation/drain ownership shared by file and
  local-transfer operations.

The runtime supplies the admission controller, drain registry, and path locks.
Cancelling a coroutine does not stop its worker thread. Mutation locks remain
held until the worker finishes; abandoned transfer work hands its resources to
the runtime drain registry. The runtime still waits for work tracked by each
dispatcher.

## MCP catalogs

Server and Device catalogs inside the Server use the strict resource-template
parser in
[`devices/mcp_catalog.py`](../server/src/openctopus_server/devices/mcp_catalog.py).
The Server MCP catalog imports that parser alongside the existing shared catalog
validation helpers. Client MCP remains an independent implementation, aligned
through contract tests as specified in [ADR-047](DECISIONS.md#adr-047--mcp-clients-live-at-their-execution-site).

Admins configure Server MCP services once for all users. Candidate validation
uses a temporary client and closes it after discovery. Ready Server MCP
transports are identity-pooled by `(server, config, credential_owner)` in
[`mcp/supervisor.py`](../server/src/openctopus_server/mcp/supervisor.py) with
per-user/grant OAuth isolation, skipping redundant rediscovery while the catalog
is clean and refreshing on `list_changed` notifications. Idle clients are
retained for up to 10 minutes, subject to configured process-wide limits
(`OPENOCTOPUS_SERVER_MCP_MAX_CLIENTS=256`,
`OPENOCTOPUS_SERVER_MCP_MAX_STDIO_CLIENTS=32`, and
`OPENOCTOPUS_SERVER_MCP_MAX_STARTING=8` by default); active clients are never
evicted. Runtime ownership is in memory, so restarts and idle eviction may end
a connection and require a later iteration to reconnect.

## Runtime observability & load verification

`GET /api/admin/runtime-metrics` (admin-only, short-lived auth session) exposes
live OS/Python thread counts, active `asyncio` tasks, RSS memory, open FDs,
PostgreSQL `asyncpg` pool checkout/overflow stats, active chat sessions/streams,
online devices/transfers, pooled MCP clients, and channel adapter state.
`server/scripts/verify_500_sessions.py` exercises 500 concurrent streaming chat
sessions + tool calls + mid-stream cancellations + SIGKILL crash recovery
against live PostgreSQL, RustFS, and the isolated converter sidecar.

## Browser chat

- [`ChatPage.tsx`](../frontend/src/chat/ChatPage.tsx) coordinates the active
  conversation, composer, uploads, and live stream.
- [`useRecoveredHistory.ts`](../frontend/src/chat/useRecoveredHistory.ts) owns
  persisted-history polling, recovery cursors, and disposal of stale requests.
- [`Transcript.tsx`](../frontend/src/chat/Transcript.tsx) renders messages,
  tool activity, sender identity, and channel delivery/context details.
- [`attachments.ts`](../frontend/src/chat/attachments.ts) contains draft types,
  attachment identity/display helpers, and clipboard-image extraction.

Navigation and asynchronous callbacks retain their session/generation checks.
UI extraction must not allow a late stream, upload, rename, or delete result to
modify a newly selected conversation.

## Verification

Run the lint, type-check, unit, and browser commands in the
[development guide](../README.md#development-and-verification). Server tests need
PostgreSQL; real storage and device checks also need RustFS and the source Client
installed in the test environment.

Server, Converter, and Client dependencies are managed cleanly across `server/`,
`converter/`, and `client/`. The Server uses SQLAlchemy 2.1 with one unified
`asyncpg` pool, pure-async `httpx` + SigV4 for RustFS object storage, a native
async Slack Socket Mode and Telegram polling adapters, and delegates document/HTML extraction to the
isolated `converter/` HTTP sidecar. MCP uses FastMCP 4 and MCP SDK 2, including
HTTPX2 transports and snake_case SDK fields; the JSON wire fields retain their
protocol aliases. Legacy handshake and modern sessionless HTTP negotiation are
both tested; only handshake servers provide remote session state.

The Server CI enables these additional checks when running `pytest`:

```bash
OO_RUN_CAPACITY_HARNESS=1 OO_RUN_NETWORK_CAPACITY_HARNESS=1 \
RUN_RUSTFS_INTEGRATION=1 PY5_REAL_E2E=1 PY6_REAL_E2E=1 \
PY7_REAL_E2E=1 PY8A_REAL_E2E=1 PY8C_REAL_E2E=1 pytest -q
```

GitHub pull requests use the always-running `CI` check. It selects Server,
Frontend, and Client checks from the changed paths, then fails if a selected
workflow fails or is cancelled. Documentation-only changes still complete the
`CI` check successfully. Backend changes keep the Linux frozen Client-to-Server
integration run; native macOS and Windows packaging runs only for Client,
shared API/protocol, and Client runtime fixture changes. Workflow changes run
the full set. New pull request commits cancel the earlier CI run for that PR.
Release builds call the reusable acceptance workflows directly and keep the
full native Client matrix.

Preserve the existing cancellation, late-frame, shared-admission, and
cross-platform move tests when changing these boundaries. Native Client CI and
frozen-bundle smoke tests exercise Linux, macOS, and Windows behavior.
