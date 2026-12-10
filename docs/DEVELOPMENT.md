# Implementation ownership

This guide maps the main execution paths to their owning modules. Public HTTP,
tool, and device protocol contracts remain in [API.yaml](API.yaml),
[TOOLS.md](TOOLS.md), and [PROTOCOL.md](PROTOCOL.md).

## Server chat

[`chat/runner.py`](../server/src/openctopus_server/chat/runner.py) owns session
product turn transitions, authorized inputs, and routed tool execution.
[`chat/agent.py`](../server/src/openctopus_server/chat/agent.py) composes the
official Pydantic AI loop and Harness capabilities;
[`chat/durable.py`](../server/src/openctopus_server/chat/durable.py) connects
transactional ingress to DBOS queues and process recovery.
[`chat/session_streams.py`](../server/src/openctopus_server/chat/session_streams.py)
owns live preview subscribers, pending-message selection, and stream handoff.

The runtime holds the **same session lock** around database-dependent registration
and subscriber changes. `SessionStreams` methods are synchronous and run under
that lock. A turn claims only subscribers belonging to its captured message IDs;
messages arriving after that boundary remain queued. Persisted history remains
authoritative when a preview closes, is replaced, or disconnects.

Browser stream admission caps the process at 1,024 open streams and each session
at 32 queued previews. Full capacity returns `429 chat_stream_busy` before
message persistence. Completion, replacement, disconnect and cancellation release
the slot. Pending-turn reservation retries database failures up to three times;
accepted inputs and DBOS queue entries commit together and resume after restart. Account deletion cancels owned session
runners and queued starts, closes their previews, and releases their MCP clients.

The [Pydantic AI Harness runtime design](specs/2026-10-03-pydantic-ai-harness-runtime.md)
describes the implemented loop, Memory, compaction, delegation, and scheduling.
Run one ASGI process. Agent history lives in `agent_contexts`; original `messages`
remain unchanged by compaction. Model configurations are private versioned records;
workflow parameters contain revision IDs rather than API keys. DBOS owns its schema
in the same PostgreSQL database. Official Memory tables are initialized by the store.
Development schemas must be recreated for this change; no migration is supplied.

`chat/delegation.py` wraps official foreground delegation and starts durable
background workflows. Each root can create eight children, with fifty model requests
per child and two hundred across the tree. The session list exposes child transcripts;
users continue the task in the parent conversation. Stop/deletion intent is committed
before cancelling DBOS workflows and survives restart. An issued external operation
without a committed result is reported as outcome unknown, without automatic retry.

`automations/durable.py` owns periodic schedules and delayed Cron queue entries.
Cron expressions/time zones remain parsed by croniter; configuration and the next
trigger commit in one transaction. Heartbeat and Dream queues deduplicate by user
while work is pending. Accepted work resumes; missed pulses are skipped.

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

## Server device transfers

| Module | Responsibility |
|---|---|
| [`devices/transfer.py`](../server/src/openctopus_server/devices/transfer.py) | Transfer entry points, direct Server/Client transfers, generation fencing, and coordinated shutdown |
| [`devices/transfer_bridge.py`](../server/src/openctopus_server/devices/transfer_bridge.py) | Client-to-Client relay transitions, endpoint acknowledgements, and relay cleanup |
| [`devices/transfer_slots.py`](../server/src/openctopus_server/devices/transfer_slots.py) | Shared slot namespace, lock, tombstone capacity, expiration, and eviction |
| [`devices/transfer_admission.py`](../server/src/openctopus_server/devices/transfer_admission.py) | Fair per-user admission and operation-lease ownership |
| [`devices/transfer_types.py`](../server/src/openctopus_server/devices/transfer_types.py) | Transfer states, endpoint records, result types, and terminal-result helpers |
| [`devices/transfer_io.py`](../server/src/openctopus_server/devices/transfer_io.py) | Fenced control-frame writes and transport-error normalization |

Direct transfers and relays share one `TransferSlots` instance and one admission
controller. A relay occupies one logical transfer slot and reserves two endpoint
tombstones. Moving relay logic must preserve the shared collision checks,
provisional tombstone pinning, and the second tombstone lookup after endpoint
lookup. The second lookup handles cleanup that completes between those awaits.

Cancellation after an irreversible commit retains the committed result. Cleanup
continues to own its tasks and admission until they finish; splitting modules
does not introduce a second admission acquisition for directory children.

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
uses a temporary client and closes it after discovery. During each tool-enabled
Agent iteration, the conversation-owned runtime connects and refreshes the
catalog before Provider schemas are built; the saved administrator allowlist is
applied to that fresh catalog. The client remains available to the same
conversation across the iteration and is retained for up to 10 idle minutes.
Idle clients may be evicted under configured process-wide client and stdio
limits (`OPENOCTOPUS_SERVER_MCP_MAX_CLIENTS=256`,
`OPENOCTOPUS_SERVER_MCP_MAX_STDIO_CLIENTS=32`, and
`OPENOCTOPUS_SERVER_MCP_MAX_STARTING=8` by default); active clients are never
evicted. Runtime ownership is in memory, so
restarts and idle eviction may end a connection and require a later iteration
to reconnect. It is not durable state. User-specific OAuth credentials are not
implemented; current remote headers and stdio environment credentials remain
administrator-owned and shared.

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

Server and Client dependencies are locked independently in their `uv.lock` files.
The Server uses SQLAlchemy 2.1 and its query/result type annotations. MCP uses
FastMCP 4 and MCP SDK 2, including HTTPX2 transports and snake_case SDK fields;
the JSON wire fields retain their protocol aliases. Legacy handshake and modern
sessionless HTTP negotiation are both tested; only handshake servers provide
remote session state. The `DurableTools` wrapper remains necessary because the
DBOS capability still journals dynamic toolsets rather than ordinary toolsets.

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
