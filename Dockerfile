# syntax=docker/dockerfile:1

# --- Stage A: Build frontend ---
FROM node:22-bookworm-slim AS frontend-builder
WORKDIR /frontend

COPY frontend/package.json frontend/package-lock.json ./
# No package needs its install script, and that is where a hijacked one usually has its code.
RUN npm ci --ignore-scripts

COPY frontend/ ./
RUN npm run lint && npm test && npm run build

# --- Stage B: Build Verilator (>= 5.036 required by cocotb 2.1) ---
FROM debian:bookworm-slim AS verilator-builder
# A tag can move, so the build also compares its commit.
ARG VERILATOR_VERSION=v5.036
ARG VERILATOR_COMMIT=eca2b4c9603554a6a4596befd485c3dd4f550769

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
    && test "$(git rev-parse HEAD)" = "${VERILATOR_COMMIT}" \
    && autoconf \
    && ./configure --prefix=/usr/local \
    && make -j"$(nproc)" \
    && make DESTDIR=/opt/verilator-stage install \
    && { strip /opt/verilator-stage/usr/local/bin/verilator_bin* /opt/verilator-stage/usr/local/bin/verilator_coverage_bin* || true; } \
    && rm -rf /opt/verilator-stage/usr/local/share/man

# --- Stage C: Build Yosys (pinned) and SymbiYosys for formal checks ---
FROM debian:bookworm-slim AS yosys-builder
# v0.72, pinned by commit (a tag can move). SymbiYosys has no tags past yosys-0.47, so it is pinned by commit too.
ARG YOSYS_COMMIT=fef57373cb4dd79fa27f5f4d1e8e0fcbf8502026
ARG SBY_COMMIT=b21f778333efc1e7c33fe22b56d43f87e4f759d4
# Yosys needs CMake >= 3.28 and bookworm ships 3.25, so take Kitware's tarball, checked against its sha256.
ARG CMAKE_VERSION=3.31.6
ARG CMAKE_SHA256_X86_64=5a1133ff103c71eb5120e2cc3de922733e7d8a26a98ae716397e8676adb367bf
ARG CMAKE_SHA256_AARCH64=b4cc788d63112b2749b40627e719eb5d3b8ed8f00c36d77189f4019cfe64bc9e

RUN apt-get update && apt-get install -y --no-install-recommends \
    bison \
    build-essential \
    ca-certificates \
    clang \
    curl \
    flex \
    gawk \
    git \
    libffi-dev \
    libfl-dev \
    libreadline-dev \
    lld \
    ninja-build \
    pkg-config \
    python3 \
    zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

RUN arch="$(uname -m)" \
    && case "$arch" in x86_64) sha="${CMAKE_SHA256_X86_64}";; aarch64) sha="${CMAKE_SHA256_AARCH64}";; *) echo "unsupported arch $arch"; exit 1;; esac \
    && curl -fsSL -o /tmp/cmake.tgz "https://github.com/Kitware/CMake/releases/download/v${CMAKE_VERSION}/cmake-${CMAKE_VERSION}-linux-${arch}.tar.gz" \
    && echo "${sha}  /tmp/cmake.tgz" | sha256sum -c - \
    && tar xzf /tmp/cmake.tgz -C /usr/local --strip-components=1 --no-same-owner \
    && rm /tmp/cmake.tgz

# One layer: fetch, build, install, delete the sources, so the build tree never lands in the layer cache.
RUN git init -q /src/yosys && cd /src/yosys \
    && git fetch -q --depth 1 https://github.com/YosysHQ/yosys.git "${YOSYS_COMMIT}" \
    && git checkout -q FETCH_HEAD \
    && git submodule update --init --recursive --depth 1 \
    && cmake --preset release -DCMAKE_INSTALL_PREFIX=/usr/local \
       -DYOSYS_ENABLE_UNIT_TESTS=OFF -DYOSYS_WITHOUT_TCL=ON -DYOSYS_WITHOUT_SLANG=ON \
       -DBUILD_SHARED_LIBS=OFF \
    && cmake --build build-rel --parallel "$(nproc)" \
    && DESTDIR=/opt/yosys-stage cmake --install build-rel --strip \
    && test -x /opt/yosys-stage/usr/local/bin/yosys \
    && rm -rf /src/yosys /opt/yosys-stage/usr/local/include /opt/yosys-stage/usr/local/share/man

