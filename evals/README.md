# evals/ — OpenOctopus v2 baseline evaluation suite

`deepagents-evals`-style baseline: named, self-contained assertions against
**real** infrastructure (PostgreSQL 17 + pgvector, NATS JetStream, pydantic-monty
workers — zero mocks). Run by the CI gate (`tests/test_evals_baseline.py`) and
standalone via CLI.

## Running

```bash
# from the repo root, with local infra up (deploy/docker-compose.yml):
cd apps/server && uv run python ../../evals/run.py     # exit 0 = all green
# or inside the normal test gate:
uv run pytest tests/test_evals_baseline.py
```

## Baseline coverage (Phase 1 DoD)

| Eval | What it proves |
|---|---|
| `multi_turn_state` | Conversation state persists across turns **and independent runtime instances** (zero in-process state): 3 turns on one thread, history verified through a 4th fresh instance. |
| `hitl_recovery` | Native `interrupt_on` HITL: instance A suspends on a gated tool; instance B reads the pending approval from PostgreSQL and resumes via `Command(resume=...)` to completion. |
| `sandbox_escapes` | 12 escape vectors (`os.environ`, `os.system`, `os.listdir`, `open('/etc/passwd')`, `subprocess`, `socket`, `__import__`, instance `__class__` walk, `__builtins__`, `pathlib` root iteration, `type.__subclasses__`, `os.getenv`) are all refused; legitimate computation still works. |
| `cross_tenant_isolation` | Team-scoped rows never leak; a NATS subscriber on team A never receives team B's events. |
| `usage_dedup` | Streaming usage correction for all three provider reporting styles (final-chunk-only / cumulative-repeated / split-across-events). |
| `unread_left_join` | Unread counting via the explicit LEFT JOIN query; marking read resets the cursor. |

## Phase 2 & 3 coverage (13 evals total)

| Eval | What it proves |
|---|---|
| `device_rpc_cross_node` | Device WS holder on one NATS client answers RPC from another; capability denial audited. |
| `automation_exactly_once` | Two workers share PG + NATS; one due job executes exactly once. |
| `dream_failure_dlq` | 5 consecutive failures -> dead_lettered run + OVO_DLQ envelope + halted job. |
| `ssrf_guard` | Internal/loopback/metadata IPs refused; public accepted. |
| `mcp_tier_isolation` | Personal Remote MCP is speaker-isolated. |
| `webhook_ingress` | Channel ingress persists turns, fans out over NATS and delivers outbound. |
| `multidevice_target_routing` | Multi-device `target_device` routing (Phase 3): precise name/UUID hits, disambiguation when several devices are online, single-device auto-route after disconnect, cross-tenant rejection, and `target_device` stripping before the device handler. |

## Relationship to Langfuse

Traces for eval-adjacent agent runs flow through the **single** observability
channel (self-hosted Langfuse v3 at `127.0.0.1:3005`); evals themselves assert
platform invariants, not model quality scores. Rubric-based scoring against
Langfuse datasets lands in a later phase.