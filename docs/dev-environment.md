# Dev environment (always-on, remote-testable)

A lightweight dev copy of OpenOctopus v2 runs alongside production on `aliyun-ph`
so the UI/API can be tested from any device (e.g. a Windows dual-boot client)
without a local PC or laptop being on.

| Item | Value |
| --- | --- |
| Web URL | `https://openoctopus-dev.yzzyc.workers.dev` |
| Cloudflare Worker | `openoctopus-dev` (`apps/web/wrangler.dev.jsonc`) |
| Cloudflare VPC service | `openoctopus-dev-server` → `127.0.0.1:8081` via tunnel `openoctopus-aliyun-ph` |
| VPS container | `openoctopus-v2-app-dev-1` (`deploy/docker-compose.dev.yml`, `mem_limit: 512m`) |
| Image | `ghcr.io/zpoteiti/openoctopus:dev` (built by `publish-image.yml` on pushes to `dev`) |
| Database | `openoctopus_dev` (isolated; Alembic runs against this DB only) |
| S3 bucket | `openoctopus-dev` (isolated; created idempotently) |
| NATS | shared NATS server, `OVO_NATS_PREFIX=ovodev` (isolated streams/consumers) |
| Secrets | own `OVO_DEV_JWT_SECRET` / `OVO_DEV_MODEL_SECRET_KEY` in `/opt/openoctopus-v2/.env.dev` |
| Langfuse | disabled (`OVO_LANGFUSE_*` empty → graceful no-op) |
| Email | `none` by default (registration works without an OTP); opt in via `OVO_DEV_SMTP_*` |

Production stays untouched: `app` (`:main`, `127.0.0.1:8080`), `postgres`,
`nats`, `s3`, `searxng` are not modified or restarted by dev commands.

## Workflow

1. Branch off `dev` (or `main`), open a PR. `ci-v2.yml` runs on PRs targeting
   `main`, `v2`, and `dev`.
2. Merge into `dev` with an ordinary merge (`gh pr merge <n> --merge --delete-branch`).
   `ci-v2.yml` runs on `dev`; `publish-image.yml` builds, smoke-tests, and pushes
   `ghcr.io/zpoteiti/openoctopus:dev`. `:main` tag logic is unchanged.
3. Roll out `app-dev` on the VPS (no build on VPS — pull only):

   ```bash
   ssh aliyun-ph 'set -e
   cd /opt/openoctopus-v2
   docker compose --env-file .env --env-file .env.dev \
     -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.dev.yml \
     --profile app-dev pull app-dev
   docker compose --env-file .env --env-file .env.dev \
     -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.dev.yml \
     --profile app-dev up -d --wait app-dev'
   ```

   There is no automated `deploy-dev.yml`: the repository has no SSH deploy
   secret configured, so this one-line pull/up command is the sanctioned path.
4. Test at `https://openoctopus-dev.yzzyc.workers.dev` (`/health`, `/ready`, SPA).
5. Promote `dev` → `main` via a normal PR into `main`; after merge,
   `publish-image.yml` publishes `:main` and production is deployed as usual
   (see the release skill).

## One-time VPS setup (already done on `aliyun-ph`)

`/opt/openoctopus-v2/.env.dev` contains the dev-only variables (key names match
`deploy/.env.dev.example`; never commit real values):

```text
OVO_DEV_IMAGE, OVO_DEV_HOST_PORT, OVO_DEV_PUBLIC_BASE_URL, OVO_DEV_CORS_ORIGINS,
OVO_DEV_DB, OVO_DEV_S3_BUCKET, OVO_DEV_NATS_PREFIX,
OVO_DEV_JWT_SECRET, OVO_DEV_MODEL_SECRET_KEY
```

Create the isolated database idempotently on an existing Postgres volume:

```bash
cd /opt/openoctopus-v2
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T postgres \
  psql -U ovo -d postgres -tAc \
  "SELECT 1 FROM pg_database WHERE datname='openoctopus_dev'" | grep -q 1 || \
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T postgres \
  psql -U ovo -d postgres -c "CREATE DATABASE openoctopus_dev"
```

(Fresh volumes also pick it up from `deploy/init/postgres/02-create-dev-database.sql`.)

Create the isolated S3 bucket idempotently on an existing RustFS volume:

```bash
cd /opt/openoctopus-v2
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T app \
  python -c "import os,boto3; c=boto3.client('s3', endpoint_url='http://s3:9000', aws_access_key_id=os.environ['OVO_S3_ACCESS_KEY'], aws_secret_access_key=os.environ['OVO_S3_SECRET_KEY'], region_name='us-east-1'); \
  c.create_bucket(Bucket='openoctopus-dev') if 'openoctopus-dev' not in [b['Name'] for b in c.list_buckets()['Buckets']] else None"
```

(Fresh volumes also pick it up from `deploy/init/rustfs/bootstrap/buckets.json`.)

Deploy the dev Worker (only needed when `apps/web` or the dev config changes):

```bash
npm run build --workspace ovo-web
cd apps/web && npx wrangler deploy --config wrangler.dev.jsonc
```

The VPC service `openoctopus-dev-server` is a normal Workers VPC HTTP service
bound to the existing `openoctopus-aliyun-ph` tunnel; because VPC services
specify the origin host/port directly, no `cloudflared` config edit is needed.

## Notes / safety

- RAM guard: `app-dev` is capped at `512m`; check `free -h` on the VPS before
  and after rollout. Abort if available memory would drop below ~450 MiB.
- Dev shares the `postgres`, `nats`, and `s3` *containers* only; data and
  JetStream streams are isolated by DB name, bucket name, and `ovodev` prefix.
- Dev registers users with `OVO_EMAIL_PROVIDER=none` (no OTP email). To test
  email flows, set `OVO_DEV_EMAIL_PROVIDER=smtp` and `OVO_DEV_SMTP_*` in
  `/opt/openoctopus-v2/.env.dev`.
- `app-dev` runs with `OVO_ENVIRONMENT` inherited from `.env` (production-like
  secret validation), so dev secrets must be >= 32 chars and non-default.
