# Dev environment (always-on, remote-testable)

A lightweight dev copy of OpenOctopus v2 runs alongside production on `aliyun-ph`
so the UI/API can be tested from any device (e.g. a Windows dual-boot client)
without a local PC or laptop being on.

| Item | Value |
| --- | --- |
| Web URL | `https://dev.helloovo.com` |
| Cloudflare Worker | `openoctopus-dev` (`apps/web/wrangler.dev.jsonc`, custom domain `dev.helloovo.com`) |
| Cloudflare VPC service | `openoctopus-dev-server` → `127.0.0.1:8081` via tunnel `openoctopus-aliyun-ph` |
| VPS container | `openoctopus-v2-app-dev-1` (`deploy/docker-compose.dev.yml`, `mem_limit: 512m`) |
| Image | `ghcr.io/zpoteiti/openoctopus:dev` (built by `publish-image.yml` on pushes to `dev`) |
| Auto deploy | `publish-image.yml` calls reusable `.github/workflows/deploy.yml` (`deploy-dev`) after `publish` succeeds on `dev` |
| Database | `openoctopus_dev` (isolated; Alembic runs against this DB only) |
| S3 bucket | `openoctopus-dev` (isolated; created idempotently) |
| NATS | shared NATS server, `OVO_NATS_PREFIX=ovodev` (isolated streams/consumers) |
| Secrets | own `OVO_DEV_JWT_SECRET` / `OVO_DEV_MODEL_SECRET_KEY` / `OVO_DEV_SIGNUP_INVITE_CODE` in `/opt/openoctopus-v2/.env.dev` |
| Langfuse | disabled (`OVO_LANGFUSE_*` empty → graceful no-op) |
| Email | `none` by default (registration works without an OTP); opt in via `OVO_DEV_SMTP_*` |

Production stays untouched: `app` (`:main`, `127.0.0.1:8080`), `postgres`,
`nats`, `s3`, `searxng` are not modified or restarted by dev commands.

## Custom domains and `workers.dev`

Both Workers use custom domains and have `workers_dev: false` and
`preview_urls: false`, so no `*.workers.dev` URL is exposed:

| Environment | Worker | Custom domain | Config |
| --- | --- | --- | --- |
| Production | `openoctopus` | `https://app.helloovo.com` | `apps/web/wrangler.jsonc` |
| Dev | `openoctopus-dev` | `https://dev.helloovo.com` | `apps/web/wrangler.dev.jsonc` |

`deploy/.env.dev.example` and `deploy/docker-compose.dev.yml` default
`OVO_DEV_PUBLIC_BASE_URL` / `OVO_DEV_CORS_ORIGINS` to `https://dev.helloovo.com`
(overridable via env). The desktop client has no hardcoded production URL: it
reads `OVO_DESKTOP_SERVER_URL` at build time (release builds pass
`https://app.helloovo.com`) and at runtime, falling back to local loopback for
local development.

## Invite-only signup (`OVO_SIGNUP_INVITE_CODE`)

Registration can be gated by an invite code without adding a separate allowlist
flag:

- `OVO_SIGNUP_INVITE_CODE` (server env; dev uses `OVO_DEV_SIGNUP_INVITE_CODE`
  in `/opt/openoctopus-v2/.env.dev`). Empty = open signup (unchanged); non-empty
  = both `POST /api/v2/auth/register/send-code` and
  `POST /api/v2/auth/register` require a matching `invite_code` (wrong/missing
  → HTTP 403 `invalid_invite_code`).
- `GET /api/v2/auth/config` returns `{"invite_code_required": bool}`; the web
  register view shows the invite-code field only when true and falls back to
  `false` on error.
- Set a value in `.env.dev` to make dev invite-only, e.g.
  `OVO_DEV_SIGNUP_INVITE_CODE=<generated code>`; leave empty to keep dev open.

## Workflow

1. Branch off `dev` (or `main`), open a PR. `ci-v2.yml` runs on PRs targeting
   `main`, `v2`, and `dev`.
2. Merge into `dev` with an ordinary merge (`gh pr merge <n> --merge --delete-branch`).
   `ci-v2.yml` runs on `dev`; `publish-image.yml` builds, smoke-tests, and pushes
   `ghcr.io/zpoteiti/openoctopus:dev`. `:main` tag logic is unchanged.
3. When `publish-image` succeeds on `dev`, its `deploy-dev` job calls
   `.github/workflows/deploy.yml` (`workflow_call`, target `dev`) — or trigger
   it manually with `gh workflow run deploy.yml --ref dev -f target=dev`. It
   runs in the GitHub `development` environment (URL `https://dev.helloovo.com`),
   loads the deploy SSH key/known-hosts from repository secrets
   (`DEPLOY_SSH_HOST`, `DEPLOY_SSH_PORT`, `DEPLOY_SSH_USER`, `DEPLOY_SSH_KEY`,
   `DEPLOY_SSH_KNOWN_HOSTS`), connects to `aliyun-ph` via the restricted
   `authorized_keys` wrapper `/usr/local/bin/ovo-deploy` with the exact literal
   command `deploy-dev`, then smoke-checks `https://dev.helloovo.com/ready`
   (up to 5 attempts). No build happens on the VPS — the wrapper only pulls and
   recreates `app-dev`.
4. Test at `https://dev.helloovo.com` (`/health`, `/ready`, SPA).
5. Promote `dev` → `main` via a normal PR into `main`. After merge,
   `publish-image.yml` publishes `:main` and its `deploy-prod` job calls
   `deploy.yml` (`target: prod`, environment `production`, exact literal
   `deploy-prod`) and smoke-checks `https://app.helloovo.com/ready`. If a deploy
   workflow is unavailable, the manual fallback is the documented pull/up
   command:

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

## One-time VPS setup (already done on `aliyun-ph`)

`/opt/openoctopus-v2/.env.dev` contains the dev-only variables (key names match
`deploy/.env.dev.example`; never commit real values):

```text
OVO_DEV_IMAGE, OVO_DEV_HOST_PORT, OVO_DEV_PUBLIC_BASE_URL, OVO_DEV_CORS_ORIGINS,
OVO_DEV_DB, OVO_DEV_S3_BUCKET, OVO_DEV_NATS_PREFIX,
OVO_DEV_JWT_SECRET, OVO_DEV_MODEL_SECRET_KEY, OVO_DEV_SIGNUP_INVITE_CODE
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
- The VPS deploy key is restricted to `/usr/local/bin/ovo-deploy`, which accepts
  only the exact literal commands `deploy-dev`, `deploy-prod`, and `status`.
- Never build Docker images on `aliyun-ph`; deploys only pull prebuilt GHCR
  images.