RUN git init -q /src/sby && cd /src/sby \
    && git fetch -q --depth 1 https://github.com/YosysHQ/sby.git "${SBY_COMMIT}" \
    && git checkout -q FETCH_HEAD \
    && make DESTDIR=/opt/yosys-stage PREFIX=/usr/local install \
    && rm -rf /src/sby

# --- Stage D: Fetch the Bluespec compiler (keeps curl out of the runtime image) ---
FROM debian:bookworm-slim AS bsc-fetcher
ARG BSC_VERSION=2026.07.1
ARG BSC_SHA256=dfbd36259398c65ee397eef2298c52ce0abeabd7ffff1d842ca0a8c05410caec

RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

# The release has a debian-12 build for x86_64 only, so an ARM build fails here, not at run time.
RUN test "$(uname -m)" = x86_64 || { echo "bsc: only x86_64 is supported"; exit 1; } \
    && curl -fsSL -o /tmp/bsc.tgz "https://github.com/B-Lang-org/bsc/releases/download/${BSC_VERSION}/bsc-${BSC_VERSION}-debian-12.15.tar.gz" \
    && echo "${BSC_SHA256}  /tmp/bsc.tgz" | sha256sum -c - \
    && mkdir /opt/bsc && tar xzf /tmp/bsc.tgz -C /opt/bsc --strip-components=1 --no-same-owner \
    && chown -R root:root /opt/bsc \
    && cd /opt/bsc \
    && rm -rf /tmp/bsc.tgz doc ReleaseNotes.* bin/bluetcl bin/core/bluetcl lib/Bluesim lib/tcllib lib/VPI lib/Verilog.Quartus lib/Verilog.Vivado \
    # The only library modules that $readmem a file named by a parameter (mkRegFileLoad,
    # mkBRAM*Load): with them gone, no design can make the simulator read a host file this way.
    # main.v is a testbench top that takes its dump file name from a plusarg. hdl_guard trusts
    # the rest (only .v files directly in lib/Verilog): none may open, read or write a file
    # other than a fixed, relative $dumpfile name, read plusargs, or run a command.
    && rm lib/Verilog/RegFileLoad.v lib/Verilog/BRAM1Load.v lib/Verilog/BRAM1BELoad.v lib/Verilog/BRAM2Load.v lib/Verilog/BRAM2BELoad.v lib/Verilog/main.v \
    && ! grep -lE '[$](readmem|writemem|fopen|fwrite|fdisplay|fscanf|fgets|system|getenv|test[$]plusargs|value[$]plusargs)' lib/Verilog/*.v \
    && ! grep -nE '[$]dumpfile *[(] *[^" ]' lib/Verilog/*.v \
    && ! grep -nE '[$]dumpfile *[(] *"[/~.]' lib/Verilog/*.v

# --- uv installs the Python packages; the app does not need it, so it is not in the image ---
FROM ghcr.io/astral-sh/uv:0.13.13 AS uv

# --- Final runtime image ---
FROM python:3.12-slim-bookworm AS runtime

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    ccache \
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

# bsc finds its own libraries relative to /opt/bsc/bin, so that directory goes on PATH (a symlink breaks it).
COPY --from=bsc-fetcher /opt/bsc /opt/bsc

RUN useradd --create-home --uid 10001 --shell /bin/bash workbench

WORKDIR /app/backend

COPY backend/pyproject.toml backend/uv.lock ./
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv uv sync --frozen --no-dev --no-cache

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

# Compiles the demo design once, for ccache (in the user's home). A build has no `unshare`, hence the
# variable; it is for this step only. The simulation still runs in its Landlock jail.
RUN --mount=type=bind,source=scripts/build-demo.py,target=/tmp/build-demo.py \
    HW_SANDBOX_ALLOW_NETWORK=1 python /tmp/build-demo.py && ccache --show-stats --verbose | head -8

EXPOSE 8000

# An open chat or log would keep the old version running until Docker ends it, after 10 seconds.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "3"]
