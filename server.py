"""
server.py — Zero-dependency HTTP server for MD OCGCore Multi-Route Solver (v5.1).
Local:  python3 server.py  -> open http://localhost:8765
Cloud:  HOST=0.0.0.0 PORT=8765 python3 server.py
"""
from __future__ import annotations

import json
import os
import signal
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict
from urllib.parse import parse_qs, urlparse

from ocg_bridge import OCGCoreRuntime, parse_ydk
from solver import SearchConfig, search_all_routes

APP_VERSION = "v5.1-20261224"
BASE_DIR = Path(__file__).resolve().parent
RUNTIME = OCGCoreRuntime(str(BASE_DIR))
JOBS: Dict[str, Dict[str, Any]] = {}
JOBS_ORDER: list[str] = []
JOBS_LOCK = threading.Lock()
MAX_STORED_JOBS = 100


def _prune_old_jobs() -> None:
    while len(JOBS_ORDER) > MAX_STORED_JOBS:
        oldest = next((j for j in JOBS_ORDER if JOBS[j]["done"]), None)
        if oldest is None:
            break
        JOBS_ORDER.remove(oldest)
        JOBS.pop(oldest)


class Handler(BaseHTTPRequestHandler):
    def _send_json(self, code: int, data: Any) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, path: Path) -> None:
        raw = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        u = urlparse(self.path)
        if u.path == "/healthz":
            return self._send_json(200, {"ok": True, "ready": RUNTIME.ready})
        if u.path in ("/", "/index.html"):
            return self._send_html(BASE_DIR / "index.html" if (BASE_DIR / "index.html").exists() else BASE_DIR / "web" / "index.html")
        if u.path == "/api/status":
            st = RUNTIME.status()
            st["version"] = APP_VERSION
            return self._send_json(200, st)
        if u.path == "/api/cards":
            qs = parse_qs(u.query)
            q = qs.get("q", [""])[0]
            md_only = qs.get("md_only", ["1"])[0] != "0"
            allow_fn = RUNTIME.banlist.is_legal if md_only else None
            return self._send_json(200, {"cards": RUNTIME.card_db.search(q, limit=60, allow_fn=allow_fn)})
        if u.path.startswith("/api/search/"):
            jid = u.path.split("/")[-1]
            with JOBS_LOCK:
                job = JOBS.get(jid)
                snapshot = {k: v for k, v in (job or {}).items() if k != "cancel_flag"}
            if not snapshot:
                return self._send_json(404, {"error": "找不到搜尋任務，請重新搜尋"})
            if parse_qs(u.query).get("rev") == [str(snapshot.get("rev", 0))] and not snapshot["done"]:
                snapshot.pop("routes", None)
            return self._send_json(200, snapshot)
        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        u = urlparse(self.path)
        clen = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(clen).decode("utf-8")) if clen else {}

        if u.path == "/api/parse_ydk":
            main, extra = parse_ydk(body.get("text", ""))
            return self._send_json(200, {
                "main": [{"code": c, "name": RUNTIME.card_db.name_of(c)} for c in main],
                "extra": [{"code": c, "name": RUNTIME.card_db.name_of(c)} for c in extra],
            })

        if u.path == "/api/search":
            jid = uuid.uuid4().hex[:12]
            cancel_flag = threading.Event()
            cfg = SearchConfig(
                build_mode=str(body.get("build_mode", "auto")),
                max_hand_size=int(body.get("max_hand_size", 5) or 5),
                main_deck=[int(x) for x in body.get("main_deck", [])],
                extra_deck=[int(x) for x in body.get("extra_deck", [])],
                hand_codes=[int(x) for x in body.get("hand_codes", [])],
                init_grave=[int(x) for x in body.get("init_grave", [])],
                goal_codes=[int(x) for x in body.get("goal_codes", [])],
                exact=bool(body.get("exact", False)),
                max_routes=int(body.get("max_routes", 10)),
                max_nodes=int(body.get("max_nodes", 20000)),
                max_depth=int(body.get("max_depth", 0)),
                md_banlist=bool(body.get("md_banlist", True)),
                require_hand=body.get("require_hand", True) is not False,
                prefer_links=body.get("prefer_links", True) is not False,
                templates=body.get("templates") is True,
                auto_bridge=bool(body.get("auto_bridge", True)),
                ai_provider=str(body.get("ai_provider", "")),
                ai_api_key=str(body.get("ai_api_key", "")),
                ai_model=str(body.get("ai_model", "")),
            )
            with JOBS_LOCK:
                JOBS[jid] = {
                    "done": False,
                    "rev": 0,
                    "nodes": 0,
                    "queue_len": 0,
                    "routes_found": 0,
                    "routes": [],
                    "cancel_flag": cancel_flag,
                }
                JOBS_ORDER.append(jid)
                _prune_old_jobs()

            def worker():
                def on_prog(p: Dict[str, Any]):
                    with JOBS_LOCK:
                        job = JOBS[jid]
                        if "routes" in p and p["routes"] != job["routes"]:
                            job["rev"] += 1
                        job.update(p)
                try:
                    res = search_all_routes(RUNTIME, cfg, is_cancelled=cancel_flag.is_set, on_progress=on_prog)
                except Exception as exc:
                    import traceback
                    traceback.print_exc()
                    res = {
                        "error": f"搜尋過程發生錯誤：{exc}",
                        "routes": [],
                        "nodes": JOBS.get(jid, {}).get("nodes", 0),
                    }
                with JOBS_LOCK:
                    JOBS[jid].update(res)
                    JOBS[jid]["done"] = True
                    _prune_old_jobs()

            threading.Thread(target=worker, daemon=True).start()
            return self._send_json(200, {"job_id": jid})

        if u.path.startswith("/api/search/") and u.path.endswith("/cancel"):
            jid = u.path.split("/")[-2]
            with JOBS_LOCK:
                job = JOBS.get(jid)
                if job:
                    job["cancel_flag"].set()
            return self._send_json(200, {"ok": True})

        self._send_json(404, {"error": "not found"})


def create_server(host: str | None = None, port: int | None = None) -> ThreadingHTTPServer:
    bind_host = host if host is not None else os.environ.get("HOST", "0.0.0.0")
    bind_port = port if port is not None else int(os.environ.get("PORT", "8765"))
    return ThreadingHTTPServer((bind_host, bind_port), Handler)


def main() -> None:
    srv = create_server()
    host, port = srv.server_address[:2]

    def _shutdown(_signum: int, _frame: Any) -> None:
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    print(f"MD OCGCore 多路線搜尋器已啟動：http://{host}:{port}", flush=True)
    print("核心狀態：", RUNTIME.status(), flush=True)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
