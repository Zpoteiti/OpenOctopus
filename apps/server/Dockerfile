# syntax=docker/dockerfile:1
# =============================================================================
# ovo-server — multi-stage build: React web UI + uv Python server, non-root
# runtime, uvloop. Build context: REPO ROOT (see deploy/docker-compose.yml
# `app` profile: context `..`, dockerfile `apps/server/Dockerfile`).
# =============================================================================

# ---- Stage 1: build the shared React web UI (apps/web) ----------------------
FROM node:24-alpine AS web-builder

ENV ELECTRON_SKIP_BINARY_DOWNLOAD=1

WORKDIR /repo

# npm workspaces: single lockfile at the repo root; copy every workspace
# manifest so `npm ci` can resolve the tree, then build ONLY apps/web.
COPY package.json package-lock.json ./
COPY packages/protocol/package.json ./packages/protocol/
COPY packages/device-agent/package.json ./packages/device-agent/
COPY apps/web/package.json ./apps/web/
COPY apps/desktop/package.json ./apps/desktop/
COPY apps/agent-cli/package.json ./apps/agent-cli/
RUN npm ci --no-audit --no-fund

COPY apps/web ./apps/web
RUN npm run build --workspace apps/web   # -> /repo/apps/web/dist

# ---- Stage 2: server dependency resolution + project install ----------------
FROM python:3.12-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Dependency layer (cached independently of source changes).
COPY apps/server/pyproject.toml apps/server/uv.lock ./
RUN uv sync --frozen --no-install-project --no-dev

# Project layer (non-editable install -> runtime needs no source tree).
COPY apps/server/alembic.ini ./
COPY apps/server/alembic ./alembic
COPY apps/server/src ./src
RUN uv sync --frozen --no-dev --no-editable

# ---- Stage 3: slim non-root runtime ----------------------------------------
FROM python:3.12-slim AS runtime

RUN groupadd --system ovo \
    && useradd --system --gid ovo --create-home ovo

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    OVO_WEB_DIST_DIR=/app/web-dist

WORKDIR /app

COPY --from=builder --chown=ovo:ovo /app/.venv /app/.venv
COPY --from=builder --chown=ovo:ovo /app/alembic.ini /app/alembic.ini
COPY --from=builder --chown=ovo:ovo /app/alembic /app/alembic
COPY --from=web-builder --chown=ovo:ovo /repo/apps/web/dist /app/web-dist

USER ovo

EXPOSE 8090

# Stateless core: run Alembic migrations, then launch uvloop (no in-process state).
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn ovo_server.main:app --host 0.0.0.0 --port 8090 --loop uvloop"]