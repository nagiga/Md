# MD OCGCore 多路線展開搜尋器（全卡池 100% 規則版）

本專案直接串接開源 **YGOPro / EDOPro `ocgcore`（C++ 決鬥核心）** 與 **`ProjectIgnis/CardScripts`（14,000+ 支官方對應 Lua 腳本）**，提供 100% 真實規則判定。支援 **雲端 Docker 一鍵部署成網頁**，也支援本機單機啟動。

---

## 方式 A：雲端部署成網頁（推薦，免本機編譯）

內附 `Dockerfile` 會在建置階段自動抓取並編譯 `ocgcore`、Lua 5.3、`CardScripts` 與 `cards.cdb`，部署完成後直接打開網址即可在手機或電腦瀏覽器使用。

### 1. Render（最簡單，推上 GitHub 即可）
1. 將整個資料夾推上你的 GitHub 儲存庫。
2. 登入 [Render](https://render.com/) -> **New +** -> **Blueprint**，選擇該儲存庫。
3. Render 會自動讀取 `render.yaml` 與 `Dockerfile` 並編譯部署，完成後直接開啟產生的 `https://*.onrender.com` 網址。

### 2. Fly.io（東京節點 `nrt`，延遲低）
```bash
fly launch --copy-config --no-deploy
fly deploy
```
> 首次部署若名稱重複，請將 `fly.toml` 第一行 `app = "md-ocgcore-solver"` 改成你的專屬名稱。

### 3. Railway
1. 登入 [Railway](https://railway.app/) -> **New Project** -> **Deploy from GitHub repo**。
2. Railway 會自動偵測 `Dockerfile` 並注入 `PORT` 環境變數，完成後在 **Settings -> Networking** 產生公開網址即可。

### 4. 自架主機 / 本機 Docker Compose
```bash
docker compose up --build -d
```
開啟 `http://localhost:8765` 即可使用。

---

## 方式 B：本機直接建置與啟動

### 系統需求
- **Python 3.10+**（完全使用標準函式庫，**不需要 `pip install`**）
- **Git**、**CMake 3.16+**、C++ 編譯器（Windows：Visual Studio Build Tools / MinGW；macOS：Xcode CLT；Linux：`g++`）

### macOS / Linux
```bash
bash build_ocgcore.sh
python3 server.py
```

### Windows (PowerShell)
```powershell
.\build_ocgcore.ps1
python server.py
```

啟動後於瀏覽器開啟 **`http://localhost:8765`**。

---

## 使用方式
1. 在網頁左上角匯入你的 **`.ydk` 牌組**。
2. 點選設定 **起手（1～5 張）**、**終場目標（1～6 張）**（選填起始墓地）。
3. 設定 **最多回傳路線數**（例如 10 或 20 條）與 **狀態上限**（可選無限制，隨時可按取消）。
4. 按下「開始搜尋所有路線」，右側會即時回報進度並以分頁列出所有由 `ocgcore` 100% 規則驗證通過的可行展開路線。

## 目錄結構
- `Dockerfile` / `.dockerignore` / `docker-compose.yml`：多階段 Docker 建置與啟動設定
- `render.yaml` / `fly.toml`：Render 與 Fly.io 雲端網頁部署設定
- `ocg_bridge.py`：`ctypes` 綁定 `ocgcore` C ABI、`cards.cdb` 讀取器、Lua 腳本載入器與二進位決鬥訊息解碼器
- `solver.py`：基於動作序列重播分叉（Action-Log Replay Forking）＋ 狀態簽名去重的多路線展開搜尋器
- `server.py`：零依賴 Python Web 伺服器（支援 `HOST`/`PORT` 環境變數、`/healthz` 健康檢查與背景執行緒搜尋）
- `web/index.html`：前端工作台（`.ydk` 匯入、起手／終場設定、多路線切換檢視）
- `CMakeLists.txt` / `build_ocgcore.sh` / `build_ocgcore.ps1`：跨平台本機編譯腳本
- `test_solver.py`：離線單元測試（YDK 解析、二進位訊息解碼、多路線搜尋、HTTP 健康檢查端點）
