# syntax=docker/dockerfile:1

# --- Stage 1: Build ocgcore + Lua 5.3 and fetch CardScripts + BabelCDB ---
FROM debian:bookworm-slim AS builder

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential cmake git curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
COPY CMakeLists.txt ./

RUN mkdir -p vendor data bin \
    && git clone --depth 1 https://github.com/ProjectIgnis/ygopro-core.git vendor/ygopro-core \
    && curl -fsSL https://www.lua.org/ftp/lua-5.3.6.tar.gz | tar -xz -C vendor \
    && mv vendor/lua-5.3.6 vendor/lua \
    && cmake -B build -DCMAKE_BUILD_TYPE=Release \
    && cmake --build build --parallel \
    && git clone --depth 1 https://github.com/ProjectIgnis/CardScripts.git data/CardScripts \
    && git clone --depth 1 https://github.com/ProjectIgnis/BabelCDB.git data/BabelCDB \
    && rm -rf data/CardScripts/.git data/BabelCDB/.git

# --- Stage 2: Minimal Python runtime image ---
FROM python:3.12-slim-bookworm

ENV HOST=0.0.0.0 \
    PORT=8765 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY --from=builder /src/bin ./bin
COPY --from=builder /src/data ./data
COPY ocg_bridge.py solver.py server.py index.html ./

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python3 -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get("PORT", "8765")}/healthz', timeout=3)" || exit 1

CMD ["python3", "server.py"]
