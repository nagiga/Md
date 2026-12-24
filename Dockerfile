# syntax=docker/dockerfile:1

FROM debian:bookworm-slim AS builder

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential cmake git curl ca-certificates jq \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
COPY CMakeLists.txt bridge_helper.cpp ./

RUN mkdir -p vendor data/i18n bin \
    && git clone --depth 1 https://github.com/Fluorohydride/ygopro-core.git vendor/ygopro-core \
    && curl -fsSL https://www.lua.org/ftp/lua-5.3.6.tar.gz | tar -xz -C vendor \
    && mv vendor/lua-5.3.6 vendor/lua \
    && cmake -B build -DCMAKE_BUILD_TYPE=Release \
    && cmake --build build --parallel \
    && git clone --depth 1 https://github.com/Fluorohydride/ygopro-scripts.git data/CardScripts \
    && git clone --depth 1 https://github.com/ProjectIgnis/BabelCDB.git data/BabelCDB \
    && git clone --depth 1 https://github.com/mycard/ygopro-database.git /tmp/ygodb \
    && (cp /tmp/ygodb/locales/en-US/cards.cdb data/i18n/en.cdb || true) \
    && (cp /tmp/ygodb/locales/ja-JP/cards.cdb data/i18n/ja.cdb || true) \
    && (cp /tmp/ygodb/locales/zh-TW/cards.cdb data/i18n/zh_tw.cdb || true) \
    && (cp /tmp/ygodb/locales/zh-CN/cards.cdb data/i18n/zh_cn.cdb || true) \
    && (git clone --depth 1 https://github.com/ProjectIgnis/LFLists.git data/LFLists || true) \
    && (curl -fsSL "https://db.ygoprodeck.com/api/v7/cardinfo.php?banlist=md" -o data/md_banlist.json || true) \
    && (curl -fsSL "https://db.ygoprodeck.com/api/v7/cardinfo.php?format=master%20duel" | jq -c '[.data[] | .id, (.card_images[]?.id)] | unique' > data/md_pool.json || rm -f data/md_pool.json) \
    && rm -rf /tmp/ygodb data/CardScripts/.git data/BabelCDB/.git data/LFLists/.git

FROM python:3.12-slim-bookworm

ENV HOST=0.0.0.0 \
    PORT=8765 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN pip install --no-cache-dir opencc-python-reimplemented

COPY --from=builder /src/bin ./bin
COPY --from=builder /src/data ./data
COPY ocg_bridge.py md_banlist.py discovery.py solver.py server.py index.html ./

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python3 -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get("PORT", "8765")}/healthz', timeout=3)" || exit 1

CMD ["python3", "server.py"]
