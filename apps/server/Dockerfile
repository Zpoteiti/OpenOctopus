# syntax=docker/dockerfile:1
# =============================================================================
# ovo-server — multi-stage uv build, non-root runtime, uvloop.
# Build context: apps/server (see deploy/docker-compose.yml `app` profile).
# =============================================================================

# ---- Stage 1: dependency resolution + project install ----------------------
FROM python:3.12-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Dependency layer (cached independently of source changes).
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project --no-dev

# Project layer (non-editable install -> runtime needs no source tree).
COPY alembic.ini ./
COPY alembic ./alembic
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

# ---- Stage 2: slim non-root runtime ---------------------------------------
FROM python:3.12-slim AS runtime

RUN groupadd --system ovo \
    && useradd --system --gid ovo --create-home ovo

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY --from=builder --chown=ovo:ovo /app/.venv /app/.venv
COPY --from=builder --chown=ovo:ovo /app/alembic.ini /app/alembic.ini
COPY --from=builder --chown=ovo:ovo /app/alembic /app/alembic

USER ovo

EXPOSE 8090

# Stateless core: uvloop event loop, no in-process state (PG + NATS + Langfuse).
CMD ["uvicorn", "ovo_server.main:app", \
     "--host", "0.0.0.0", "--port", "8090", "--loop", "uvloop"]