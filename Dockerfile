# syntax=docker/dockerfile:1

# --- Stage A: Build frontend ---
FROM node:22-bookworm-slim AS frontend-builder
WORKDIR /frontend

COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci

COPY frontend/ ./
RUN npm run build

# --- Stage B: Build Verilator (>= 5.036 required by cocotb 2.1) ---
FROM debian:bookworm-slim AS verilator-builder
ARG VERILATOR_VERSION=v5.036

RUN apt-get update && apt-get install -y --no-install-recommends \
    autoconf \
    bison \
    ca-certificates \
    flex \
    g++ \
    git \
    help2man \
    libfl-dev \
    libfl2 \
    make \
    perl \
    python3 \
    zlib1g \
    zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

RUN git clone --depth 1 --branch "${VERILATOR_VERSION}" https://github.com/verilator/verilator.git /src/verilator \
    && cd /src/verilator \
    && autoconf \
    && ./configure --prefix=/usr/local \
    && make -j"$(nproc)" \
    && make DESTDIR=/opt/verilator-stage install \
    && strip /opt/verilator-stage/usr/local/bin/verilator_bin* /opt/verilator-stage/usr/local/bin/verilator_coverage_bin* || true \
    && rm -rf /opt/verilator-stage/usr/local/share/man

# --- Final runtime image ---
FROM python:3.12-slim-bookworm AS runtime

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    g++ \
    make \
    perl \
    util-linux \
    zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

COPY --from=verilator-builder /opt/verilator-stage/usr/local /usr/local
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

RUN useradd --create-home --uid 10001 --shell /bin/bash workbench

WORKDIR /app/backend

COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --frozen --no-dev

COPY backend/app ./app
# Root-owned: the app only reads it, and code running in a simulation cannot change it.
COPY tools.yaml /app/tools.yaml
COPY --chown=workbench:workbench workspace /app/workspace
COPY --from=frontend-builder /frontend/dist /app/frontend/dist

ENV PATH="/app/backend/.venv/bin:/usr/local/bin:${PATH}" \
    FRONTEND_DIST="/app/frontend/dist" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

USER workbench
EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
