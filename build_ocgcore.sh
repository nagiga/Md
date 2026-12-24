#!/usr/bin/env bash
set -euo pipefail
mkdir -p vendor data bin

if [ ! -d vendor/ygopro-core ]; then
  git clone --depth 1 https://github.com/ProjectIgnis/ygopro-core.git vendor/ygopro-core
fi
if [ ! -d vendor/lua ]; then
  curl -L https://www.lua.org/ftp/lua-5.3.6.tar.gz | tar -xz -C vendor
  mv vendor/lua-5.3.6 vendor/lua
fi
if [ ! -d data/CardScripts ]; then
  git clone --depth 1 https://github.com/ProjectIgnis/CardScripts.git data/CardScripts
fi
if [ ! -d data/BabelCDB ]; then
  git clone --depth 1 https://github.com/ProjectIgnis/BabelCDB.git data/BabelCDB
fi

cmake -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build --parallel
echo "建置完成！請執行：python3 server.py"
