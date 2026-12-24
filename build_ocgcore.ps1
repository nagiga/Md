$ErrorActionPreference = "Stop"
New-Item -ItemType Directory -Force -Path vendor, data, bin | Out-Null

if (!(Test-Path vendor/ygopro-core)) {
  git clone --depth 1 https://github.com/ProjectIgnis/ygopro-core.git vendor/ygopro-core
}
if (!(Test-Path vendor/lua)) {
  Invoke-WebRequest -Uri "https://www.lua.org/ftp/lua-5.3.6.tar.gz" -OutFile vendor/lua.tar.gz
  tar -xzf vendor/lua.tar.gz -C vendor
  Move-Item vendor/lua-5.3.6 vendor/lua
  Remove-Item vendor/lua.tar.gz
}
if (!(Test-Path data/CardScripts)) {
  git clone --depth 1 https://github.com/ProjectIgnis/CardScripts.git data/CardScripts
}
if (!(Test-Path data/BabelCDB)) {
  git clone --depth 1 https://github.com/ProjectIgnis/BabelCDB.git data/BabelCDB
}

cmake -B build
cmake --build build --config Release
Copy-Item -Force build\Release\ocgcore.dll bin\ocgcore.dll -ErrorAction SilentlyContinue
Write-Host "建置完成！請執行：python server.py"
