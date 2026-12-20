<div align="center">
  <img src="assets/ovo-mark.png" alt="OvO mark" width="120" />
  <h1>OpenOctopus v2</h1>
  <p><strong>Open-source, self-hostable "resident cloud brain + hot-swappable multi-device bodies" super-agent platform.</strong></p>
</div>

---

OpenOctopus v2 is a ground-up, cloud-native rebuild of the OvO agent platform: a
**100% stateless, horizontally scalable** compute layer (FastAPI + uvloop + DeepAgents +
LangGraph) on top of **NATS JetStream** (distributed bus, device RPC, job queues with DLQ)
and **PostgreSQL 17 + pgvector** (business data, LangGraph checkpoints, semantic memory),
with **self-hosted Langfuse v3 (MIT)** as the single observability channel and
**S3-compatible object storage** for cloud files and artifacts.

`main` (and tag `v0.1.0-demo`) stay frozen as the v1 demo; all v2 development happens on
the isolated `v2` branch with its own CI (`ci-v2.yml`).

## Monorepo layout

```text
apps/
  server/      Python 3.12+ (uv) — FastAPI + DeepAgents + LangGraph + Alembic  ← Phase 0 core
  web/         React + TypeScript + Vite (Phase 3 placeholder)
  desktop/     Electron + React, co-browsing via WebContentsView/CDP (Phase 3 placeholder)
packages/
  protocol/    Cross-platform JSON Schema / TS + Pydantic contracts (Device RPC v4, events)
evals/         deepagents-evals benchmark suites (Phase 1 placeholder)
deploy/
  docker-compose.yml   One-command full stack: PG17+pgvector, NATS JetStream, S3
                       (+ `app` profile: ovo-server; + `observability` profile: Langfuse v3)
  .env.example         Local dev defaults (production values marked)
  init/postgres/       Bootstrap SQL: isolated `openoctopus_v2` + `langfuse` databases
.github/workflows/
  ci-v2.yml            Lints/types/migrations/tests — only on `v2` branch & PRs targeting `v2`
```

## Quick start (local, everything bound to 127.0.0.1)

Prerequisites: Docker with Compose v2, [uv](https://docs.astral.sh/uv/).

```bash
cd deploy
cp .env.example .env        # dev defaults; regenerate secrets for production
docker compose up -d        # core infra: PostgreSQL 17+pgvector, NATS JetStream, S3 (RustFS)
docker compose --profile app up -d --build          # also build & run the ovo-server API on :8090
docker compose --profile observability up -d        # also start the Langfuse v3 stack on :3005
# full stack on a capable machine:
docker compose --profile app --profile observability up -d --build
```

The Langfuse stack (web + worker + ClickHouse + Redis) sits behind the
`observability` compose profile, so low-spec VPS deployments never boot it by
default; enable it only where you want tracing dashboards.

| Service          | Endpoint (host)        | Notes                                  |
| ---------------- | ---------------------- | -------------------------------------- |
| PostgreSQL 17    | `127.0.0.1:5433`       | pgvector, DBs: `openoctopus_v2`, `langfuse` |
| NATS JetStream   | `127.0.0.1:4222`       | client port; monitoring `127.0.0.1:8222` |
| S3 object store  | `127.0.0.1:9000`       | console `127.0.0.1:9001`               |
| Langfuse v3      | `127.0.0.1:3005`       | web UI; worker internal                |
| ovo-server API   | `127.0.0.1:8090`       | `app` compose profile                  |

Run the server directly from source (dev mode):

```bash
cd apps/server
uv sync
uv run alembic upgrade head
uv run uvicorn ovo_server.main:app --host 127.0.0.1 --port 8090 --loop uvloop
curl -s http://127.0.0.1:8090/health   # liveness  → 200
curl -s http://127.0.0.1:8090/ready    # readiness → 200 (checks PG + NATS JetStream)
```

## Development

```bash
cd apps/server
uv run ruff check .          # lint
uv run mypy --strict src     # strict type check
uv run pytest                # unit + real-infra integration tests (needs compose infra up)
```

Tests connect to the real local Docker infrastructure (PG17+pgvector on `:5433`,
NATS JetStream on `:4222`) — no mocks for the infrastructure contract.

## Roadmap

| Phase | Scope | Status |
| --- | --- | --- |
| Phase 0 | Cloud-native foundation: monorepo skeleton, compose full stack, stateless FastAPI core, Alembic, AsyncPostgresSaver, NATS JetStream, Langfuse, CI | ✅ done |
| Phase 1 | Stateless brain: multi-tenant auth/ACL, DeepAgents conversation flow + SSE over NATS, HITL interrupts, sandbox + pgvector memory, 200-concurrent multi-replica load | ⬜ next |
| Phase 2 | Distributed tentacles: Device RPC v4, IM channel gateways, inbound webhooks, JetStream cron/dream with DLQ, 3-layer MCP | ⬜ |
| Phase 3 | Electron super-desktop app with co-browsing (WebContentsView + CDP), Freefall onboarding | ⬜ |

## License

MIT — see [LICENSE](LICENSE).