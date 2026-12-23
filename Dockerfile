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

# --- Stage C: Build Yosys (pinned) and SymbiYosys for formal checks ---
FROM debian:bookworm-slim AS yosys-builder
ARG YOSYS_VERSION=v0.72
# SymbiYosys has no tags past yosys-0.47, so it is pinned by commit.
ARG SBY_COMMIT=b21f778333efc1e7c33fe22b56d43f87e4f759d4

RUN apt-get update && apt-get install -y --no-install-recommends \
    bison \
    build-essential \
    ca-certificates \
    clang \
    flex \
    gawk \
    git \
    lld \
    ninja-build \
    libfl-dev \
    libffi-dev \
    libreadline-dev \
    pkg-config \
    python3 \
    python3-pip \
    zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

# Yosys >= 0.7x needs CMake 3.28; bookworm ships 3.25, so take a pinned one from PyPI.
RUN pip install --break-system-packages cmake==3.31.6

RUN git clone --depth 1 --branch "${YOSYS_VERSION}" --recurse-submodules --shallow-submodules \
    https://github.com/YosysHQ/yosys.git /src/yosys
RUN cd /src/yosys \
    && cmake --preset release -DCMAKE_INSTALL_PREFIX=/usr/local \
       -DYOSYS_ENABLE_UNIT_TESTS=OFF -DYOSYS_WITHOUT_TCL=ON -DYOSYS_WITHOUT_SLANG=ON \
       -DBUILD_SHARED_LIBS=OFF \
    && cmake --build build-rel --parallel "$(nproc)" \
    && DESTDIR=/opt/yosys-stage cmake --install build-rel --strip \
    && test -x /opt/yosys-stage/usr/local/bin/yosys

RUN git clone https://github.com/YosysHQ/sby.git /src/sby \
    && cd /src/sby \
    && git checkout "${SBY_COMMIT}" \
    && make DESTDIR=/opt/yosys-stage PREFIX=/usr/local install

# --- Final runtime image ---
FROM python:3.12-slim-bookworm AS runtime

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    g++ \
    libffi8 \
    libgmp10 \
    libreadline8 \
    make \
    perl \
    util-linux \
    z3 \
    zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

COPY --from=verilator-builder /opt/verilator-stage/usr/local /usr/local
COPY --from=yosys-builder /opt/yosys-stage/usr/local /usr/local

# Bluespec compiler (bsc), pinned by version and checked against its sha256. Installed under /opt;
# bsc finds its own libraries relative to /opt/bsc/bin, so that directory goes on PATH (a symlink breaks it).
ARG BSC_VERSION=2026.07.1
ARG BSC_SHA256=dfbd36259398c65ee397eef2298c52ce0abeabd7ffff1d842ca0a8c05410caec
RUN curl -fsSL -o /tmp/bsc.tgz "https://github.com/B-Lang-org/bsc/releases/download/${BSC_VERSION}/bsc-${BSC_VERSION}-debian-12.15.tar.gz" \
    && echo "${BSC_SHA256}  /tmp/bsc.tgz" | sha256sum -c - \
    && mkdir /opt/bsc && tar xzf /tmp/bsc.tgz -C /opt/bsc --strip-components=1 \
    && rm -rf /tmp/bsc.tgz /opt/bsc/doc /opt/bsc/ReleaseNotes.*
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

ENV PATH="/app/backend/.venv/bin:/usr/local/bin:/opt/bsc/bin:${PATH}" \
    FRONTEND_DIST="/app/frontend/dist" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

USER workbench
EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
