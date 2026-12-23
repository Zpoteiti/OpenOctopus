<div align="center">
  <img src="assets/ovo-mark.png" alt="OvO mark" width="120" />
  <h1>OpenOctopus v2</h1>
  <p><strong>Open-source, self-hostable "resident cloud brain + hot-swappable multi-device bodies" super-agent platform.</strong></p>
</div>

---

OpenOctopus v2 is a cloud-native, self-hostable agent platform: a **stateless,
horizontally scalable** Python compute core (FastAPI + uvloop + DeepAgents +
LangGraph) on top of **NATS JetStream** (distributed bus, device RPC, job queues
with DLQ), **PostgreSQL 17 + pgvector** (business data, checkpoints, semantic
memory) and **S3-compatible object storage**, with **Langfuse v4 or Langfuse
Cloud** as the observability channel. The same React UI powers both the web app
and the Electron desktop shell, and every device (desktop, headless CLI, web)
shares one protocol and device engine.

## Monorepo layout

```text
apps/
  server/      Python 3.12+ (uv) — FastAPI, DeepAgents, LangGraph, Alembic,
               static web hosting
  web/         React + TypeScript + Vite — shared Web & Desktop UI, plus the
               Cloudflare Worker proxy in src/worker.ts
  desktop/     Electron + React — Co-Browser, native desktop control overlay /
               confirm / kill-switch, pairing
  agent-cli/   Node CLI headless device agent (zero Electron/X11)
packages/
  protocol/    JSON Schema + TS/Pydantic contracts (Device RPC v4,
               device_rpc_v4.schema.json)
  device-agent/ Node device bridge, MCP manager, cross-OS desktop adapters
deploy/
  docker-compose.yml       Full local stack (PG17+pgvector, NATS JetStream,
                           S3/RustFS, ClickHouse, Redis, Langfuse v4,
                           optional SearXNG + ovo-server profiles)
  docker-compose.prod.yml  Lean VPS override (2 GiB RAM, secrets required)
  .env.example             Local dev defaults (production values marked)
.github/workflows/
  ci-v2.yml                Server, web (incl. worker.ts tests), desktop/
                           device-agent, agent-cli, and compose validation
  publish-image.yml        Build, smoke-test, attest, and publish ovo-server
  release-clients.yml      Desktop + headless CLI GitHub Release artifacts
evals/         deepagents-evals benchmark suites
```

## Core capabilities

- **Multi-org RBAC** — organizations, teams, personal spaces, PATs, and
  role-based access control across the API, SSE streams, and device RPC.
- **Co-Browser** — shared browser sessions in the desktop app with human
  takeover / hand-back and persistent cookie partitions.
- **Native desktop control** — overlay, explicit consent/confirm, and a global
  kill-switch; remote device execution and file transfer over Device RPC v4.
- **Voice** — VoiceBar, STT/TTS, and Realtime voice calls.
- **MCP OAuth 2.1** — three-tier remote MCP governance with SSRF/private-URL
  guards and OAuth 2.1 consent/token flows.
- **IM channels** — WeChat iLink, Discord, and Telegram.
- **Memory** — pgvector semantic memory, `SOUL.md`, and Dream consolidation.
- **Automations** — Cron, Heartbeat, and inbound Webhooks with JetStream
  dispatch, retries, and DLQ.
- **Observability** — self-hosted Langfuse v4 or Langfuse Cloud tracing.
- **Security baseline** — Ed25519 server identity + pairing, AES-256-GCM
  model-key encryption, production secret validation, security headers, and
  fail-fast production migrations. See [SECURITY.md](SECURITY.md).

## Quick start (local full stack, 127.0.0.1 only)

Prerequisites: Docker with Compose v2, [uv](https://docs.astral.sh/uv/) for
running the server directly from source.

```bash
cd deploy
cp .env.example .env        # dev defaults; regenerate secrets for production
docker compose up -d        # core infra + Langfuse v4 (PG17, NATS, S3, ClickHouse, Redis)
docker compose --profile search up -d                 # + SearXNG
docker compose --profile app up -d --build            # + ovo-server on 127.0.0.1:8090
# full local stack (everything):
docker compose --profile search --profile app up -d --build
```

The built React UI is served by `ovo-server` at `http://127.0.0.1:8090`.

| Service          | Endpoint (host)        | Notes                                  |
| ---------------- | ---------------------- | -------------------------------------- |
| PostgreSQL 17    | `127.0.0.1:5433`       | pgvector, DBs: `openoctopus_v2`, `langfuse` |
| NATS JetStream   | `127.0.0.1:4222`       | client port; monitoring `127.0.0.1:8222` |
| S3 (RustFS)      | `127.0.0.1:9000`       | console `127.0.0.1:9001`               |
| Langfuse v4      | `127.0.0.1:3005`       | web UI; worker internal                |
| ovo-server API   | `127.0.0.1:8090`       | `app` compose profile                  |

### Lean production deployment

`deploy/docker-compose.prod.yml` runs the five lean core services (postgres,
nats, s3, searxng, app) and keeps internal ports unexposed. Critical production
secrets (`POSTGRES_PASSWORD`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`,
`OVO_JWT_SECRET`, `OVO_MODEL_SECRET_KEY`) are required and validated at compose
interpolation time.

```bash
cp deploy/.env.example deploy/.env   # regenerate all [PROD] secrets
docker compose \
  -f deploy/docker-compose.yml \
  -f deploy/docker-compose.prod.yml \
  --env-file deploy/.env \
  --profile search --profile app up -d --wait
```

Set `OVO_LANGFUSE_HOST` / `OVO_LANGFUSE_PUBLIC_KEY` /
`OVO_LANGFUSE_SECRET_KEY` to Langfuse Cloud on low-RAM VPS hosts, or opt into
self-hosted Langfuse v4 with `--profile observability`.

## Run the server from source (dev mode)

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
uv run ruff check .
uv run mypy --strict src
uv run pytest -q -m "not slow"   # unit + real-infra integration (needs compose infra up)

# workspace root
npm ci
npm run typecheck --workspaces --if-present
npm run test --workspaces --if-present
```

See [SECURITY.md](SECURITY.md) for the vulnerability disclosure process.

## License

MIT — see [LICENSE](LICENSE).
