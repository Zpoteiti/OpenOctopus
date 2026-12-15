# syntax=docker/dockerfile:1

FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    BLIS_NUM_THREADS=1 \
    MKL_NUM_THREADS=1 \
    NUMEXPR_NUM_THREADS=1 \
    OMP_NUM_THREADS=1 \
    OPENBLAS_NUM_THREADS=1 \
    VECLIB_MAXIMUM_THREADS=1

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src

RUN python -m pip install --no-cache-dir uv==0.13.0 \
    && uv pip install --system --no-cache . \
    && groupadd --gid 10001 openoctopus \
    && useradd --uid 10001 --gid openoctopus --create-home --shell /usr/sbin/nologin openoctopus

USER openoctopus

EXPOSE 8090
CMD ["uvicorn", "openoctopus_converter.app:app", "--host", "0.0.0.0", "--port", "8090", "--workers", "1"]
