# packages/protocol — cross-platform contracts (placeholder)

Placeholder for the shared contract package (Phase 1/2 hardening, Phase 3 consumers).

Planned contents:

- **Device RPC v4 JSON Schema**: request/reply envelopes over
  `ovo.device.{tenant_id}.{device_id}.rpc` (shell, PTY, files, browser, MCP passthrough)
- Presence contract: `ovo.device.{tenant_id}.{device_id}.presence`
  (online/offline, heartbeat, capability declaration incl. `allow_exec`,
  `allow_file_write`, `allow_web_fetch`, `allow_browser`)
- Session event contract: `ovo.session.{session_id}.events`
  (token deltas, tool state, HITL approval cards, new messages, read receipts)
- Job contracts: `ovo.jobs.cron` / `ovo.jobs.dream` / `ovo.jobs.webhook` with DLQ
  (`ovo.dlq.*`) semantics (`max_deliver=5`)
- Generated TypeScript types + Pydantic models kept in sync via JSON Schema